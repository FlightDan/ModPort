"""Run-scoped, read-only SDK invocation projections shared by desktop and web."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from .native_projection import canonical_task_id
from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path
from .telemetry import redact


def _decode(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return raw


def _output(state_dir: Path, invocation_id: str, raw: str | None) -> Any:
    """Only read SDK offloads at the current invocation's own bounded output path."""
    result = _decode(raw)
    if not isinstance(result, dict):
        return result
    if set(result) == {"_sdk_literal_output"}:
        return result["_sdk_literal_output"]
    if result.get("_sdk_offloaded") is not True:
        return result
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", invocation_id)
    path = state_dir / "outputs" / f"{safe_id}.output.json"
    if result.get("_sdk_output_file") != str(path):
        return None
    try:
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file() or path.resolve() != path:
            return None
        with path.open("rb") as stream:
            data = stream.read(1_048_577)
        return _decode(data.decode("utf-8")) if len(data) <= 1_048_576 else "…"
    except (OSError, UnicodeError):
        return None


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _clean(value: Any, web: bool, limit: int = 4096) -> str:
    from .web_data import _safe

    if isinstance(value, str):
        value = re.sub(r'(?i)\b(?:bearer|basic)\s+[\w.+/=-]+', '[REDACTED]', value)
    if web:
        from .ui_server.projection import redact_error_paths
        return redact_error_paths(redact(value), limit=limit)
    return _safe(redact(value), limit)


def _preview(value: Any, web: bool, limit: int = 12000) -> str:
    def scrub(item: Any) -> Any:
        if isinstance(item, dict):
            return {
                _clean(k, web): "[REDACTED]" if k.lower() in {"passwd", "passphrase", "auth", "apikey"} else scrub(v)
                for k, v in item.items()
            }
        if isinstance(item, list):
            return [scrub(v) for v in item]
        return _clean(item, web, limit) if isinstance(item, str) else item

    if value is None:
        return ""
    if isinstance(value, str):
        return _clean(value, web, limit)
    try:
        text = json.dumps(scrub(redact(value)), ensure_ascii=False, indent=2)
    except RecursionError:
        return "…"
    return text[:limit] + ("…" if len(text) > limit else "")


def _decision(
    conn: sqlite3.Connection, row: sqlite3.Row, incident: dict, context: dict, ticket: str | None, output: dict,
) -> dict:
    # A rework destination may differ from the ticket which triggered supervision.
    # Never associate decisions by proximity, stage or target alone.
    key = incident.get("decision_key") or context.get("decision_key") or output.get("decision_key")
    rev, attempt = incident.get("rev"), incident.get("attempt")
    if not key and ticket and incident.get("kind") == "branch_fault" and isinstance(rev, int) and isinstance(attempt, int):
        epoch = incident.get("reopen_epoch", 0)
        suffix = f":e{epoch}" if epoch else ""
        key = f"sup:{ticket}{suffix}:v{rev}:a{attempt}"
    stored = {}
    if isinstance(key, str):
        found = conn.execute(
            "SELECT action,target_ticket_id,reason,data_json FROM wf_decisions "
            "WHERE run_id=? AND decision_key=? AND created_at>=?",
            (row["run_id"], key, row["created_at"]),
        ).fetchone()
        if found:
            stored = dict(found)
            data = _obj(_decode(stored.pop("data_json")))
            stored["target_ticket_ids"] = data.get("target_ticket_ids")
    return {**stored, **{k: v for k, v in output.items() if v is not None}}


def _resolve_target(value: Any, tickets: dict, allowed: Any) -> str | None:
    """A role selector is safe to resolve only when the allowed set is unambiguous."""
    if isinstance(value, dict):
        value = value.get("ticket_id")
    if not isinstance(value, str) or not value:
        return None
    if value in tickets:
        return value
    if not isinstance(allowed, list):
        return None
    matches = set()
    for candidate in allowed:
        entry = _obj(candidate)
        role = entry.get("role")
        key = entry.get("instance_key")
        selector = f"{role}[{key}]" if key is not None else role
        tid = entry.get("ticket_id")
        if isinstance(tid, str) and tid in tickets and value in (selector, role, entry.get("selector")):
            matches.add(tid)
    return next(iter(matches)) if len(matches) == 1 else None


