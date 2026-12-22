"""Advisory desktop conversations processed inside the active Driver's mounted AgentApp."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
import re
import threading
import time
from typing import Any

from .desktop_state import (
    DEFAULT_CHAT_THREAD_ID,
    TERMINAL,
    _read_delivery_summary,
    managed_instance_id,
    managed_state,
    normalize_chat_thread_id,
    parse_message_attachments,
    read_json,
    read_sdk_token_budget_readonly,
    strip_chat_node_citation,
)
from .lifecycle import compute_time_budget_state, effective_run_budget, inspect_rework_recommendation_readonly, read_run_config_readonly
from .model_policy import resolve_model
from .opencode_provider import is_multimodal_unsupported_error, resolve_model_id
from .telemetry import redact


def build_chat_evidence(snapshot: Mapping[str, Any], header: Mapping[str, Any]) -> dict[str, Any]:
    app = snapshot.get("application_state") or {}
    evidence: dict[str, Any] = {
        "run_state": snapshot.get("state"),
        "sdk_revision": snapshot.get("revision"),
        "acceptance_status": app.get("acceptance_status", "unverified"),
        "stop_reason": app.get("stop_reason"),
        "agent_assignments": app.get("agent_assignments"),
        "deadline_epoch": header.get("deadline_epoch"),
        "tasks": [],
    }
    for identifier, task in list((snapshot.get("tasks") or {}).items())[-100:]:
        attempts = task.get("attempts") or []
        if not attempts:
            continue
        attempt = attempts[-1]
        value = (attempt.get("result") or {}).get("value") or {}
        value = value if isinstance(value, dict) else {}
        evidence["tasks"].append({
            "task_id": identifier,
            "state": attempt.get("state"),
            "execution_id": (attempt.get("command") or {}).get("execution_id"),
            "detail": str(value.get("detail") or attempt.get("error") or "")[:1500],
        })
    run_dir_raw = header.get("run_dir")
    if isinstance(run_dir_raw, (str, Path)) and str(run_dir_raw).strip():
        root = Path(run_dir_raw)
        if root.is_dir():
            try:
                delivery = _read_delivery_summary(root, header)
                evidence["delivery"] = {
                    "all_hard_gates_passed": bool(delivery.get("all_hard_gates_passed")),
                    "gates": [
                        {
                            "id": g.get("id"),
                            "status": g.get("status"),
                            "artifact": g.get("artifact"),
                            "summary": str(g.get("summary") or "")[:300],
                        }
                        for g in (delivery.get("gates") or ())[:6]
                        if isinstance(g, Mapping)
                    ],
                    "jars": [str(j.get("name") or "") for j in (delivery.get("jars") or ())[:4] if isinstance(j, Mapping)],
                    "pending_verification": list(delivery.get("pending_verification") or ())[:8],
                }
            except Exception:
                pass
            try:
                rec = inspect_rework_recommendation_readonly(root, header.get("run_id"))
                avail = rec.get("available_targets") or ()
                if avail:
                    evidence["rework_targets"] = [
                        {
                            "ticket_id": t.get("ticket_id"),
                            "display": t.get("display"),
                            "state": t.get("state"),
                            "reworkable": bool(t.get("reworkable")),
                        }
                        for t in avail[:12]
                        if isinstance(t, Mapping)
                    ]
            except Exception:
                pass
    return evidence


def process_queued_desktop_chat(
    agent_app: Any, header: Mapping[str, Any], snapshot: Mapping[str, Any], *, clock: Any = time.time,
) -> bool:
    """Process at most one queued advisory UI message via the active Driver's mounted AgentApp."""
    store = managed_state(header)
    instance_id = managed_instance_id(header)
    app = snapshot.get("application_state") or {}
    if store is None or instance_id is None or snapshot.get("state") in TERMINAL or app.get("stop_reason"):
        return False
    deadline = header.get("deadline_epoch")
    if deadline is not None and (isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or clock() >= deadline):
        return False
    request = store.queued_message(instance_id, dispatch_mode="driver")
    if request is None:
        return False
    from .platform_files import FileLock

    try:
        with FileLock(store.root / f"chat-{request['id']}.lock", blocking=False):
            return _dispatch_chat(store, agent_app, request, header, snapshot, app, instance_id=instance_id)
    except BlockingIOError:
        return False


