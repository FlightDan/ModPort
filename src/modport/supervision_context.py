"""Bounded causal references and SDK fault summary formatting for supervision."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
from typing import Any

from .contracts import json_copy
from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path

SUPERVISION_DIAGNOSTIC_GUIDANCE = """Check for circular work before choosing another retry or rework:
* Compare failed attempts and returned rework results. Repeating the same error
  after writing the declared files indicates a consumer or prerequisite fault.
* Trace input_schema -> declared_artifacts -> consumed_artifacts -> GitCommitRef
  lineage under the active SDK budget. Keep concrete budget and authentication
  failures in their own terms without blind retries.
* Supervision remains read-only: do not edit workspaces or run project code directly;
  use native SDK Decision (retry / rework / wait / escalate / abort).
"""


def artifact_navigation(artifacts: Any, execution_id: str | None = None, *, limit: int = 8) -> dict[str, Any]:
    """Select bounded causal artifact references relevant to ``execution_id``."""
    if not isinstance(artifacts, Mapping):
        return {}
    direct = {
        "independent_test_diagnostics", "fixture_smoke", "fixture_smoke_log",
        "agent_final_report", "agent_last_message", "agent_execution_log",
        "agent_plan", "agent_session_context_preflight",
    }
    shared = {
        "behavior_requirements", "target_contract", "functional_contract",
        "migration_plan", "acceptance_rubric",
    }
    selected: list[tuple[tuple[bool, bool, bool, str], str, Mapping[str, Any]]] = []
    for role, ref in artifacts.items():
        if not isinstance(ref, Mapping) or not isinstance(ref.get("path"), str):
            continue
        metadata = ref.get("metadata") or {}
        bound = (
            isinstance(execution_id, str)
            and bool(execution_id)
            and isinstance(metadata, Mapping)
            and metadata.get("execution_id") == execution_id
        )
        if role == "independent_test_diagnostics" or role in shared or bound:
            priority = (role != "independent_test_diagnostics", not bound, role not in direct, str(role))
            selected.append((priority, str(role), ref))
    return {role: json_copy(ref) for _, role, ref in sorted(selected)[:limit]}


def _compact_artifacts(value: dict[str, Any], execution_id: str | None) -> None:
    artifacts = value.get("artifact_refs")
    if not isinstance(artifacts, Mapping):
        return
    retained = artifact_navigation(artifacts, execution_id)
    value["artifact_refs"] = retained
    omitted = len(artifacts) - len(retained)
    if omitted:
        value["omitted_artifact_ref_count"] = value.get("omitted_artifact_ref_count", 0) + omitted


def result_navigation(result: Any) -> Any:
    """Keep exact result identity/errors and references without unbounded output trees."""
    projected = json_copy(result)
    if not isinstance(projected, dict):
        return projected
    outputs = projected.get("outputs")
    if not isinstance(outputs, Mapping):
        return projected
    summary = {
        "workspace", "execution_workspace", "acceptance_status", "external_outcome",
        "artifacts_complete", "agent_cancelled", "watchdog_cancelled",
        "watchdog_diagnosis_interrupted", "partial_outputs_unaccepted",
        "artifact_refs", "omitted_artifact_ref_count", "omitted_output_count",
        "native_goal", "sdk_error", "sdk_state", "watchdog_recovery",
    }
    retained = {key: value for key, value in outputs.items() if key in summary}
    omitted = len(outputs) - len(retained)
    if omitted:
        retained["omitted_output_count"] = retained.get("omitted_output_count", 0) + omitted
    native_goal = retained.get("native_goal")
    if isinstance(native_goal, Mapping):
        retained["native_goal"] = {
            key: json_copy(native_goal[key])
            for key in ("status", "error_code", "detail")
            if key in native_goal
        }
    _compact_artifacts(retained, projected.get("command_id"))
    projected["outputs"] = retained
    return projected


def incident_navigation(request: Any) -> Any:
    """Project bounded incident context without changing authority or mutating input."""
    projected = json_copy(request)
    if not isinstance(projected, dict):
        return projected
    target_input = projected.get("target_input")
    if isinstance(target_input, dict):
        _compact_artifacts(target_input, projected.get("target_execution_id"))
    target_result = projected.get("target_result")
    if isinstance(target_result, Mapping):
        projected["target_result"] = result_navigation(target_result)
    context = projected.get("causal_context")
    if isinstance(context, dict) and isinstance(context.get("upstream_results"), list):
        rows = context["upstream_results"]
        context["upstream_results"] = rows[:8]
        if len(rows) > 8:
            context["omitted_upstream_count"] = context.get("omitted_upstream_count", 0) + len(rows) - 8
        for row in context["upstream_results"]:
            if isinstance(row, dict):
                _compact_artifacts(row, row.get("command_id"))
    return projected


def causal_context(command: Any, outcome: Any = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Supply actual upstream rows plus a bounded evidence navigation packet."""
    upstream = dict(getattr(command, "upstream_results", {}) or {})
    if outcome is not None:
        doc = outcome.to_dict() if hasattr(outcome, "to_dict") else dict(outcome)
        upstream[command.task_id] = doc
        upstream[command.stage_id] = doc
    rows: list[dict[str, Any]] = []
    refs: list[Any] = []
    seen: set[str] = set()
    omitted = 0
    payload = getattr(command, "payload", {}) or {}
    related: set[str] = set()
    for subject in (
        payload,
        payload.get("rework_plan_request", {}) if isinstance(payload, Mapping) else {},
        payload.get("reviewer_rework", {}) if isinstance(payload, Mapping) else {},
    ):
        if not isinstance(subject, Mapping):
            continue
        for key in ("reviewer_execution_id", "source_execution_id", "target_execution_id", "target_agent"):
            val = subject.get(key)
            if isinstance(val, str):
                related.add(val)
        failure = subject.get("author_failure")
        if isinstance(failure, Mapping) and isinstance(failure.get("command_id"), str):
            related.add(failure["command_id"])

    def priority(result: Any) -> tuple[bool, bool, bool, bool]:
        if not isinstance(result, Mapping):
            return (True, True, True, True)
        outputs = result.get("outputs", {})
        artifacts = outputs.get("artifact_refs", {}) if isinstance(outputs, Mapping) else {}
        return (
            result.get("command_id") != getattr(command, "command_id", None),
            result.get("command_id") not in related and result.get("task_id") not in related,
            not isinstance(artifacts, Mapping) or "independent_test_diagnostics" not in artifacts,
            result.get("status") == "completed",
        )

    for result in sorted(upstream.values(), key=priority):
        if not isinstance(result, Mapping):
            continue
        identity = result.get("command_id")
        if not isinstance(identity, str) or identity in seen:
            continue
        seen.add(identity)
        if len(rows) >= 8:
            omitted += 1
            continue
        outputs = result.get("outputs", {})
        outputs = outputs if isinstance(outputs, Mapping) else {}
        artifacts = outputs.get("artifact_refs", {})
        artifacts = artifacts if isinstance(artifacts, Mapping) else {}
        retained = artifact_navigation(artifacts, identity)
        if "independent_test_diagnostics" in retained:
            refs.append(json_copy(retained["independent_test_diagnostics"]))
        detail = str(result.get("detail", ""))
        rows.append({
            **{key: result.get(key) for key in ("run_id", "task_id", "stage_id", "command_id", "status", "error_code")},
            "detail": detail[:4000],
            "workspace": outputs.get("workspace"),
            "execution_workspace": outputs.get("execution_workspace"),
            "artifact_refs": retained,
            "omitted_artifact_ref_count": max(0, len(artifacts) - len(retained)),
            "omitted_detail_character_count": max(0, len(detail) - 4000),
        })
    options = getattr(command, "options", {}) or {}
    context = {
        "target": {key: getattr(command, key, None) for key in ("run_id", "task_id", "stage_id", "command_id")},
        "target_workspace": options.get("workspace") if isinstance(options, Mapping) else None,
        "upstream_results": rows,
        "evidence_refs": refs,
        "omitted_upstream_count": omitted,
    }
    return context, upstream