def _project(
    conn: sqlite3.Connection, row: sqlite3.Row, tickets: dict, current: dict, *,
    state_dir: Path, web: bool, detail: bool,
) -> dict[str, Any]:
    raw = _decode(row["input_json"])
    result = _output(state_dir, row["invocation_id"], row["output_json"])
    payload = _obj(raw)
    incident = _obj(payload.get("incident")) or _obj(payload.get("fault")) or payload
    meta = _obj(_decode(row["metadata_json"]))
    ctx = _obj(meta.get("decision_context")) or _obj(payload.get("_sdk_decision_context"))
    output = _obj(_obj(result).get("decision")) or _obj(result)
    request = row["request_id"] or ""
    match = re.fullmatch(r"wf:" + re.escape(row["run_id"]) + r":(.+):e\d+:v\d+:a\d+", request)
    ticket = (
        (match[1] if match else None) or current.get(row["invocation_id"])
        or ctx.get("ticket_id") or incident.get("ticket_id") or meta.get("ticket_id")
        or incident.get("target_ticket_id") or (request if request in tickets else None)
    )
    ticket = ticket if isinstance(ticket, str) else None
    dec = _decision(conn, row, incident, ctx, ticket, output)
    allowed = ctx.get("allowed_rework_targets") or incident.get("allowed_rework_targets")
    target = _resolve_target(dec.get("target_ticket_id") or dec.get("target"), tickets, allowed)
    candidates = (
        dec.get("target_ticket_ids") or _obj(dec.get("data")).get("target_ticket_ids")
        or dec.get("targets") or dec.get("target")
    )
    targets = []
    if isinstance(candidates, list):
        for candidate in candidates:
            resolved = _resolve_target(candidate, tickets, allowed)
            if resolved and resolved not in targets:
                targets.append(resolved)
    if not ticket:
        ticket = target if not targets else targets[0] if len(targets) == 1 else None
    task, stage = tickets.get(ticket, (None, None))
    error = _decode(row["error_json"])
    inv = _obj(error) or ({"message": error} if error else {})
    fault = (
        incident.get("original_error") or incident.get("error") or payload.get("original_error")
        or inv.get("original_error") or _obj(inv.get("details")).get("original_error")
    )
    trigger = _obj(fault) or ({"message": fault} if fault else {})
    trigger = _obj(trigger.get("original_error")) or _obj(_obj(trigger.get("details")).get("original_error")) or trigger
    extra = _obj(trigger.get("details"))
    reason = _clean(dec.get("reason") or dec.get("instructions"), web)
    action = _clean(dec.get("action"), web, 80) or None
    if not ctx and not incident.get("kind") and row["agent"] != "supervisor" and action not in {
        "retry", "rework", "escalate", "park", "ok", "waive", "wait", "abort", "accept", "reject",
    }:
        action = None
    kind = incident.get("kind") or ctx.get("kind") or ("review" if ctx.get("decision_key") else None)
    start, updated = row["created_at"], row["updated_at"]
    end = time.time() if row["state"] in ("running", "queued") else updated
    event = {
        "id": row["invocation_id"], "request_id": request, "agent": row["agent"], "state": row["state"],
        "created_at": start, "updated_at": updated,
        "duration_seconds": max(0, end - start) if start is not None and end is not None else None,
        "target_task_id": task, "target_stage_id": stage, "decision_action": action,
        "summary": " ".join((reason or _clean(inv.get("message") or trigger.get("message"), web)).split())[:240],
    }
    if not detail:
        return event
    return {
        **event, "trigger_kind": _clean(kind, web, 100) or None,
        "decision": {
            "action": action, "reason": reason,
            "target_ticket_id": target,
            "target_ticket_ids": targets,
        } if action else None,
        "trigger_error": {
            "error_type": _clean(trigger.get("error_type") or trigger.get("type"), web, 160),
            "error_code": _clean(trigger.get("error_code") or trigger.get("code") or extra.get("error_code"), web, 160),
            "message": _clean(trigger.get("message"), web),
            "log_excerpt": _preview(trigger.get("log_excerpt") or extra.get("log_excerpt") or extra.get("stderr"), web, 4000),
        } if trigger else None,
        "invocation_error": {
            "error_type": _clean(inv.get("error_type") or inv.get("type"), web, 160),
            "message": _clean(inv.get("message"), web), "details": _preview(inv.get("details"), web, 4000),
        } if inv else None,
        "input_preview": _preview(raw, web), "output_preview": _preview(result, web),
    }


def read_invocations(root: Path, run_id: str, *, web: bool = False, invocation_id: str | None = None) -> list[dict[str, Any]]:
    path = sdk_state_db_path(root)
    if not run_id or not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
        return []
    with closing(open_sdk_state_readonly(path)) as conn:
        tickets = {}
        current = {}
        for ticket, role, instance, last in conn.execute(
            "SELECT ticket_id,role,instance_key,last_invocation_id FROM wf_tickets WHERE run_id=? AND kind!='subworkflow'",
            (run_id,),
        ):
            tickets[ticket] = (canonical_task_id(role, instance), role)
            if last:
                current[last] = ticket
        columns = ", ".join(
            f"CASE WHEN length({name})<=1048576 THEN {name} ELSE '…' END AS {name}"
            for name in ("input_json", "output_json", "error_json", "metadata_json")
        )
        sql = f"SELECT run_id,invocation_id,request_id,agent,state,created_at,updated_at,{columns} FROM sdk_invocations WHERE run_id=?"
        if invocation_id is None:
            rows = conn.execute(sql + " ORDER BY created_at DESC,invocation_id DESC LIMIT 40", (run_id,))
        else:
            rows = conn.execute(sql + " AND invocation_id=?", (run_id, invocation_id))
        return [
            _project(conn, row, tickets, current, state_dir=path.parent, web=web, detail=invocation_id is not None)
            for row in rows
        ]


def read_invocation_detail(root: Path, run_id: str, invocation_id: str, *, web: bool = False) -> dict[str, Any]:
    rows = read_invocations(root, run_id, invocation_id=invocation_id, web=web)
    if not rows:
        raise KeyError("invocation not found")
    return rows[0]