def process_ondemand_desktop_chat(
    store: Any,
    instance_id: str,
    *,
    message_id: str | None = None,
    model_settings: Any = None,
    agent_app: Any = None,
    clock: Any = time.time,
) -> bool:
    """Process a queued Supervisor message on demand when no active Driver holds the run (e.g. post-delivery)."""
    from .agent_runtime import AgentRuntimeContext, bind_agent_runtime_context, build_agent_app
    from .desktop_driver import _read_saved_host_environment
    from .native_projection import read_run_snapshot_readonly
    from .platform_files import FileLock

    root = store.run_dir(instance_id)
    header_path = root / "run.json"
    if not header_path.is_file() or header_path.is_symlink():
        if message_id:
            store.fail_message(message_id, "实例尚未完成初始化，无法启动 Supervisor 对话。")
        return False
    header = read_json(header_path)
    run_id = str(header.get("run_id") or instance_id)
    snapshot = read_run_snapshot_readonly(root, run_id)
    request = store.queued_message(instance_id, dispatch_mode="on_demand", message_id=message_id)
    if request is None:
        return False

    app_state = snapshot.get("application_state") or {}
    owned_app: Any = None
    try:
        with FileLock(store.root / f"chat-{request['id']}.lock", blocking=False):
            eff_app = agent_app
            run_cfg = read_run_config_readonly(root, run_id)
            eff_models = run_cfg.get("model_policy") or header.get("model_policy")
            eff_rt_sel = run_cfg.get("target_runtime_selection") or header.get("target_runtime_selection")
            turn_deadline = float(clock()) + 600.0
            rt_ctx = AgentRuntimeContext(
                run_dir=root,
                deadline_epoch=turn_deadline,
                runtime_selection=eff_rt_sel if isinstance(eff_rt_sel, Mapping) else None,
                model_policy=eff_models if isinstance(eff_models, Mapping) else None,
            )
            if eff_app is None:
                saved_env = _read_saved_host_environment(store, instance_id)
                live_env = model_settings.runtime_environment() if model_settings is not None else {}
                provider_env = {**saved_env, **live_env, "MODPORT_DATA_ROOT": str(store.root)}
                owned_app = build_agent_app(
                    root,
                    model_policy=eff_models if isinstance(eff_models, Mapping) else None,
                    deadline_epoch=turn_deadline,
                    runtime_selection=eff_rt_sel if isinstance(eff_rt_sel, Mapping) else None,
                    unlimited_budget=True,
                    provider_env=provider_env,
                    start_triggers=False,
                )
                eff_app = owned_app
            with bind_agent_runtime_context(rt_ctx):
                return _dispatch_chat(
                    store,
                    eff_app,
                    request,
                    header,
                    snapshot,
                    app_state,
                    instance_id=instance_id,
                    on_demand=True,
                    clock=clock,
                )
    except BlockingIOError:
        return False
    except Exception as error:
        store.fail_message(request["id"], redact(str(error)))
        return False
    finally:
        if owned_app is not None and callable(getattr(owned_app, "close", None)):
            try:
                owned_app.close()
            except Exception:
                pass


def _resolve_chat_supervisor_model(store: Any, header: Mapping[str, Any]) -> tuple[str | None, dict[str, str] | None]:
    """Resolve the active Supervisor model, honoring live desktop Settings updates for chat."""
    frozen_model: str | None = None
    frozen_effort: str | None = None
    raw_policy = header.get("model_policy")
    if isinstance(raw_policy, Mapping):
        try:
            fm, fe = resolve_model(raw_policy, "supervisor")
            frozen_model = resolve_model_id(fm)
            frozen_effort = str(fe or "")
        except Exception:
            frozen_model = None
    settings_path = getattr(store, "root", None)
    if settings_path is not None:
        settings_file = settings_path / "model-settings" / "settings.json"
        if settings_file.is_file() and not settings_file.is_symlink():
            try:
                from .desktop_model_settings import ModelSettingsStore

                live_cfg = ModelSettingsStore(settings_path).read().get("model_config")
                if isinstance(live_cfg, Mapping):
                    lm, le = resolve_model(live_cfg, "supervisor")
                    live_model = resolve_model_id(lm)
                    live_effort = str(le or "")
                    if live_model and (live_model != frozen_model or live_effort != frozen_effort):
                        override = {"model": live_model}
                        if live_effort:
                            override["reasoning"] = live_effort
                        return live_model, override
                    if live_model:
                        return live_model, None
            except Exception:
                pass
    return frozen_model, None


_TITLE_PREFIX_RE = re.compile(r"^(?:标题|主题|title)\s*[:：\-—]\s*", re.IGNORECASE)
_TITLE_EDGE_CHARS = "\"'“”‘’「」『』《》*#-_` \t"