def format_sdk_incident_summary(run_dir: str | Path, run_id: str, *, trace_limit: int = 20) -> dict[str, Any]:
    """Read bounded wf_tickets and wf_trace fault summaries strictly read-only from state.sqlite3."""
    db_path = sdk_state_db_path(run_dir)
    if not db_path.is_file() or db_path.is_symlink():
        return {"run_id": run_id, "faulted_tickets": [], "recent_trace": []}
    conn = open_sdk_state_readonly(db_path)
    try:
        ticket_rows = conn.execute(
            "SELECT ticket_id, role, instance_key, state, current_rev, settled_rev, error_json "
            "FROM wf_tickets WHERE run_id = ? AND state IN ('failed', 'supervising', 'parked', 'waiting') "
            "ORDER BY updated_at DESC LIMIT 16",
            (run_id,),
        ).fetchall()
        trace_rows = conn.execute(
            "SELECT seq, event_type, ticket_id, payload_json, created_at "
            "FROM wf_trace WHERE run_id = ? ORDER BY seq DESC LIMIT ?",
            (run_id, max(1, min(100, int(trace_limit)))),
        ).fetchall()
    finally:
        conn.close()
    return {
        "run_id": run_id,
        "faulted_tickets": [
            {
                "ticket_id": str(r["ticket_id"]),
                "role": str(r["role"]),
                "instance_key": r["instance_key"],
                "state": str(r["state"]),
                "current_rev": int(r["current_rev"] or 0),
                "settled_rev": int(r["settled_rev"] or 0),
                "error": json.loads(r["error_json"]) if r["error_json"] else None,
            }
            for r in ticket_rows
        ],
        "recent_trace": [
            {
                "seq": int(r["seq"]),
                "event_type": str(r["event_type"]),
                "ticket_id": r["ticket_id"],
                "payload": json.loads(r["payload_json"]) if r["payload_json"] else {},
                "created_at": float(r["created_at"]),
            }
            for r in reversed(trace_rows)
        ],
    }
