"""Advisory desktop conversations processed inside the active Driver's mounted AgentApp."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import time
from typing import Any

from .desktop_state import (
    DEFAULT_CHAT_THREAD_ID,
    TERMINAL,
    _read_delivery_summary,
    managed_instance_id,
    managed_state,
    parse_message_attachments,
    read_json,
    read_sdk_token_budget_readonly,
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
    if snapshot.get("state") == "cancelled":
        store.fail_message(request["id"], "实例已取消，监督消息未调度。")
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
    is_post_delivery = on_demand and run_state == "succeeded"
    run_cfg = read_run_config_readonly(header["run_dir"], header.get("run_id"))
    budget = effective_run_budget(header, run_cfg)
    limit = budget.get("max_agent_assignments")
    if not is_post_delivery:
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

    # For post-delivery on-demand chat after the original build deadline passed, avoid failing on the old run deadline
    # while still attributing the invocation to root_run_id.
    tstate = compute_time_budget_state(header["run_dir"], header.get("run_id"), header, now=float(clock()))
    deadline_expired = bool(tstate["exhausted"])
    detach_parent_budget = is_post_delivery and (
        deadline_expired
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
        return store.complete_message(request["id"], text[:24000], task_id=task_id, claim_id=claim["claim_id"])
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