def clean_generated_thread_title(raw: str) -> str:
    """Sanitize a model-generated conversation title into a compact single-line label."""
    text = redact(str(raw or "")).strip()
    if not text:
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ""
    first = lines[0]
    first = re.sub(r"^[#>*\-\d.\s]+", "", first).strip()
    first = _TITLE_PREFIX_RE.sub("", first).strip()
    first = first.strip(_TITLE_EDGE_CHARS)
    first = re.sub(r"[。.]+$", "", first).strip()
    first = re.sub(r"\s+", " ", first).strip()
    if not first:
        return ""
    return f"{first[:28]}…" if len(first) > 28 else first


def _resolve_chat_summary_model(
    store: Any,
    header: Mapping[str, Any] | None,
) -> tuple[str | None, str | None, Mapping[str, Any] | None]:
    """Resolve the configured `summary` (`prompt_summary`) model, honoring live desktop Settings."""
    settings_path = getattr(store, "root", None)
    if settings_path is not None:
        settings_file = settings_path / "model-settings" / "settings.json"
        if settings_file.is_file() and not settings_file.is_symlink():
            try:
                from .desktop_model_settings import ModelSettingsStore

                live_cfg = ModelSettingsStore(settings_path).read().get("model_config")
                if isinstance(live_cfg, Mapping):
                    lm, le = resolve_model(live_cfg, "prompt_summary")
                    live_model = resolve_model_id(lm)
                    if live_model:
                        return live_model, (str(le or "").strip() or None), live_cfg
            except Exception:
                pass
    raw_policy = header.get("model_policy") if isinstance(header, Mapping) else None
    if isinstance(raw_policy, Mapping):
        try:
            fm, fe = resolve_model(raw_policy, "prompt_summary")
            frozen_model = resolve_model_id(fm)
            if frozen_model:
                return frozen_model, (str(fe or "").strip() or None), raw_policy
        except Exception:
            pass
    return None, None, None


def summarize_chat_thread_title(
    store: Any,
    instance_id: str,
    thread_id: str,
    *,
    header: Mapping[str, Any] | None = None,
    llm_invoker: Callable[[str, str], str] | None = None,
) -> str | None:
    """Generate and persist an LLM summary title for a thread after its first completed turn."""
    from .platform_files import FileLock

    try:
        clean_tid = normalize_chat_thread_id(thread_id)
    except ValueError:
        return None
    lock_path = store.root / f"chat-title-{instance_id}-{clean_tid}.lock"
    try:
        with FileLock(lock_path, blocking=False):
            existing = store.get_chat_thread(instance_id, clean_tid) if callable(getattr(store, "get_chat_thread", None)) else None
            if existing and existing.get("title_source") == "llm" and str(existing.get("title") or "").strip():
                return str(existing["title"]).strip()
            first_turn = (
                store.first_completed_thread_turn(instance_id, clean_tid)
                if callable(getattr(store, "first_completed_thread_turn", None))
                else None
            )
            if not first_turn:
                return None
            user_clean = redact(strip_chat_node_citation(str(first_turn.get("content") or "")))[:600]
            reply_clean = redact(str(first_turn.get("reply") or ""))[:800]
            if not user_clean and not reply_clean:
                return None
            system_prompt = (
                "Summarize the conversation topic into ONE very short, specific title. "
                "Output ONLY the title text — no quotes, no prefix like 'Title:', no markdown, no trailing period. "
                "If the conversation is in Chinese, write 6-16 Chinese characters. "
                "If in English, write 3-7 words."
            )
            user_prompt = f"User:\n{user_clean or '(image attachment)'}\n\nAssistant:\n{reply_clean}"
            if llm_invoker is not None:
                raw_title = llm_invoker(system_prompt, user_prompt)
            else:
                from .desktop_driver import _read_saved_host_environment
                from .opencode_provider import ACTIVE_CHAT_USE_LIVE_SETTINGS, ModPortModelClient

                model_id, effort, policy = _resolve_chat_summary_model(store, header)
                if not model_id or policy is None:
                    return None
                saved_env = _read_saved_host_environment(store, instance_id)
                provider_env = {**saved_env, "MODPORT_DATA_ROOT": str(store.root)}
                client = ModPortModelClient(model_policy=policy, default_timeout=20.0, env=provider_env)
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ]
                token = ACTIVE_CHAT_USE_LIVE_SETTINGS.set(True)
                try:
                    resp = client.complete_turn(
                        messages,
                        [],
                        model=model_id,
                        reasoning=effort,
                        timeout_seconds=20.0,
                        max_output_tokens=512,
                    )
                finally:
                    ACTIVE_CHAT_USE_LIVE_SETTINGS.reset(token)
                raw_title = str(getattr(resp, "text", None) or "").strip()
            cleaned = clean_generated_thread_title(raw_title)
            if len(cleaned) < 2:
                return None
            store.set_chat_thread_title(instance_id, clean_tid, cleaned, source="llm")
            return cleaned
    except BlockingIOError:
        return None
    except Exception:
        return None


