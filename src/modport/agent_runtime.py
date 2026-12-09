"""Thin stateless host runtime mounting ModPortModelClient and context-bound tools onto SDK AgentApp."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from copy import deepcopy
import fnmatch
import json
from pathlib import Path
import zipfile
from typing import Any, Iterator

from dispatcher_sdk import AgentApp, BashHarnessAdapter
from dispatcher_sdk.agents.model_client import ModelClient
from dispatcher_sdk.agents.ports import HostExecutionPort, RuntimeRequest, RuntimeResult
from dispatcher_sdk.core.errors import AdapterError
from dispatcher_sdk.workflows import Decision

from .model_policy import fallback_models_for_role, load_model_config, resolve_model, validate_model_config
from .opencode_provider import ModPortModelClient, is_quota_exhausted_error, resolve_model_id
from .sdk_compat import sdk_state_dir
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


def build_spec_with_model_policy(model_policy: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return a validated copy of MODPORT_AGENT_SPEC with per-role model and fallback selections applied."""
    spec = deepcopy(MODPORT_AGENT_SPEC)
    policy = validate_model_config(model_policy) if model_policy is not None else load_model_config()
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
        role_cfg["runtime"] = rt
    return spec


def _matches_owned_path(rel_path: str, patterns: list[str]) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("/")
    if norm.startswith(".modport/"):
        return True
    for raw_pat in patterns:
        pat = str(raw_pat).replace("\\", "/").strip("/")
        if not pat:
            continue
        if pat.endswith("/**"):
            prefix = pat[:-3]
            if norm == prefix or norm.startswith(f"{prefix}/"):
                return True
        if fnmatch.fnmatchcase(norm, pat):
            return True
        if "/" not in pat and fnmatch.fnmatchcase(Path(norm).name, pat):
            return True
    return False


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


