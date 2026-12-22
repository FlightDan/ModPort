"""Thin stateless host runtime mounting ModPortModelClient and context-bound tools onto SDK AgentApp."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from copy import deepcopy
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import zipfile
from typing import Any, Iterator

from dispatcher_sdk import AgentApp, DurableAgentRuntime
from dispatcher_sdk.agents.model_client import ModelClient
from dispatcher_sdk.agents.ports import HostExecutionPort, RuntimeRequest, RuntimeResult
from dispatcher_sdk.core.errors import AdapterError
from dispatcher_sdk.workflows import Decision

from .evidence import read_json
from .execution_budget import (
    UNLIMITED_ADAPTER_MAX_TURNS,
    UNLIMITED_AGENT_SPEC_SECONDS,
    UNLIMITED_MODEL_HTTP_TIMEOUT,
    is_unlimited_budget,
    unlimited_budget_from_env,
)
from .model_policy import fallback_models_for_role, load_model_config, resolve_model, validate_model_config
from .opencode_provider import (
    ACTIVE_CHAT_IMAGES,
    ModPortModelClient,
    bind_chat_multimodal_context,
    is_multimodal_unsupported_error,
    is_quota_exhausted_error,
    resolve_model_id,
)
from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path, sdk_state_dir
from .shared_environment import storage_root_context
from .triad_contracts import MODPORT_AGENT_SPEC


@dataclass(frozen=True, slots=True)
class AgentRuntimeContext:
    """Immutable per-Run execution context bound into custom tool closures without os.environ mutation."""

    run_dir: Path
    storage_root: Path | None = None
    deadline_epoch: float | None = None
    runtime_selection: Mapping[str, Any] | None = None
    model_policy: Mapping[str, Any] | None = None


ACTIVE_RUNTIME_CTX: ContextVar[AgentRuntimeContext | None] = ContextVar("modport_agent_runtime_ctx", default=None)


@contextmanager
def bind_agent_runtime_context(rt_ctx: AgentRuntimeContext) -> Iterator[AgentRuntimeContext]:
    token = ACTIVE_RUNTIME_CTX.set(rt_ctx)
    try:
        with storage_root_context(rt_ctx.storage_root):
            yield rt_ctx
    finally:
        ACTIVE_RUNTIME_CTX.reset(token)


def build_spec_with_model_policy(
    model_policy: Mapping[str, Any] | None = None,
    *,
    unlimited_budget: bool = False,
) -> dict[str, Any]:
    """Return a validated copy of MODPORT_AGENT_SPEC with per-role model and fallback selections applied."""
    spec = deepcopy(MODPORT_AGENT_SPEC)
    if unlimited_budget:
        spec["defaults"]["budget"] = {
            **spec["defaults"]["budget"],
            "seconds": UNLIMITED_AGENT_SPEC_SECONDS,
            "agent_calls": None,
            "model_turns": None,
            "tokens": None,
        }
    policy = validate_model_config(model_policy) if model_policy is not None else load_model_config()
    comp_model_id, comp_effort = resolve_model(policy, "prompt_summary")
    norm_comp_model = resolve_model_id(comp_model_id)
    for role_name, role_cfg in spec["agents"].items():
        model_id, effort = resolve_model(policy, role_name)
        norm_primary = resolve_model_id(model_id)
        fallbacks = [
            resolve_model_id(fb_model)
            for fb_model, _fb_eff in fallback_models_for_role(policy, role_name, primary_model=model_id)
        ]
        rt = dict(role_cfg.get("runtime") or spec["defaults"]["runtime"])
        rt["model"] = norm_primary
        rt["reasoning"] = effort
        rt["fallbacks"] = fallbacks
        rt["compaction_model"] = norm_comp_model
        rt["compaction_reasoning"] = comp_effort
        role_cfg["runtime"] = rt
    return spec


def _matches_owned_path(rel_path: str, patterns: list[str]) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("/")
    if norm.startswith(".modport/"):
        return True
    from .goal_planning import matches_owned_pattern

    for raw_pat in patterns:
        pat = str(raw_pat).replace("\\", "/").strip("/")
        if not pat:
            continue
        try:
            if matches_owned_pattern(norm, pat):
                return True
        except ValueError:
            pass
    return False


def _extract_string_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        s = raw.strip()
        return [s] if s else []
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


def _extract_path_list(ws: Path, *candidates: Any) -> list[str]:
    for cand in candidates:
        if not isinstance(cand, (list, tuple)):
            continue
        items: list[str] = []
        for raw_item in cand:
            if not isinstance(raw_item, str):
                continue
            s = raw_item.strip()
            if not s:
                continue
            if (";" in s or s.startswith("...") or (" " in s and "/" not in s and "\\" not in s)) and not (ws / s).exists():
                continue
            items.append(s)
        if items:
            return items
    return []


def _try_parse_json_object(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, Mapping):
        return dict(raw)
    if not isinstance(raw, str):
        return None
    txt = raw.strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            txt = "\n".join(lines[1:-1]).strip()
    if not txt.startswith("{"):
        return None
    try:
        parsed = json.loads(txt)
    except json.JSONDecodeError:
        return None
    return dict(parsed) if isinstance(parsed, Mapping) else None


def _extract_summary_line(doc_path: Path, fallback: str) -> str:
    if not doc_path.is_file():
        raise AdapterError(f"required role artifact missing: {doc_path.name}", code="missing_role_artifact")
    for line in doc_path.read_text(encoding="utf-8", errors="replace").splitlines():
        cleaned = line.strip().lstrip("#*- ").strip()
        if cleaned:
            return cleaned[:240]
    return fallback


_SUPERVISOR_CUSTOM_TOOLS: tuple[str, ...] = ("proof",)
_READONLY_STAGE_CUSTOM_TOOLS: tuple[str, ...] = ("graph", "archive")
_AUTHORING_STAGE_CUSTOM_TOOLS: tuple[str, ...] = ("build", "graph", "archive")
_PROBE_ADAPTER_CUSTOM_TOOLS: tuple[str, ...] = ("archive",)
ROLE_ALLOWED_CUSTOM_TOOLS: dict[str, tuple[str, ...]] = {
    "environment_repair": (),
    "supervisor": _SUPERVISOR_CUSTOM_TOOLS,
    "code_review": _READONLY_STAGE_CUSTOM_TOOLS,
    "skill_review": (),
    "architect": _AUTHORING_STAGE_CUSTOM_TOOLS,
    "coder": _AUTHORING_STAGE_CUSTOM_TOOLS,
    "skill_diff": (),
    "probe_adapter": _PROBE_ADAPTER_CUSTOM_TOOLS,
}


class StructuredRoleAdapter(DurableAgentRuntime):
    """Thin adapter validating workspace role outputs and extracting <4 KiB Triad schemas before wipe."""

    def __init__(
        self,
        *,
        model_client: ModelClient | None = None,
        db: Any = None,
        max_turns_per_invocation: int = 256,
        run_dir: Path | str | None = None,
        tool_resource_meter: bool | None = None,
        expose_working_goal: bool | None = None,
    ) -> None:
        super().__init__(model_client=model_client, db=db, max_turns_per_invocation=max_turns_per_invocation)
        self._run_dir = Path(run_dir).resolve() if run_dir is not None else None
        self._tool_resource_meter = tool_resource_meter
        self._expose_working_goal = expose_working_goal

    def _prepare_role_request(self, request: RuntimeRequest) -> RuntimeRequest:
        eff_meta = dict(request.metadata or {})
        rt_cfg = dict((request.config or {}).get("runtime") or {})
        eff_expose_wg = (
            self._expose_working_goal
            if self._expose_working_goal is not None
            else bool(rt_cfg.get("expose_working_goal", "goal" in _AUTHORING_STAGE_CUSTOM_TOOLS))
        )
        eff_meta.setdefault("expose_publish", False)
        if self._tool_resource_meter is not None:
            eff_meta["tool_resource_meter"] = bool(self._tool_resource_meter)
        elif "tool_resource_meter" in rt_cfg:
            eff_meta["tool_resource_meter"] = bool(rt_cfg["tool_resource_meter"])
        else:
            eff_meta.setdefault("tool_resource_meter", False)

        allowed_names = ROLE_ALLOWED_CUSTOM_TOOLS.get(request.agent)
        acc_cfg = (request.config or {}).get("access") or {}
        if not (isinstance(acc_cfg, Mapping) and any(acc_cfg.get(k) for k in ("invoke", "send", "cancel"))):
            eff_meta["allow_coordination"] = False
        if allowed_names is not None:
            raw_specs = eff_meta.get("custom_tool_specs") or ()
            by_name = {
                str(cs["name"]): dict(cs)
                for cs in raw_specs
                if isinstance(cs, Mapping) and cs.get("name")
            }
            eff_names = list(allowed_names)
            if not eff_expose_wg:
                eff_names = [n for n in eff_names if n != "goal"]
            elif request.agent in ("architect", "coder", "skill_diff") and "goal" not in eff_names:
                eff_names.append("goal")
            eff_meta["custom_tool_specs"] = [by_name[name] for name in eff_names if name in by_name]

        eff_input = request.input
        if request.agent == "architect" and isinstance(request.input, Mapping) and "phase" not in request.input:
            ws = Path(request.workspace) if request.workspace else None
            is_plan = "inventory" in request.input or bool(ws and (ws / ".modport/in/migration-inventory.json").is_file())
            eff_input = {"phase": "plan_author" if is_plan else "env_adapt", **dict(request.input)}
        if request.agent == "coder" and isinstance(request.input, Mapping):
            ws = Path(request.workspace)
            unit_id = str(request.input.get("unit") or "").strip()
            resolved_goal: Mapping[str, Any] | None = None
            goal_file = ws / ".modport" / "in" / "coder-goal.json"
            if goal_file.is_file():
                try:
                    loaded_g = json.loads(goal_file.read_text(encoding="utf-8"))
                    if isinstance(loaded_g, Mapping):
                        resolved_goal = loaded_g
                except (OSError, json.JSONDecodeError):
                    resolved_goal = None
            if resolved_goal is None and unit_id and unit_id != "__integrate__":
                plan_file = ws / ".modport" / "in" / "development-plan.json"
                if plan_file.is_file():
                    try:
                        plan_doc = json.loads(plan_file.read_text(encoding="utf-8"))
                        if isinstance(plan_doc, Mapping):
                            ug = (plan_doc.get("unit_goals") or {}).get(unit_id)
                            if isinstance(ug, Mapping):
                                resolved_goal = ug
                            else:
                                from .goal_planning import build_unit_goal_doc

                                resolved_goal = build_unit_goal_doc(ws, plan_doc=plan_doc, unit=unit_id)
                    except (OSError, ValueError, json.JSONDecodeError):
                        resolved_goal = None
            cloned_in: dict[str, Any] | None = None
            if resolved_goal is not None and "coder_goal" not in request.input and not goal_file.is_file():
                cloned_in = dict(request.input)
                cloned_in["coder_goal"] = dict(resolved_goal)

            if self._run_dir is not None:
                diag_dir = self._run_dir / "artifacts" / "diagnostics"
                diag_log = diag_dir / "target-build.log"
                has_rework = "_sdk_rework_feedback" in request.input
                if (has_rework or diag_log.is_file()) and diag_log.is_file() and not diag_log.is_symlink():
                    if unit_id == "__integrate__":
                        owned_paths = ["**"]
                    else:
                        owned_paths = _extract_string_list((resolved_goal or {}).get("owned_paths"))
                        if not owned_paths:
                            goal_in = request.input.get("goal") or request.input.get("coder_goal")
                            if isinstance(goal_in, Mapping):
                                inner = goal_in.get("data") if isinstance(goal_in.get("data"), Mapping) else goal_in
                                owned_paths = _extract_string_list(inner.get("owned_paths") if isinstance(inner, Mapping) else None)
                    if owned_paths:
                        from .goal_planning import slice_unit_compiler_diagnostics

                        try:
                            log_text = diag_log.read_text(encoding="utf-8", errors="replace")
                            sliced = slice_unit_compiler_diagnostics(log_text, owned_paths, workspace=ws)
                            if cloned_in is None:
                                cloned_in = dict(request.input)
                            cloned_in["_modport_unit_compile_diagnostics"] = sliced
                        except OSError:
                            pass

                if has_rework or unit_id == "__integrate__":
                    gate_diags: dict[str, Any] = {}
                    for gate_key, fname in (
                        ("manifest_alignment", "manifest-alignment-report.json"),
                        ("server_probe", "neoforge-server-probe-report.json"),
                        ("client_probe", "neoforge-client-probe-report.json"),
                    ):
                        gp = diag_dir / fname
                        if not (gp.is_file() and not gp.is_symlink()):
                            continue
                        try:
                            gdoc = json.loads(gp.read_text(encoding="utf-8", errors="replace"))
                        except (OSError, json.JSONDecodeError):
                            continue
                        if not isinstance(gdoc, Mapping) or gdoc.get("status") != "failed":
                            continue
                        entry_diag: dict[str, Any] = {
                            "status": "failed",
                            "errors": [str(e)[:400] for e in (gdoc.get("errors") or ())[:24]],
                        }
                        rt_al = gdoc.get("runtime_alignment")
                        if isinstance(rt_al, Mapping) and rt_al.get("errors"):
                            entry_diag["runtime_alignment_errors"] = [str(e)[:400] for e in (rt_al.get("errors") or ())[:16]]
                        lt = str(gdoc.get("log_tail") or "").strip()
                        if lt:
                            entry_diag["log_tail"] = lt[:4000]
                        gate_diags[gate_key] = entry_diag
                    if gate_diags:
                        if cloned_in is None:
                            cloned_in = dict(request.input)
                        cloned_in["_modport_gate_diagnostics"] = gate_diags
            if request.workspace:
                hints_doc: Mapping[str, Any] | None = None
                has_rework_input = "_sdk_rework_feedback" in request.input
                hint_candidates: list[Path] = []
                if self._run_dir is not None and has_rework_input:
                    hint_candidates.append(self._run_dir / "artifacts" / "deterministic-hints.json")
                hint_candidates.append(ws / ".modport" / "in" / "deterministic-hints.json")
                if self._run_dir is not None and not has_rework_input:
                    hint_candidates.append(self._run_dir / "artifacts" / "deterministic-hints.json")
                for hp in hint_candidates:
                    if not (hp.is_file() and not hp.is_symlink()):
                        continue
                    try:
                        loaded_h = json.loads(hp.read_text(encoding="utf-8", errors="replace"))
                        if isinstance(loaded_h, Mapping) and (
                            "scan_findings" in loaded_h or "mixin_target_check" in loaded_h
                        ):
                            hints_doc = loaded_h
                            break
                    except (OSError, json.JSONDecodeError):
                        continue
                if hints_doc is None and self._run_dir is not None:
                    locked_doc: Mapping[str, Any] | None = None
                    for lp in (
                        ws / ".modport" / "in" / "locked-manifest.json",
                        self._run_dir / "artifacts" / "locked-manifest.json",
                    ):
                        if lp.is_file() and not lp.is_symlink():
                            try:
                                loaded_l = json.loads(lp.read_text(encoding="utf-8", errors="replace"))
                                if isinstance(loaded_l, Mapping):
                                    locked_doc = loaded_l
                                    break
                            except (OSError, json.JSONDecodeError):
                                continue
                    if locked_doc is not None:
                        try:
                            from .atomic_resource import atomic_publish_file
                            from .mixin_target_check import verify_mixin_targets

                            mixin_doc = verify_mixin_targets(ws, run_root=self._run_dir, manifest=locked_doc)
                            if mixin_doc.get("mixin_check_complete"):
                                computed_hints: dict[str, Any] = {
                                    "schema_version": 1,
                                    "workflow_mode": "migration",
                                    "candidate_commit": "0" * 40,
                                    "scan_complete": False,
                                    "missing_skill_kinds": [],
                                    "scan_finding_count": 0,
                                    "scan_findings": [],
                                    "scan_findings_truncated": False,
                                    "manual_checks": [],
                                    "known_gaps": [],
                                    "mixin_target_check": mixin_doc,
                                    "acceptance_evidence": False,
                                }
                                hints_doc = computed_hints
                                art_dir = self._run_dir / "artifacts"
                                if art_dir.is_dir() and not art_dir.is_symlink():
                                    atomic_publish_file(
                                        art_dir / "deterministic-hints.json",
                                        json.dumps(computed_hints, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                                    )
                        except Exception:
                            pass
                if hints_doc is not None and not hints_doc.get("skipped"):
                    if unit_id == "__integrate__":
                        hint_paths = ["**"]
                    else:
                        hint_paths = _extract_string_list((resolved_goal or {}).get("owned_paths")) or ["**"]
                    has_goal_hints = bool(isinstance(resolved_goal, Mapping) and "deterministic_hints" in resolved_goal)
                    if unit_id == "__integrate__" or not has_goal_hints:
                        from .goal_planning import slice_deterministic_hints_for_paths

                        sliced_hints = slice_deterministic_hints_for_paths(hints_doc, hint_paths, workspace=ws)
                        if cloned_in is None:
                            cloned_in = dict(request.input)
                        cloned_in["_modport_deterministic_hints"] = sliced_hints
                if self._run_dir is not None and "_modport_wiki_pitfalls" not in request.input:
                    try:
                        from .graph_rag import match_wiki_pitfalls_for_unit, run_graph_path, sync_run_graph

                        wiki_pages_dir = self._run_dir / "artifacts" / "wiki" / "pages"
                        g_path = run_graph_path(self._run_dir)
                        if wiki_pages_dir.is_dir() or g_path.is_file():
                            sync_run_graph(self._run_dir, workspace=ws)
                            if unit_id == "__integrate__":
                                unit_paths = ["**"]
                            else:
                                unit_paths = _extract_string_list((resolved_goal or {}).get("owned_paths"))
                                if not unit_paths:
                                    goal_in = request.input.get("goal") or request.input.get("coder_goal")
                                    if isinstance(goal_in, Mapping):
                                        inner = goal_in.get("data") if isinstance(goal_in.get("data"), Mapping) else goal_in
                                        unit_paths = _extract_string_list(
                                            inner.get("owned_paths") if isinstance(inner, Mapping) else None
                                        )
                                unit_paths = unit_paths or ["**"]
                            cur_in = cloned_in if cloned_in is not None else request.input
                            err_blocks: list[Any] = []
                            raw_init_errs = cur_in.get("initial_compile_errors")
                            if isinstance(raw_init_errs, list):
                                err_blocks.extend(raw_init_errs[:24])
                            unit_diag = cur_in.get("_modport_unit_compile_diagnostics")
                            if isinstance(unit_diag, Mapping) and isinstance(unit_diag.get("owned_blocks"), list):
                                err_blocks.extend(unit_diag["owned_blocks"][:16])
                            pitfalls = match_wiki_pitfalls_for_unit(
                                g_path,
                                workspace=ws,
                                owned_paths=unit_paths,
                                compiler_errors=err_blocks,
                                limit=8,
                            )
                            if pitfalls:
                                if cloned_in is None:
                                    cloned_in = dict(request.input)
                                cloned_in["_modport_wiki_pitfalls"] = pitfalls
                    except Exception:
                        pass
            if cloned_in is not None:
                eff_input = cloned_in

        if request.agent == "code_review" and isinstance(request.input, Mapping) and self._run_dir is not None:
            cloned_review: dict[str, Any] = dict(request.input)
            changed_review = False
            src_meta_p = self._run_dir / "artifacts" / "source.json"
            if src_meta_p.is_file() and not src_meta_p.is_symlink():
                try:
                    src_doc = json.loads(src_meta_p.read_text(encoding="utf-8", errors="replace"))
                except (OSError, json.JSONDecodeError):
                    src_doc = None
                if isinstance(src_doc, Mapping):
                    baseline: dict[str, Any] = {
                        k: str(src_doc[k])
                        for k in ("source_commit", "source_minecraft", "source_loader", "source_loader_version")
                        if src_doc.get(k)
                    }
                    req_p = self._run_dir / "request.json"
                    if len(baseline) < 4 and req_p.is_file() and not req_p.is_symlink():
                        try:
                            req_doc = json.loads(req_p.read_text(encoding="utf-8", errors="replace"))
                            if isinstance(req_doc, Mapping):
                                for k in ("source_minecraft", "source_loader", "source_loader_version"):
                                    if k not in baseline and req_doc.get(k):
                                        baseline[k] = str(req_doc[k])
                        except (OSError, json.JSONDecodeError):
                            pass
                    if baseline.get("source_commit"):
                        baseline["read_tool"] = (
                            "archive("
                            "path='/modport-minecraft-artifacts', context='original', "
                            "source_kind='mod', query=...|member=...)"
                        )
                    if baseline:
                        cloned_review["_modport_source_baseline"] = baseline
                        changed_review = True

            db_path = sdk_state_db_path(self._run_dir)
            if db_path.is_file() and not db_path.is_symlink():
                dec_ctx = request.input.get("_sdk_decision_context")
                if not isinstance(dec_ctx, Mapping):
                    dec_ctx = (request.metadata or {}).get("decision_context")
                loop_key = str((dec_ctx or {}).get("loop_key") or "").strip() if isinstance(dec_ctx, Mapping) else ""
                try:
                    with closing(open_sdk_state_readonly(db_path)) as conn:
                        if loop_key:
                            rows = conn.execute(
                                "SELECT round_num, action, reason, instructions FROM wf_decisions "
                                "WHERE source_kind = 'review' AND applied = 1 AND loop_key = ? "
                                "ORDER BY round_num DESC, created_at DESC LIMIT 6",
                                (loop_key,),
                            ).fetchall()
                        else:
                            rows = conn.execute(
                                "SELECT round_num, action, reason, instructions FROM wf_decisions "
                                "WHERE source_kind = 'review' AND applied = 1 "
                                "ORDER BY round_num DESC, created_at DESC LIMIT 6",
                            ).fetchall()
                    prior_reviews = [
                        {
                            "round": int(r[0] or 0),
                            "action": str(r[1] or ""),
                            "reason": str(r[2] or "")[:300],
                            "instructions_excerpt": str(r[3] or "")[:600],
                        }
                        for r in reversed(rows)
                    ]
                    if prior_reviews:
                        cloned_review["_modport_prior_review_decisions"] = prior_reviews
                        changed_review = True
                except (OSError, sqlite3.Error):
                    pass

            if changed_review:
                eff_input = cloned_review

        eff_config = request.config
        if request.agent == "supervisor" and isinstance(request.input, Mapping) and request.input.get("desktop_chat"):
            override = request.input.get("chat_model_override")
            if isinstance(override, Mapping) and isinstance(override.get("model"), str) and override["model"].strip():
                eff_config = deepcopy(dict(request.config or {}))
                rt_override = dict(eff_config.get("runtime") or {})
                rt_override["model"] = resolve_model_id(override["model"].strip())
                if isinstance(override.get("reasoning"), str) and override["reasoning"].strip():
                    rt_override["reasoning"] = override["reasoning"].strip()
                rt_override["fallbacks"] = []
                eff_config["runtime"] = rt_override

        return RuntimeRequest(
            invocation_id=request.invocation_id,
            agent=request.agent,
            config=eff_config,
            prompt=request.prompt,
            input=eff_input,
            workspace=request.workspace,
            state_dir=request.state_dir,
            session_id=request.session_id,
            deadline=request.deadline,
            metadata=eff_meta,
        )

    _MAX_MICRO_REPAIRS = 2
    _REPAIRABLE_OUTPUT_CODES = frozenset({
        "missing_role_artifact",
        "missing_plan_artifact",
        "invalid_plan_tasks",
        "env_prepare_edited_sources",
        "missing_goal_report",
        "invalid_goal_report",
        "owned_paths_violation",
        "missing_skill_artifact",
        "invalid_skill_archive",
        "missing_probe_artifact",
        "missing_decision",
    })

    def _execute_once_with_fallback(self, prepared: RuntimeRequest, host_port: HostExecutionPort) -> RuntimeResult:
        rt_cfg = dict((prepared.config or {}).get("runtime") or {})
        fallbacks = [str(m) for m in (rt_cfg.get("fallbacks") or ()) if str(m).strip()]
        try:
            return super().execute(prepared, host_port)
        except AdapterError as exc:
            if (
                not fallbacks
                or host_port.cancelled()
                or is_quota_exhausted_error(exc)
                or getattr(exc, "code", None) == "multimodal_unsupported"
                or is_multimodal_unsupported_error(exc, has_images=bool(ACTIVE_CHAT_IMAGES.get()))
            ):
                raise
            fb_cfg = deepcopy(dict(prepared.config))
            fb_cfg.setdefault("runtime", {})["model"] = fallbacks[0]
            fb_req = RuntimeRequest(
                invocation_id=prepared.invocation_id, agent=prepared.agent, config=fb_cfg,
                prompt=prepared.prompt, input=prepared.input, workspace=prepared.workspace,
                state_dir=prepared.state_dir, session_id=prepared.session_id,
                deadline=prepared.deadline, metadata=prepared.metadata,
            )
            return super().execute(fb_req, host_port)

    def _load_desktop_chat_images(self, request: RuntimeRequest) -> list[dict[str, Any]]:
        if (
            request.agent != "supervisor"
            or not isinstance(request.input, Mapping)
            or not request.input.get("desktop_chat")
            or self._run_dir is None
        ):
            return []
        raw_atts = request.input.get("attachments")
        if not isinstance(raw_atts, list) or not raw_atts:
            return []
        import base64
        from .desktop_state import read_chat_attachment_bytes

        loaded: list[dict[str, Any]] = []
        for item in raw_atts:
            if not isinstance(item, Mapping):
                continue
            att_id = str(item.get("id") or "")
            if not att_id:
                continue
            raw, meta = read_chat_attachment_bytes(self._run_dir, att_id, expected_meta=item)
            loaded.append({
                **meta,
                "base64": base64.b64encode(raw).decode("ascii"),
            })
        return loaded

    def execute(self, request: RuntimeRequest, host_port: HostExecutionPort) -> RuntimeResult:
        import time as _time
        from contextlib import nullcontext

        cur_req = self._prepare_role_request(request)
        is_desktop_chat = bool(
            cur_req.agent == "supervisor"
            and isinstance(cur_req.input, Mapping)
            and cur_req.input.get("desktop_chat")
        )
        chat_images = self._load_desktop_chat_images(cur_req) if is_desktop_chat else []
        use_live_settings = bool(
            is_desktop_chat
            and (
                (isinstance(cur_req.input, Mapping) and cur_req.input.get("chat_model_override"))
                or os.environ.get("MODPORT_DATA_ROOT")
            )
        )
        chat_ctx = (
            bind_chat_multimodal_context(images=chat_images, use_live_settings=use_live_settings)
            if (is_desktop_chat and (chat_images or use_live_settings))
            else nullcontext()
        )
        with chat_ctx:
            res = self._execute_once_with_fallback(cur_req, host_port)
            while True:
                try:
                    final_out = self._finalize_output(cur_req, res.output)
                    return RuntimeResult(output=final_out, session_id=res.session_id, metadata=res.metadata)
                except AdapterError as exc:
                    cur_round = int((cur_req.metadata or {}).get("goal_round", 0))
                    can_repair = (
                        exc.code in self._REPAIRABLE_OUTPUT_CODES
                        and cur_round < self._MAX_MICRO_REPAIRS
                        and not host_port.cancelled()
                        and (cur_req.deadline is None or _time.time() < cur_req.deadline)
                    )
                    if not can_repair:
                        raise
                    repair_meta = dict(cur_req.metadata or {})
                    repair_meta["goal_round"] = cur_round + 1
                    repair_meta["goal_feedback"] = f"{exc.code}: {exc}"
                    cur_req = RuntimeRequest(
                        invocation_id=cur_req.invocation_id,
                        agent=cur_req.agent,
                        config=cur_req.config,
                        prompt=cur_req.prompt,
                        input=cur_req.input,
                        workspace=cur_req.workspace,
                        state_dir=cur_req.state_dir,
                        session_id=res.session_id or cur_req.session_id,
                        deadline=cur_req.deadline,
                        metadata=repair_meta,
                    )
                    res = self._execute_once_with_fallback(cur_req, host_port)

    def _finalize_output(self, request: RuntimeRequest, raw_out: Any) -> Any:
        role = request.agent
        ws = Path(request.workspace)
        inp = request.input if isinstance(request.input, Mapping) else {}
        is_decision = bool(request.metadata.get("decision_context")) or role in (
            "code_review", "skill_review",
        )
        if role == "supervisor":
            if inp.get("desktop_chat"):
                parsed = _try_parse_json_object(raw_out)
                if parsed and "action" in parsed:
                    return Decision.coerce(parsed).to_dict()
                return {"action": "ok", "reason": str(raw_out or "").strip() or "ok"}
            is_decision = True

        if is_decision:
            if isinstance(raw_out, Decision):
                return raw_out.to_dict()
            parsed = _try_parse_json_object(raw_out)
            if parsed is not None and "action" in parsed:
                return Decision.coerce(parsed).to_dict()
            raise AdapterError(f"decision role {role!r} did not call decide", code="missing_decision")

        parsed = _try_parse_json_object(raw_out) or {}
        if role == "architect":
            from .development import _normalize_plan_tasks, workspace_changed_project_paths
            from .goal_planning import bound_path_list

            is_plan_phase = (
                "inventory" in inp
                or inp.get("phase") == "plan_author"
                or (ws / ".modport/in/migration-inventory.json").is_file()
                or (
                    (ws / ".modport/development-plan.json").is_file()
                    and not (ws / ".modport/in/build-preparation-result.json").is_file()
                )
            )
            if is_plan_phase:
                for rel in (".modport/dependency-plan.md", ".modport/migration-plan.md", ".modport/development-plan.json"):
                    if not (ws / rel).is_file():
                        raise AdapterError(f"architect[plan_author] missing required artifact {rel}", code="missing_plan_artifact")
                try:
                    plan_doc = json.loads((ws / ".modport/development-plan.json").read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    raise AdapterError(f"development-plan.json invalid JSON: {exc}", code="invalid_plan_tasks") from exc
                if not isinstance(plan_doc, Mapping):
                    raise AdapterError("development-plan.json must be a JSON object", code="invalid_plan_tasks")
                try:
                    norm_tasks = _normalize_plan_tasks(plan_doc, workspace=ws)
                except ValueError as exc:
                    raise AdapterError(str(exc), code="invalid_plan_tasks") from exc
                tids = [str(t["id"]) for t in norm_tasks]
                return {"task_count": len(tids), "task_ids": tids}

            if not (ws / ".modport/background.md").is_file():
                raise AdapterError("architect[env_adapt] missing .modport/background.md", code="missing_role_artifact")
            if not (ws / ".modport/env-prepare.md").is_file():
                raise AdapterError("architect[env_adapt] missing .modport/env-prepare.md", code="missing_role_artifact")
            res_path = ws / ".modport/out/build-preparation-result.json"
            existing_res = json.loads(res_path.read_text(encoding="utf-8")) if res_path.is_file() else {}
            if not isinstance(existing_res, Mapping):
                existing_res = {}
            disk_changed = workspace_changed_project_paths(ws, (request.metadata or {}).get("_sdk_internal_ephemeral"))
            bad_src = [p for p in disk_changed if p.endswith((".java", ".kt")) and not p.startswith("buildSrc/")]
            if bad_src:
                raise AdapterError(
                    f"architect[env_adapt] must not edit gameplay .java/.kt sources: {bad_src[:8]!r}",
                    code="env_prepare_edited_sources",
                )
            reported = _extract_path_list(ws, parsed.get("changed_paths"), existing_res.get("changed_paths"))
            changed = list(dict.fromkeys([*reported, *disk_changed]))
            preview_changed, _ = bound_path_list(changed)
            raw_state = str(parsed.get("product_state") or existing_res.get("product_state") or "").strip()
            if raw_state not in {"produced", "empty_valid", "unavailable"}:
                raw_state = "produced" if changed else "empty_valid"
            if changed and raw_state == "empty_valid":
                raw_state = "produced"
            prep_status = str(parsed.get("preparation_status") or existing_res.get("preparation_status") or ("agent_prepared" if changed else "verified_existing")).strip() or "agent_prepared"
            normalized_res = {
                "product_state": raw_state,
                "preparation_status": prep_status,
                "changed_paths": preview_changed,
                "acceptance_evidence": False,
            }
            res_path.parent.mkdir(parents=True, exist_ok=True)
            res_path.write_text(json.dumps(normalized_res, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
            return {
                "product_state": raw_state,
                "preparation_status": prep_status,
                "changed_paths": preview_changed,
            }
        if role == "coder":
            from .development import workspace_changed_project_paths
            from .goal_planning import bound_path_list

            rep_path = ws / ".modport/goal-reports/report.json"
            if not rep_path.is_file():
                raise AdapterError("coder missing .modport/goal-reports/report.json", code="missing_goal_report")
            try:
                rep_doc = json.loads(rep_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise AdapterError(f"coder report.json invalid JSON: {exc}", code="invalid_goal_report") from exc
            if not isinstance(rep_doc, Mapping):
                raise AdapterError("coder report.json must be a JSON object", code="invalid_goal_report")
            unit_id = str(inp.get("unit") or parsed.get("unit") or "unit_core")
            owned: list[str] = []
            if unit_id != "__integrate__":
                goal_file = ws / ".modport/in/coder-goal.json"
                goal_data: Any = None
                if goal_file.is_file():
                    goal_data = json.loads(goal_file.read_text(encoding="utf-8"))
                else:
                    goal_data = inp.get("coder_goal") or inp.get("goal")
                    if isinstance(goal_data, Mapping) and isinstance(goal_data.get("data"), Mapping):
                        goal_data = goal_data["data"]
                if not isinstance(goal_data, Mapping) and (ws / ".modport/in/development-plan.json").is_file():
                    plan_doc = json.loads((ws / ".modport/in/development-plan.json").read_text(encoding="utf-8"))
                    if isinstance(plan_doc, Mapping):
                        goal_data = (plan_doc.get("unit_goals") or {}).get(unit_id)
                        if not isinstance(goal_data, Mapping):
                            goal_data = next(
                                (t for t in (plan_doc.get("tasks") or ()) if isinstance(t, Mapping) and str(t.get("id")) == unit_id),
                                None,
                            )
                owned = _extract_string_list((goal_data or {}).get("owned_paths") if isinstance(goal_data, Mapping) else None)
            reported = _extract_path_list(ws, parsed.get("touched_files"), rep_doc.get("touched_files") if isinstance(rep_doc, Mapping) else None)
            disk_changed = workspace_changed_project_paths(ws, (request.metadata or {}).get("_sdk_internal_ephemeral"))
            touched = list(dict.fromkeys([*reported, *disk_changed]))
            if owned:
                bad = [p for p in touched if not _matches_owned_path(p, owned)]
                if bad:
                    raise AdapterError(f"coder[{unit_id}] touched paths outside owned_paths: {bad[:16]!r}", code="owned_paths_violation")
            preview_touched, touched_truncated = bound_path_list(touched)
            verif_ev = (
                rep_doc.get("verification_evidence")
                or rep_doc.get("verification")
                or rep_doc.get("validation")
                or rep_doc.get("checks")
                or rep_doc.get("summary")
                or "workspace_settled"
            )
            ext_blockers = rep_doc.get("external_blockers")
            if not isinstance(ext_blockers, list):
                ext_blockers = [ext_blockers] if ext_blockers else []
            norm_report = {
                **dict(rep_doc),
                "unit": str(rep_doc.get("unit") or unit_id),
                "status": str(rep_doc.get("status") or "completed"),
                "touched_files": preview_touched,
                "verification_evidence": verif_ev,
                "external_blockers": ext_blockers,
            }
            rep_path.write_text(json.dumps(norm_report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
            out_doc: dict[str, Any] = {"unit": unit_id, "status": "completed", "touched_files": preview_touched}
            if touched_truncated:
                out_doc["touched_file_count"] = len(touched)
                out_doc["touched_files_truncated"] = True
            return out_doc
        if role == "probe_adapter":
            from .platform_matrix import normalize_loader
            from .probe_contract import expected_probe_files

            contract_p = ws / ".modport/in/probe-contract.json"
            contract_doc = {}
            if contract_p.is_file():
                try:
                    loaded_c = json.loads(contract_p.read_text(encoding="utf-8"))
                    if isinstance(loaded_c, Mapping):
                        contract_doc = dict(loaded_c)
                except (OSError, json.JSONDecodeError):
                    contract_doc = {}
            target_loader = normalize_loader(
                str(
                    contract_doc.get("target_loader")
                    or (inp.get("prep") or {}).get("target_loader")
                    or (inp.get("env") or {}).get("target_loader")
                    or parsed.get("target_loader")
                    or "neoforge"
                )
            )
            target_mc = (
                str(
                    contract_doc.get("target_minecraft")
                    or (inp.get("prep") or {}).get("target_minecraft")
                    or (inp.get("env") or {}).get("minecraft_version")
                    or ""
                ).strip()
                or None
            )
            req_files = expected_probe_files(target_loader, target_mc)
            bundle_p = ws / ".modport/out/probe-candidate-bundle.json"
            files: dict[str, str] = {}
            if bundle_p.is_file():
                try:
                    existing_b = json.loads(bundle_p.read_text(encoding="utf-8"))
                    if isinstance(existing_b, Mapping) and isinstance(existing_b.get("files"), Mapping):
                        files.update(
                            {str(k): str(v) for k, v in existing_b["files"].items() if isinstance(k, str) and isinstance(v, str)}
                        )
                except (OSError, json.JSONDecodeError):
                    pass
            probe_root = ws / "probe"
            if probe_root.is_dir():
                for rel in req_files:
                    fp = probe_root / rel
                    if fp.is_file() and not fp.is_symlink():
                        files[rel] = fp.read_text(encoding="utf-8")
            missing = [rel for rel in req_files if rel not in files or not files[rel].strip()]
            if missing:
                agent_reason = str(parsed.get("reason") or "").strip()[:240]
                suffix = f" (reason: {agent_reason})" if agent_reason else ""
                raise AdapterError(
                    f"probe_adapter missing required probe files: {missing!r}{suffix}",
                    code="missing_probe_artifact",
                )
            bundle_doc = {
                "target_loader": target_loader,
                "files": {rel: files[rel] for rel in req_files},
                "summary": str(parsed.get("summary") or "probe_adapter candidate"),
            }
            bundle_p.parent.mkdir(parents=True, exist_ok=True)
            bundle_p.write_text(json.dumps(bundle_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
            return {
                "status": "submitted",
                "target_loader": target_loader,
                "files_written": list(req_files),
            }
        if role == "skill_diff":
            kind = str(inp.get("kind") or parsed.get("kind") or "platform").strip()
            if kind not in {"platform", "java"}:
                kind = "platform"
            man_p = ws / ".modport/out/skill-manifest.json"
            zip_p = ws / ".modport/out/skill.zip"
            legacy_man = ws / f".modport/out/{kind}-manifest.json"
            legacy_zip = ws / f".modport/out/{kind}-skill.zip"
            if not man_p.is_file() and legacy_man.is_file():
                man_p.parent.mkdir(parents=True, exist_ok=True)
                man_p.write_bytes(legacy_man.read_bytes())
            src_dir = ws / ".modport/out/skill"
            if not src_dir.is_dir():
                src_dir = ws / f".modport/out/{kind}-skill"
            if not zip_p.is_file():
                if legacy_zip.is_file():
                    zip_p.parent.mkdir(parents=True, exist_ok=True)
                    zip_p.write_bytes(legacy_zip.read_bytes())
                elif src_dir.is_dir():
                    zip_p.parent.mkdir(parents=True, exist_ok=True)
                    with zipfile.ZipFile(zip_p, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                        for fp in sorted(p for p in src_dir.rglob("*") if p.is_file()):
                            zf.write(fp, fp.relative_to(src_dir).as_posix())
            if not man_p.is_file() or not zip_p.is_file():
                raise AdapterError("skill_diff missing skill-manifest.json or skill.zip", code="missing_skill_artifact")
            try:
                man_doc = json.loads(man_p.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise AdapterError(f"skill-manifest.json invalid JSON: {exc}", code="missing_skill_artifact") from exc
            skill_id = str(parsed.get("skill_id") or (man_doc.get("skill_id") if isinstance(man_doc, Mapping) else "") or f"{kind}-skill")
            if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,95}", skill_id) or ".." in skill_id:
                raise AdapterError(f"invalid skill_id {skill_id!r}", code="invalid_skill_id")
            rules = man_doc.get("rules") if isinstance(man_doc, Mapping) else ()
            rcount = int(parsed.get("rule_count", len(rules) if isinstance(rules, list) else 0))
            return {"kind": kind, "skill_id": skill_id, "rule_count": max(0, rcount)}
        return parsed


def build_custom_tools(rt_ctx: AgentRuntimeContext) -> dict[str, dict[str, Any]]:
    """Create stateless closure-bound custom tools reading workspace solely from gateway context_payload."""

    def _ws_from(ctx: Mapping[str, Any]) -> Path:
        raw = ctx.get("workspace")
        if not raw:
            raise PermissionError("tool invocation lacks bound ephemeral workspace")
        ws = Path(str(raw)).resolve()
        if not ws.is_dir():
            raise PermissionError("bound ephemeral workspace does not exist")
        return ws

    def _goal_handler(arguments: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        from .working_goal import update_working_goal_workspace

        with bind_agent_runtime_context(rt_ctx):
            return update_working_goal_workspace(_ws_from(ctx), arguments)

    def _make_sandbox_handler(tool_name: str):
        def _handler(arguments: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
            from .opencode_shell_mcp import execute_workspace_tool

            with bind_agent_runtime_context(rt_ctx):
                return execute_workspace_tool(rt_ctx, _ws_from(ctx), tool_name, arguments, agent=str(ctx.get("agent") or ""))

        return _handler

    from .opencode_shell_mcp import MAX_COMMAND_SECONDS
    from .working_goal import working_goal_schema

    tools: dict[str, dict[str, Any]] = {
        "goal": {
            "description": (
                "Save working-goal progress to .modport/working-goal.json "
                "(requires objective and reason; optional completed_steps and next_steps)."
            ),
            "parameters": working_goal_schema(),
            "handler": _goal_handler,
        },
        "build": {
            "description": "Run a project Gradle build/compile check inside the credential-free workspace sandbox.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": MAX_COMMAND_SECONDS},
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            "handler": _make_sandbox_handler("run_project_command"),
        },
        "graph": {
            "description": "Search the Run/Wiki GraphRAG symbol & reference index (BM25 + 0-2 hop expansion).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "seed_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 32},
                    "domain": {"type": "string", "enum": ["all", "run", "wiki"], "default": "all"},
                    "kinds": {"type": "array", "items": {"type": "string"}, "maxItems": 16},
                    "hops": {"type": "integer", "minimum": 0, "maximum": 2, "default": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 64, "default": 20},
                },
                "additionalProperties": False,
            },
            "handler": _make_sandbox_handler("query_context_graph"),
        },
        "archive": {
            "description": (
                "Inspect locked platform/loader source JARs or the locked upstream mod commit under "
                "path='/modport-minecraft-artifacts' (never host paths). Pass context='original', source_kind='mod' "
                "with query or member='<repo-path>' for original mod files; for platform/loader JARs pass archive "
                "virtual path with optional query, member, context ('target'|'original'), source_kind ('platform'|'loader'), "
                "offset, and limit (<=200 entries or <=131072 bytes)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "member": {"type": "string"},
                    "query": {"type": "string"},
                    "context": {"type": "string", "enum": ["original", "target"], "default": "target"},
                    "source_kind": {"type": "string", "enum": ["platform", "loader", "mod"], "default": "platform"},
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 131072},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            "handler": _make_sandbox_handler("read_source_archive"),
        },
        "proof": {
            "description": (
                "Inspect settled upstream producer evidence (supervisor only). "
                "Pass producer_id alone to list artifacts, or producer_id + path (optional output 0..3) to read slices."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "producer_id": {"type": "string"},
                    "output": {"type": "integer", "minimum": 0, "maximum": 3},
                    "path": {"type": "string"},
                },
                "additionalProperties": False,
            },
            "handler": _make_sandbox_handler("retrieve_producer_evidence"),
        },
    }
    return tools


def _build_controlled_shell_env(rt_ctx: AgentRuntimeContext) -> dict[str, str]:
    """Probe locked or discovered JDK and current Python for controlled shell JAVA_HOME/PATH injection."""
    overrides: dict[str, str] = {}
    prepend_dirs: list[str] = []

    java_home: Path | None = None
    with storage_root_context(rt_ctx.storage_root):
        manifest_path = rt_ctx.run_dir / "artifacts" / "locked-manifest.json"
        if manifest_path.is_file() and not manifest_path.is_symlink():
            try:
                from .build_environment import _locked_java_home

                cand = Path(_locked_java_home(rt_ctx.run_dir))
                if cand.is_dir() and not cand.is_symlink():
                    java_home = cand
            except (OSError, ValueError, KeyError, RuntimeError):
                java_home = None
        if java_home is None:
            try:
                from .java_installer import discover_java_runtime

                discovered = discover_java_runtime(rt_ctx.storage_root or rt_ctx.run_dir, which_fn=shutil.which)
                if discovered is not None and discovered.java_home.is_dir() and not discovered.java_home.is_symlink():
                    java_home = discovered.java_home
            except (OSError, ValueError, RuntimeError):
                java_home = None

    if java_home is not None:
        java_bin = java_home / "bin"
        if java_bin.is_dir() and not java_bin.is_symlink():
            overrides["JAVA_HOME"] = str(java_home)
            prepend_dirs.append(str(java_bin))

    if sys.executable:
        py_dir = Path(sys.executable).absolute().parent
        if py_dir.is_dir() and "windowsapps" not in str(py_dir).lower():
            prepend_dirs.append(str(py_dir))

    if prepend_dirs:
        raw_path = os.environ.get("PATH") or os.environ.get("Path") or ""
        existing_parts = [p for p in raw_path.split(os.pathsep) if p]
        merged: list[str] = []
        seen: set[str] = set()
        for part in (*prepend_dirs, *existing_parts):
            norm = os.path.normcase(os.path.normpath(part))
            if norm not in seen:
                seen.add(norm)
                merged.append(part)
        overrides["PATH"] = os.pathsep.join(merged)

    return overrides


def build_agent_app(
    run_dir: str | Path,
    *,
    model_client: ModelClient | None = None,
    model_policy: Mapping[str, Any] | None = None,
    storage_root: str | Path | None = None,
    deadline_epoch: float | None = None,
    runtime_selection: Mapping[str, Any] | None = None,
    adapter: Any = None,
    unlimited_budget: bool | None = None,
    shell_env: Mapping[str, str] | Callable[[], Mapping[str, str]] | None = None,
    provider_env: Mapping[str, str] | None = None,
    start_triggers: bool = False,
) -> AgentApp:
    """Mount ModPortModelClient, StructuredRoleAdapter, and stateless tools onto SDK AgentApp."""
    root = Path(run_dir).resolve()
    if unlimited_budget is not None:
        eff_unlimited = bool(unlimited_budget)
    elif (root / "run.json").is_file():
        header = read_json(root / "run.json")
        eff_unlimited = is_unlimited_budget(((header if isinstance(header, Mapping) else {}).get("request") or {}).get("budget"))
    else:
        eff_unlimited = unlimited_budget_from_env()
    rt_ctx = AgentRuntimeContext(
        run_dir=root,
        storage_root=Path(storage_root).resolve() if storage_root is not None else None,
        deadline_epoch=deadline_epoch,
        runtime_selection=dict(runtime_selection) if runtime_selection is not None else None,
        model_policy=dict(model_policy) if model_policy is not None else None,
    )
    spec = build_spec_with_model_policy(model_policy, unlimited_budget=eff_unlimited)
    eff_client = (
        model_client
        if model_client is not None
        else ModPortModelClient(
            model_policy=model_policy,
            default_timeout=UNLIMITED_MODEL_HTTP_TIMEOUT if eff_unlimited else 120.0,
            env=provider_env,
        )
    )
    eff_adapter = (
        adapter
        if adapter is not None
        else StructuredRoleAdapter(
            model_client=eff_client,
            run_dir=root,
            max_turns_per_invocation=UNLIMITED_ADAPTER_MAX_TURNS if eff_unlimited else 256,
        )
    )
    st_dir, ws_root = sdk_state_dir(root), root / "workspaces"
    st_dir.mkdir(parents=True, exist_ok=True)
    ws_root.mkdir(parents=True, exist_ok=True)
    st_dir.chmod(0o700)
    eff_shell_env = shell_env if shell_env is not None else (lambda: _build_controlled_shell_env(rt_ctx))
    return AgentApp(
        spec,
        state_dir=st_dir,
        base_dir=root,
        workspace_roots=[ws_root],
        adapters={"durable": eff_adapter},
        model_client=eff_client,
        custom_tools=build_custom_tools(rt_ctx),
        shell_env=eff_shell_env,
        start_triggers=start_triggers,
    )