def spawn_thread_title_summary(
    store: Any,
    instance_id: str,
    thread_id: str,
    *,
    header: Mapping[str, Any] | None = None,
) -> threading.Thread:
    """Launch background daemon thread to summarize a Supervisor conversation title."""
    worker = threading.Thread(
        target=summarize_chat_thread_title,
        kwargs={"store": store, "instance_id": instance_id, "thread_id": thread_id, "header": header},
        name=f"modport-chat-title-{instance_id[:12]}",
        daemon=True,
    )
    worker.start()
    return worker


def _dispatch_chat(
    store,
    agent_app,
    request,
    header,
    snapshot,
    app,
    *,
    instance_id: str | None = None,
    on_demand: bool = False,
    clock: Any = time.time,
):
    import json

    run_state = str(snapshot.get("state") or "")
    is_ondemand_advisory = bool(on_demand)
    run_cfg = read_run_config_readonly(header["run_dir"], header.get("run_id"))
    budget = effective_run_budget(header, run_cfg)
    limit = budget.get("max_agent_assignments")
    if not is_ondemand_advisory:
        if request["state"] == "queued" and limit is not None and int(app.get("agent_assignments", 0) or 0) >= int(limit):
            store.fail_message(request["id"], "原有 assignment 预算已用完，监督消息未调度；没有延长预算。")
            return False
        if request["state"] == "queued" and read_sdk_token_budget_readonly(header["run_dir"], header.get("run_id"))["exhausted"]:
            store.fail_message(request["id"], "原有 Token 预算已用完，监督消息未调度；没有延长预算。")
            return False
    if agent_app is None or not callable(getattr(agent_app, "ask", None)):
        return False
    task_id = f"desktop.chat.{request['id']}"
    attachments = parse_message_attachments(request.get("attachments_json"))
    effective_model, model_override = _resolve_chat_supervisor_model(store, header)
    raw_req_override = request.get("model_override_json")
    if isinstance(raw_req_override, str) and raw_req_override.strip():
        try:
            parsed_ov = json.loads(raw_req_override)
            if isinstance(parsed_ov, Mapping) and isinstance(parsed_ov.get("model"), str) and parsed_ov["model"].strip():
                ov_model = resolve_model_id(parsed_ov["model"].strip())
                ov_effort = str(parsed_ov.get("reasoning_effort") or parsed_ov.get("reasoning") or "").strip()
                effective_model = ov_model
                model_override = {"model": ov_model, **({"reasoning": ov_effort} if ov_effort else {})}
        except (ValueError, TypeError):
            pass
    raw_tid = request.get("thread_id")
    thread_id = str(raw_tid).strip() if isinstance(raw_tid, str) and raw_tid.strip() else DEFAULT_CHAT_THREAD_ID
    eff_inst = instance_id or request.get("instance") or managed_instance_id(header)
    thread_history = (
        store.thread_history(eff_inst, thread_id, exclude_message_id=request["id"], limit=10)
        if eff_inst and callable(getattr(store, "thread_history", None))
        else []
    )
    payload: dict[str, Any] = {
        "kind": "desktop_chat",
        "desktop_chat": True,
        "thread_id": thread_id,
        "message_id": request["id"],
        "message": request["content"],
        "evidence": build_chat_evidence(snapshot, header),
    }
    if thread_history:
        payload["thread_history"] = thread_history
    if attachments:
        payload["attachments"] = attachments
    if model_override is not None:
        payload["chat_model_override"] = model_override
    if request["state"] == "running" and not request.get("claim_id"):
        if request.get("request_id") and request.get("payload_json"):
            store.reconnect_message(request["id"], request["request_id"], json.loads(request["payload_json"]))
        elif callable(getattr(agent_app, "list_invocations", None)):
            # A truncated SDK scan cannot prove uniqueness for pre-upgrade messages.
            rows = agent_app.list_invocations(agent="supervisor", run_id=str(header["run_id"]), limit=1001)
            matches = [r for r in rows if isinstance(r.get("input"), Mapping) and
                       r["input"].get("message_id") == request["id"] and r["input"].get("kind") == "desktop_chat"
                       and r["input"].get("message") == request["content"]]
            if len(rows) <= 1000 and len(matches) == 1:
                store.reconnect_message(request["id"], matches[0]["request_id"], matches[0]["input"])
    claim = store.claim_message(request["id"], payload)
    if claim is None:
        return False
    claimed_payload = json.loads(claim["payload_json"])
    claimed_override = claimed_payload.get("chat_model_override")
    if isinstance(claimed_override, Mapping) and isinstance(claimed_override.get("model"), str):
        effective_model = claimed_override["model"]
    has_images = bool(claimed_payload.get("attachments"))

    # For on-demand advisory chat (post-delivery, paused, cancelled, or budget-exhausted runs),
    # detach from the parent build budget scope while still attributing the invocation to root_run_id.
    tstate = compute_time_budget_state(header["run_dir"], header.get("run_id"), header, now=float(clock()))
    deadline_expired = bool(tstate["exhausted"])
    deadline_paused = bool(tstate["paused"])
    sdk_parent_unusable = False
    if is_ondemand_advisory:
        budget_mgr = getattr(agent_app, "budget", None)
        has_scope_fn = getattr(budget_mgr, "has_scope", None)
        if callable(has_scope_fn):
            parent_scope = f"run:{header['run_id']}"
            try:
                has_scope_val = has_scope_fn(parent_scope)
            except Exception:
                has_scope_val = None
            if has_scope_val is False:
                sdk_parent_unusable = True
            elif has_scope_val is True:
                snap_fn = getattr(budget_mgr, "snapshot", None)
                if callable(snap_fn):
                    try:
                        b_snap = snap_fn(parent_scope)
                    except Exception:
                        b_snap = None
                    if isinstance(b_snap, Mapping):
                        b_lim = b_snap.get("limits") if isinstance(b_snap.get("limits"), Mapping) else {}
                        b_used = b_snap.get("used") if isinstance(b_snap.get("used"), Mapping) else {}
                        b_dl = b_lim.get("deadline")
                        if isinstance(b_dl, (int, float)) and not isinstance(b_dl, bool) and b_dl <= float(clock()):
                            sdk_parent_unusable = True
                        for key in ("agent_calls", "tokens"):
                            cap = b_lim.get(key)
                            used = int(b_used.get(key, 0) or 0)
                            if isinstance(cap, (int, float)) and not isinstance(cap, bool) and used >= cap:
                                sdk_parent_unusable = True
    detach_parent_budget = is_ondemand_advisory and (
        run_state == "cancelled"
        or deadline_paused
        or deadline_expired
        or sdk_parent_unusable
        or bool(read_sdk_token_budget_readonly(header["run_dir"], header.get("run_id")).get("exhausted"))
        or (limit is not None and int(app.get("agent_assignments", 0) or 0) >= int(limit))
    )
    ask_kwargs: dict[str, Any] = {
        "request_id": claim["request_id"],
        "root_run_id": str(header["run_id"]),
    }
    if not detach_parent_budget:
        ask_kwargs["parent_budget_scope_id"] = f"run:{header['run_id']}"
        ask_kwargs["charge_parent_call"] = True
    else:
        ask_kwargs["parent_budget_scope_id"] = None
        ask_kwargs["charge_parent_call"] = False

    try:
        resp = agent_app.ask("supervisor", claimed_payload, **ask_kwargs)
        raw_reply = (
            getattr(resp, "output_text", None)
            or (resp.get("reason") if isinstance(resp, Mapping) else None)
            or getattr(resp, "reason", None)
            or str(resp)
        )
        text = str(raw_reply).strip()
        if not text:
            raise RuntimeError("Supervisor returned an empty answer")
        completed = store.complete_message(request["id"], text[:24000], task_id=task_id, claim_id=claim["claim_id"])
        if completed and eff_inst:
            try:
                from dispatcher_sdk.agents import AgentApp

                is_real_agent_app = isinstance(agent_app, AgentApp)
            except Exception:
                is_real_agent_app = False
            if is_real_agent_app:
                spawn_thread_title_summary(store, eff_inst, thread_id, header=header)
        return completed
    except Exception as error:
        if is_multimodal_unsupported_error(error, has_images=has_images):
            store.fail_message(
                request["id"],
                redact(str(error)),
                claim_id=claim["claim_id"],
                error_code="multimodal_unsupported",
                error_model=effective_model,
            )
        else:
            store.fail_message(request["id"], redact(str(error)), claim_id=claim["claim_id"])
        return False