class StructuredRoleAdapter(BashHarnessAdapter):
    """Thin adapter validating workspace role outputs and extracting <4 KiB Triad schemas before wipe."""

    def execute(self, request: RuntimeRequest, host_port: HostExecutionPort) -> RuntimeResult:
        rt_cfg = dict((request.config or {}).get("runtime") or {})
        fallbacks = [str(m) for m in (rt_cfg.get("fallbacks") or ()) if str(m).strip()]
        try:
            res = super().execute(request, host_port)
        except AdapterError as exc:
            if not fallbacks or host_port.cancelled() or is_quota_exhausted_error(exc):
                raise
            fb_cfg = deepcopy(dict(request.config))
            fb_cfg.setdefault("runtime", {})["model"] = fallbacks[0]
            fb_req = RuntimeRequest(
                invocation_id=request.invocation_id, agent=request.agent, config=fb_cfg,
                prompt=request.prompt, input=request.input, workspace=request.workspace,
                state_dir=request.state_dir, session_id=request.session_id,
                deadline=request.deadline, metadata=request.metadata,
            )
            res = super().execute(fb_req, host_port)
        return RuntimeResult(output=self._finalize_output(request, res.output), session_id=res.session_id, metadata=res.metadata)

    def _finalize_output(self, request: RuntimeRequest, raw_out: Any) -> Any:
        role = request.agent
        ws = Path(request.workspace)
        inp = request.input if isinstance(request.input, Mapping) else {}
        is_decision = bool(request.metadata.get("decision_context")) or role in (
            "code_review", "platform_skill_review", "java_skill_review",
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
            raise AdapterError(f"decision role {role!r} did not call submit_decision", code="missing_decision")

        parsed = _try_parse_json_object(raw_out) or {}
        if role == "research_cleanup":
            summary = str(parsed.get("summary") or _extract_summary_line(ws / ".modport/research-index.md", "research index ready"))
            keys = [str(x) for x in (parsed.get("key_files") or ())]
            return {"summary": summary, "key_files": keys}
        if role == "background":
            summary = str(parsed.get("summary") or _extract_summary_line(ws / ".modport/background.md", "background ready"))
            unc = [str(x) for x in (parsed.get("uncertainties") or ())]
            return {"summary": summary, "uncertainties": unc}
        if role == "migration_plan":
            for rel in (".modport/dependency-plan.md", ".modport/migration-plan.md", ".modport/development-plan.json"):
                if not (ws / rel).is_file():
                    raise AdapterError(f"migration_plan missing required artifact {rel}", code="missing_plan_artifact")
            plan_doc = json.loads((ws / ".modport/development-plan.json").read_text(encoding="utf-8"))
            raw_tasks = plan_doc.get("tasks") if isinstance(plan_doc, Mapping) else None
            if not isinstance(raw_tasks, list) or not raw_tasks:
                raise AdapterError("development-plan.json must contain a non-empty tasks list", code="invalid_plan_tasks")
            tids = [str(t.get("id") or t.get("task_id") or f"unit_{i}") for i, t in enumerate(raw_tasks, 1) if isinstance(t, Mapping)]
            if not tids:
                raise AdapterError("development-plan.json tasks must be objects", code="invalid_plan_tasks")
            return {"task_count": len(tids), "task_ids": tids}
        if role == "coder":
            from .development import workspace_changed_project_paths

            rep_path = ws / ".modport/goal-reports/report.json"
            if not rep_path.is_file():
                raise AdapterError("coder missing .modport/goal-reports/report.json", code="missing_goal_report")
            rep_doc = json.loads(rep_path.read_text(encoding="utf-8"))
            unit_id = str(inp.get("unit") or parsed.get("unit") or "unit_core")
            goal_data = inp.get("goal")
            if isinstance(goal_data, Mapping) and isinstance(goal_data.get("data"), Mapping):
                goal_data = goal_data["data"]
            owned = [str(p) for p in ((goal_data or {}).get("owned_paths") if isinstance(goal_data, Mapping) else ()) or ()]
            reported = [str(p) for p in (parsed.get("touched_files") or (rep_doc.get("touched_files") if isinstance(rep_doc, Mapping) else ()) or ())]
            disk_changed = workspace_changed_project_paths(ws, (request.metadata or {}).get("_sdk_internal_ephemeral"))
            touched = list(dict.fromkeys([*reported, *disk_changed]))
            if owned:
                bad = [p for p in touched if not _matches_owned_path(p, owned)]
                if bad:
                    raise AdapterError(f"coder[{unit_id}] touched paths outside owned_paths: {bad!r}", code="owned_paths_violation")
            return {"unit": unit_id, "status": "completed", "touched_files": touched}
        if role == "code_cleanup":
            summary = str(parsed.get("summary") or _extract_summary_line(ws / ".modport/code-cleanup.md", "cleanup complete"))
            return {"modified": bool(parsed.get("modified", False)), "summary": summary}
        if role == "final_cleanup":
            summary = str(parsed.get("summary") or _extract_summary_line(ws / ".modport/final-cleanup.md", "final cleanup complete"))
            return {"worktree_modified": bool(parsed.get("worktree_modified", False)), "summary": summary}
        if role in ("platform_diff", "java_diff"):
            kind = "platform" if role == "platform_diff" else "java"
            man_p = ws / f".modport/out/{kind}-manifest.json"
            zip_p = ws / f".modport/out/{kind}-skill.zip"
            src_dir = ws / f".modport/out/{kind}-skill"
            if not zip_p.is_file() and src_dir.is_dir():
                zip_p.parent.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(zip_p, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for fp in sorted(p for p in src_dir.rglob("*") if p.is_file()):
                        zf.write(fp, fp.relative_to(src_dir).as_posix())
            if not man_p.is_file() or not zip_p.is_file():
                raise AdapterError(f"{role} missing {man_p.name} or {zip_p.name}", code="missing_skill_artifact")
            man_doc = json.loads(man_p.read_text(encoding="utf-8"))
            skill_id = str(parsed.get("skill_id") or (man_doc.get("skill_id") if isinstance(man_doc, Mapping) else "") or f"{kind}-skill")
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

    tools: dict[str, dict[str, Any]] = {}
    goal_spec = {
        "description": "Persist bounded structured working-goal progress inside .modport/working-goal.json.",
        "parameters": {
            "type": "object",
            "properties": {
                "goal": {"type": "string"},
                "completed_steps": {"type": "array", "items": {"type": "string"}},
                "remaining_steps": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string"},
            },
        },
        "handler": _goal_handler,
    }
    for gname in ("update_working_goal", "modport_goal_update_working_goal", "modport_author_update_working_goal", "working_goal_update"):
        tools[gname] = dict(goal_spec)

    sandbox_defs: dict[str, tuple[str, dict[str, Any]]] = {
        "run_project_command": (
            "Execute a project build or check command inside the credential-free ephemeral workspace sandbox.",
            {"type": "object", "properties": {"command": {"type": "string"}, "timeout_seconds": {"type": "integer"}}, "required": ["command"]},
        ),
        "query_context_graph": (
            "Query the codebase GraphRAG symbol and reference index for the active ephemeral workspace.",
            {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        ),
        "read_source_archive": (
            "Read bounded slices from locked platform or loader source archives.",
            {"type": "object", "properties": {"path": {"type": "string"}, "member": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, "required": ["path"]},
        ),
        "prepare_source_archive": (
            "Prepare locked platform source archives in the shared host cache.",
            {"type": "object", "properties": {}},
        ),
        "read_run_artifact": (
            "Read a bounded UTF-8 slice of a materialized input artifact under .modport/in/.",
            {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, "required": ["path"]},
        ),
        "retrieve_producer_evidence": (
            "Retrieve upstream settled stage metadata and materialized evidence.",
            {"type": "object", "properties": {"producer_id": {"type": "string"}, "path": {"type": "string"}}},
        ),
    }
    for tname, (desc, params) in sandbox_defs.items():
        entry = {"description": desc, "parameters": params, "handler": _make_sandbox_handler(tname)}
        tools[tname] = entry
        tools[f"modport_sandbox_{tname}"] = dict(entry)
    return tools


def build_agent_app(
    run_dir: str | Path,
    *,
    model_client: ModelClient | None = None,
    model_policy: Mapping[str, Any] | None = None,
    storage_root: str | Path | None = None,
    deadline_epoch: float | None = None,
    runtime_selection: Mapping[str, Any] | None = None,
    adapter: Any = None,
    start_triggers: bool = False,
) -> AgentApp:
    """Mount ModPortModelClient, StructuredRoleAdapter, and stateless tools onto SDK AgentApp."""
    root = Path(run_dir).resolve()
    rt_ctx = AgentRuntimeContext(
        run_dir=root,
        storage_root=Path(storage_root).resolve() if storage_root is not None else None,
        deadline_epoch=deadline_epoch,
        runtime_selection=dict(runtime_selection) if runtime_selection is not None else None,
        model_policy=dict(model_policy) if model_policy is not None else None,
    )
    spec = build_spec_with_model_policy(model_policy)
    eff_client = model_client if model_client is not None else ModPortModelClient(model_policy=model_policy)
    eff_adapter = adapter if adapter is not None else StructuredRoleAdapter(model_client=eff_client)
    st_dir, ws_root = sdk_state_dir(root), root / "workspaces"
    st_dir.mkdir(parents=True, exist_ok=True)
    ws_root.mkdir(parents=True, exist_ok=True)
    st_dir.chmod(0o700)
    return AgentApp(
        spec,
        state_dir=st_dir,
        base_dir=root,
        workspace_roots=[ws_root],
        adapters={"bash": eff_adapter},
        model_client=eff_client,
        custom_tools=build_custom_tools(rt_ctx),
        start_triggers=start_triggers,
    )
