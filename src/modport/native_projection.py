"""Pure read-only projection over native dispatcher-sdk WorkflowEngine SQLite state."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from dispatcher_sdk.workflows.contracts import ArtifactHandle
from dispatcher_sdk.workspace.blobs import BlobStore

from .evidence import digest, read_json
from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path, sdk_state_dir
from .workflow import AGENT_STAGES

ASSIGNMENT_BASE = "modport:agent-assignments:baseline"
ASSIGNMENT_PREFIX = "modport:agent-dispatch:"


def _unpack_blob_or_json(blobs: BlobStore | None, raw: str | None) -> Any:
    if raw is None:
        return None
    doc = json.loads(raw)
    if isinstance(doc, Mapping) and blobs is not None:
        ref = doc.get("_sdk_blob") or doc.get("_modport_blob")
        if ref is not None:
            return ArtifactHandle.from_dict(ref, blob_store=blobs).read_json()
    return doc


def canonical_task_id(role: str, instance_key: str | None = None) -> str:
    """Format a ModPort logical task ID without path separators."""
    clean_role = str(role or "stage").replace("/", "_").replace("\\", "_")
    if instance_key is not None and str(instance_key).strip():
        clean_inst = str(instance_key).strip().replace("/", "_").replace("\\", "_")
        return f"{clean_role}.{clean_inst}"
    return clean_role


def make_execution_id(run_id: str, task_id: str, attempt: int) -> str:
    """Format a filesystem-safe ModPort execution ID (`<run_id>:<task_id>:<attempt>`)."""
    safe_run = str(run_id).replace("/", "_").replace("\\", "_")
    safe_task = str(task_id).replace("/", "_").replace("\\", "_")
    return f"{safe_run}:{safe_task}:{int(attempt)}"


def _map_ticket_state_to_attempt(ticket_state: str) -> str:
    if ticket_state in {"pending", "invalidated", "rework_queued"}:
        return "queued"
    if ticket_state in {"waiting", "parked"}:
        return "blocked"
    if ticket_state in {"running", "supervising"}:
        return "running"
    if ticket_state == "settled":
        return "succeeded"
    if ticket_state == "cancelled":
        return "cancelled"
    if ticket_state in {"failed", "faulted"}:
        return "failed"
    return "queued"


def _snapshot_command_id(sdata: Any) -> str | None:
    if not isinstance(sdata, Mapping):
        return None
    direct = sdata.get("command_id")
    if isinstance(direct, str) and direct:
        return direct
    nested = sdata.get("data")
    if isinstance(nested, Mapping):
        nested_cmd = nested.get("command_id")
        if isinstance(nested_cmd, str) and nested_cmd:
            return nested_cmd
    return None


def _read_sdk_budget_usage(conn: sqlite3.Connection, run_id: str) -> tuple[int | None, dict[str, Any]]:
    try:
        row = conn.execute(
            "SELECT used_json, limits_json FROM sdk_budgets WHERE scope_id = ?",
            (f"run:{run_id}",),
        ).fetchone()
    except sqlite3.Error:
        return None, {}
    if row is None or not row["used_json"]:
        return None, {}
    try:
        used = json.loads(row["used_json"])
    except (ValueError, TypeError):
        return None, {}
    if not isinstance(used, Mapping):
        return None, {}
    calls = used.get("agent_calls")
    return (int(calls) if isinstance(calls, int) and not isinstance(calls, bool) else None), dict(used)


def _reconstruct_native_snapshot(
    conn: sqlite3.Connection, root: Path, blobs: BlobStore | None, run_id: str,
) -> dict[str, Any]:
    run_row = conn.execute("SELECT * FROM wf_runs WHERE run_id = ?", (run_id,)).fetchone()
    if run_row is None:
        raise KeyError(f"unknown run_id {run_id!r}")

    kv_r = conn.execute("SELECT v FROM sdk_kv_meta WHERE namespace = 'modport_run' AND k = ?", (run_id,)).fetchone()
    meta = _unpack_blob_or_json(blobs, kv_r[0]) if kv_r and kv_r[0] else {}
    if not isinstance(meta, Mapping):
        meta = {}

    ticket_rows = conn.execute("SELECT * FROM wf_tickets WHERE run_id = ? ORDER BY rowid ASC", (run_id,)).fetchall()
    snap_rows = conn.execute("SELECT * FROM wf_snapshots WHERE run_id = ? ORDER BY rev ASC, created_at ASC", (run_id,)).fetchall()
    wait_rows = conn.execute("SELECT * FROM wf_waits WHERE run_id = ? ORDER BY created_at ASC", (run_id,)).fetchall()
    effect_rows = conn.execute("SELECT * FROM wf_effects WHERE run_id = ?", (run_id,)).fetchall()
    decision_rows = conn.execute("SELECT * FROM wf_decisions WHERE run_id = ? ORDER BY created_at ASC", (run_id,)).fetchall()
    loop_rows = conn.execute("SELECT * FROM wf_converge_loops WHERE run_id = ?", (run_id,)).fetchall()

    req_data = _unpack_blob_or_json(blobs, run_row["request_json"]) if run_row["request_json"] else {}
    err_data = _unpack_blob_or_json(blobs, run_row["error_json"]) if run_row["error_json"] else None
    parked_report = _unpack_blob_or_json(blobs, run_row["parked_report_json"]) if run_row["parked_report_json"] else None

    header_doc: dict[str, Any] | None = None
    header_path = root / "run.json"
    if header_path.is_file() and not header_path.is_symlink():
        try:
            loaded_hdr = read_json(header_path)
            if (isinstance(loaded_hdr, dict) and loaded_hdr.get("run_id") == run_id
                    and int(loaded_hdr.get("generation", 1)) == int(run_row["reopen_epoch"] or 0) + 1):
                header_doc = loaded_hdr
        except Exception:
            header_doc = None

    snaps_by_ticket: dict[str, dict[int, Any]] = {}
    for sr in snap_rows:
        snaps_by_ticket.setdefault(str(sr["ticket_id"]), {})[int(sr["rev"])] = sr

    ticket_to_task = {
        str(tr["ticket_id"]): canonical_task_id(str(tr["role"]), tr["instance_key"])
        for tr in ticket_rows
        if str(tr["kind"]) != "subworkflow"
    }

    tasks: dict[str, dict[str, Any]] = {}
    agent_assignments = 0
    latest_acceptance = "unverified"

    for tr in ticket_rows:
        tid = str(tr["ticket_id"])
        tpayload = _unpack_blob_or_json(blobs, tr["payload_json"])
        if isinstance(tpayload, Mapping) and "attempts" in tpayload:
            tasks[tid] = {
                "task_id": tid,
                "dependencies": list(tpayload.get("dependencies") or ()),
                "attempts": list(tpayload.get("attempts") or ()),
            }
            continue
        if str(tr["kind"]) == "subworkflow":
            continue

        role = str(tr["role"])
        inst = tr["instance_key"]
        task_id = canonical_task_id(role, inst)
        raw_lineage = json.loads(tr["input_lineage_json"]) if tr["input_lineage_json"] else []
        deps: list[str] = []
        for item in raw_lineage:
            if isinstance(item, (list, tuple)) and item:
                dep_task = ticket_to_task.get(str(item[0]))
                if dep_task and dep_task != task_id and dep_task not in deps:
                    deps.append(dep_task)

        task_entry = tasks.setdefault(task_id, {"task_id": task_id, "dependencies": [], "attempts": []})
        for d in deps:
            if d not in task_entry["dependencies"]:
                task_entry["dependencies"].append(d)

        cur_rev = int(tr["current_rev"])
        settled_rev = int(tr["settled_rev"])
        t_state = str(tr["state"])
        t_snaps = snaps_by_ticket.get(tid, {})

        for rev in range(1, cur_rev + 1):
            base_attempt_num = len(task_entry["attempts"]) + 1
            exec_id = make_execution_id(run_id, task_id, rev)
            sr = t_snaps.get(rev)
            cmd_payload = {
                "run_id": run_id, "task_id": task_id, "stage_id": role, "command_id": exec_id,
                "run_dir": str(root), "attempt": base_attempt_num,
                "payload": {"instance_key": inst} if inst is not None else {},
            }
            if sr is not None and (rev < cur_rev or (t_state == "settled" and settled_rev == cur_rev)):
                sdata = json.loads(sr["data_json"]) if sr["data_json"] else {}
                snap_cmd = _snapshot_command_id(sdata)
                if snap_cmd:
                    exec_id = snap_cmd
                    cmd_payload["command_id"] = exec_id
                if isinstance(sdata, Mapping) and "status" in sdata and "stage_id" in sdata:
                    res_val = dict(sdata)
                else:
                    outs = dict(sdata) if isinstance(sdata, Mapping) else {"value": sdata}
                    if isinstance(sdata, Mapping) and sdata.get("action") in {"ok", "rework", "waive", "retry", "wait", "escalate", "abort"}:
                        outs.setdefault("verdict", "approved" if sdata["action"] in {"ok", "waive"} else "rejected")
                        outs.setdefault("decision", dict(sdata))
                    res_val = {
                        "status": "completed", "run_id": run_id, "task_id": task_id,
                        "stage_id": role, "command_id": exec_id, "outputs": outs,
                        "detail": str(sdata.get("detail") or sdata.get("reason") or "") if isinstance(sdata, Mapping) else "",
                        "error_code": sdata.get("error_code") if isinstance(sdata, Mapping) else None,
                    }
                if role in AGENT_STAGES:
                    agent_assignments += 1
                if role == "delivery" and isinstance(res_val.get("outputs"), Mapping):
                    acc_val = res_val["outputs"].get("acceptance_status")
                    if isinstance(acc_val, str) and acc_val:
                        latest_acceptance = acc_val
                task_entry["attempts"].append({
                    "attempt": base_attempt_num, "state": "succeeded", "dispatched": True,
                    "command": {"execution_id": exec_id, "handler_id": f"modport.{role}", "payload": cmd_payload},
                    "result": {"value": res_val, "completed_at": float(sr["created_at"])},
                    "error": None,
                })
            elif rev == cur_rev:
                if t_state == "invalidated":
                    continue
                att_state = _map_ticket_state_to_attempt(t_state)
                err_obj = json.loads(tr["error_json"]) if tr["error_json"] else None
                if (
                    t_state in {"failed", "faulted"}
                    and isinstance(err_obj, dict)
                    and "original_error" not in err_obj
                ):
                    try:
                        sup_trace = conn.execute(
                            "SELECT payload_json FROM wf_trace "
                            "WHERE run_id = ? AND ticket_id = ? AND rev = ? AND event_type = 'supervision_started' "
                            "ORDER BY seq DESC LIMIT 1",
                            (run_id, tid, cur_rev),
                        ).fetchone()
                        if sup_trace and sup_trace[0]:
                            orig_doc = _unpack_blob_or_json(blobs, sup_trace[0])
                            if (
                                isinstance(orig_doc, Mapping)
                                and orig_doc.get("message")
                                and orig_doc.get("message") != err_obj.get("message")
                            ):
                                err_obj = {"original_error": dict(orig_doc), **err_obj}
                    except sqlite3.Error:
                        pass
                deadline_at = (header_doc or {}).get("deadline_epoch")
                task_entry["attempts"].append({
                    "attempt": base_attempt_num, "state": att_state, "dispatched": att_state != "queued",
                    "command": {
                        "execution_id": exec_id, "handler_id": f"modport.{role}", "payload": cmd_payload,
                        **({"deadline_at": deadline_at} if deadline_at is not None else {}),
                    },
                    "result": None, "error": err_obj,
                })

    for dr in decision_rows:
        if str(dr["source_kind"]) == "supervisor":
            agent_assignments += 1

    waits: dict[str, dict[str, Any]] = {}
    for wr in wait_rows:
        wid = str(wr["wait_key"])
        wp = _unpack_blob_or_json(blobs, wr["payload_json"]) or {}
        waits[wid] = dict(wp["_modport_wait"]) if isinstance(wp, Mapping) and "_modport_wait" in wp else {
            "wait_id": wid, "state": str(wr["state"]), "payload": wp,
        }

    signals: dict[str, dict[str, Any]] = {}
    reopen_generation = int(meta.get("generation", 1) or 1)
    run_cols = set(run_row.keys()) if hasattr(run_row, "keys") else set()
    sdk_reopen_epoch = int(run_row["reopen_epoch"] or 0) if "reopen_epoch" in run_cols else 0
    sdk_driver_epoch = int(run_row["driver_epoch"] or 0) if "driver_epoch" in run_cols else 0
    if sdk_reopen_epoch > 0:
        reopen_generation = max(reopen_generation, sdk_reopen_epoch + 1)
    assignment_base: int | None = None
    admitted = 0
    for er in effect_rows:
        ek = str(er["effect_key"])
        if ek == ASSIGNMENT_BASE:
            assignment_base = int(json.loads(er["value_json"]))
        elif ek.startswith(ASSIGNMENT_PREFIX):
            admitted += 1
        elif ek.startswith("signal:"):
            signals[ek[len("signal:") :]] = _unpack_blob_or_json(blobs, er["value_json"]) or {}
        elif ek == "__modport_generation__" or ek.startswith("__reopen_gen_"):
            try:
                reopen_generation = max(reopen_generation, int(json.loads(er["value_json"])))
            except Exception:
                pass
        elif ek == "__reopen_epoch__":
            try:
                epoch_val = int(json.loads(er["value_json"]))
                sdk_reopen_epoch = max(sdk_reopen_epoch, epoch_val)
                reopen_generation = max(reopen_generation, epoch_val + 1)
            except Exception:
                pass

    budget_calls, budget_used = _read_sdk_budget_usage(conn, run_id)
    raw_status = str(run_row["status"])
    app_state: dict[str, Any] = dict(meta.get("application_state") or {})
    app_state.setdefault("acceptance_status", latest_acceptance)
    app_state.setdefault("effective_tasks", {
        tid: t["attempts"][-1]["command"]["execution_id"]
        for tid, t in tasks.items()
        if t.get("attempts") and t["attempts"][-1].get("state") == "succeeded"
    })
    app_state.setdefault("history", [])
    app_state.setdefault("processed", [])
    observed_calls = (
        budget_calls
        if budget_calls is not None
        else (
            assignment_base + admitted
            if assignment_base is not None
            else max(int(app_state.get("agent_assignments", 0) or 0), agent_assignments)
        )
    )
    app_state["agent_assignments"] = max(observed_calls, agent_assignments)
    if budget_used:
        app_state["budget_used"] = budget_used

    if raw_status == "parked_action_required":
        effective_state = "running"
        action_doc = dict(parked_report) if isinstance(parked_report, Mapping) else {"reason": "workflow parked for operator action"}
        app_state["action_required"] = action_doc
        waits.setdefault("parked:action_required", {
            "wait_id": "parked:action_required", "state": "open",
            "payload": {"kind": "external_coordination", "report": action_doc},
        })
    elif raw_status == "waiting":
        effective_state = "running"
    elif raw_status in {"succeeded", "failed", "cancelled", "running"}:
        effective_state = raw_status
    else:
        effective_state = "running"

    if effective_state == "failed" and isinstance(err_data, Mapping):
        from .lifecycle import is_hard_stop_error

        msg = str(err_data.get("message") or err_data.get("error_type") or err_data.get("type") or "")
        if msg and not app_state.get("terminal_reason"):
            app_state["terminal_reason"] = msg[:2000]
        if (
            msg in {"provider_quota_exhausted", "supervisor_provider_quota_exhausted"}
            or is_hard_stop_error(err_data)
        ):
            app_state.setdefault("stop_reason", (msg or "provider_quota_exhausted")[:500])
            app_state["hard_stop"] = True
    elif effective_state == "cancelled" and not app_state.get("stop_reason"):
        msg = str(err_data.get("message") or "user_cancelled") if isinstance(err_data, Mapping) else "user_cancelled"
        app_state["stop_reason"] = msg[:500]
        if msg == "user_cancelled":
            app_state["user_cancelled"] = True

    effective_input: Any = req_data
    effective_def: Any = req_data.get("definition") if isinstance(req_data, Mapping) else None
    if header_doc is not None and isinstance(req_data, Mapping) and req_data.get("_modport_native_envelope"):
        hdr_req = header_doc.get("request") if isinstance(header_doc.get("request"), Mapping) else {}
        hdr_def = header_doc.get("definition") if isinstance(header_doc.get("definition"), Mapping) else {}
        if (
            req_data.get("run_id") == header_doc.get("run_id")
            and req_data.get("request_sha256") == digest(dict(hdr_req))
            and req_data.get("definition_sha256") == digest(dict(hdr_def))
            and (
                req_data.get("header_sha256") == header_doc.get("header_sha256")
                or (reopen_generation >= 1 and isinstance(header_doc.get("continuation"), Mapping))
            )
        ):
            effective_input = header_doc
            effective_def = header_doc.get("definition")

    loops_summary = [
        {
            "loop_key": str(lr["loop_key"]), "current_round": int(lr["current_round"]),
            "max_rounds": lr["max_rounds"], "state": str(lr["state"]),
            "converged_round": lr["converged_round"], "stagnant_rounds": int(lr["stagnant_rounds"]),
            "tripped_reason": lr["tripped_reason"],
        }
        for lr in loop_rows
    ]

    return {
        "run_id": str(run_row["run_id"]), "workflow_name": str(run_row["workflow_name"]),
        "state": effective_state, "sdk_workflow_status": raw_status,
        "revision": int(run_row["revision"]) + 1 + len(snap_rows),
        "generation": reopen_generation, "sdk_reopen_epoch": sdk_reopen_epoch,
        "sdk_driver_epoch": sdk_driver_epoch, "input": effective_input,
        "definition": effective_def, "error": err_data, "parked_report": parked_report,
        "finish_reason": meta.get("finish_reason") or app_state.get("stop_reason") or app_state.get("terminal_reason"),
        "tasks": tasks, "waits": waits, "signals": signals,
        "application_state": app_state, "native_loops": loops_summary,
    }


def read_run_snapshot_readonly(run_dir: str | Path, run_id: str) -> dict[str, Any]:
    """Reconstruct an authoritative Run snapshot strictly read-only (`?mode=ro` + `query_only=ON`)."""
    root_path = Path(run_dir).resolve()
    db_path = sdk_state_db_path(root_path)
    if not db_path.is_file() or db_path.is_symlink():
        raise FileNotFoundError(f"missing state.sqlite3 in {root_path}")
    blobs_dir = sdk_state_dir(root_path) / ".sdk" / "blobs"
    blobs = BlobStore(blobs_dir) if blobs_dir.is_dir() else None
    conn = open_sdk_state_readonly(db_path)
    try:
        return _reconstruct_native_snapshot(conn, root_path, blobs, run_id)
    finally:
        conn.close()


@dataclass(frozen=True)
class AvailabilitySummary:
    task_id: str
    execution_id: str | None
    state: str
    attempt: int
    fence: int
    lease_expires_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id, "execution_id": self.execution_id, "state": self.state,
            "attempt": self.attempt, "fence": self.fence, "lease_expires_at": self.lease_expires_at,
        }


@dataclass(frozen=True)
class AvailabilityReport:
    run_id: str
    run_state: str
    run_revision: int
    observed_at: float
    complete: bool
    summaries_truncated: bool
    snapshot_consistency: str
    kernel_event_sequence: int
    task_count: int
    active_leases: int
    expired_leases: int
    queued_ready: int
    future_retries: int
    pending_commands: int
    pending_result_sync: int
    pending_result_delivery: int
    open_waits: int
    waiting_count: int
    recovery_required: int
    unknown_effects: int
    missing_executions: int
    reason_codes: tuple[str, ...]
    summaries: list[AvailabilitySummary]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id, "run_state": self.run_state, "run_revision": self.run_revision,
            "observed_at": self.observed_at, "complete": self.complete,
            "summaries_truncated": self.summaries_truncated, "snapshot_consistency": self.snapshot_consistency,
            "kernel_event_sequence": self.kernel_event_sequence, "task_count": self.task_count,
            "active_leases": self.active_leases, "expired_leases": self.expired_leases,
            "queued_ready": self.queued_ready, "future_retries": self.future_retries,
            "pending_commands": self.pending_commands, "pending_result_sync": self.pending_result_sync,
            "pending_result_delivery": self.pending_result_delivery, "open_waits": self.open_waits,
            "waiting_count": self.waiting_count, "recovery_required": self.recovery_required,
            "unknown_effects": self.unknown_effects, "missing_executions": self.missing_executions,
            "reason_codes": list(self.reason_codes),
            "summaries": [item.to_dict() for item in self.summaries],
        }


def inspect_work_availability_readonly(
    run_dir: str | Path, run_id: str, *,
    sample_limit: int | None = 200, effect_scan_limit: int = 0,
) -> AvailabilityReport:
    """Inspect active ticket/task summaries strictly read-only, prioritizing active work before truncation."""
    del effect_scan_limit
    root_path = Path(run_dir).resolve()
    db_path = sdk_state_db_path(root_path)
    if not db_path.is_file() or db_path.is_symlink():
        raise FileNotFoundError(f"missing state.sqlite3 in {root_path}")
    blobs_dir = sdk_state_dir(root_path) / ".sdk" / "blobs"
    blobs = BlobStore(blobs_dir) if blobs_dir.is_dir() else None
    conn = open_sdk_state_readonly(db_path)
    try:
        snap = _reconstruct_native_snapshot(conn, root_path, blobs, run_id)
        seq_row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM wf_trace WHERE run_id = ?", (run_id,)).fetchone()
        max_seq = int(seq_row[0] or 0) if seq_row is not None else 0
        intent_row = conn.execute(
            "SELECT COUNT(*) FROM sdk_intents WHERE state IN ('performing', 'indeterminate', 'recovery_required')"
        ).fetchone()
        unknown_effects = int(intent_row[0] or 0) if intent_row is not None else 0
    finally:
        conn.close()

    now = time.time()
    all_tasks = snap.get("tasks") or {}
    summaries: list[AvailabilitySummary] = []
    active_leases = queued_ready = recovery_required = 0
    limit = len(all_tasks) if sample_limit is None else max(0, int(sample_limit))
    priority = {
        "leased": 0, "running": 0, "recovery_required": 1,
        "queued": 2, "pending_dispatch": 2, "planned": 2,
    }

    def sample_order(item: tuple[str, Any]) -> tuple[int, str]:
        task_id, task = item
        attempts = task.get("attempts") or [{}]
        return priority.get(attempts[-1].get("state") or "planned", 3), task_id

    truncated = False
    for task_id, task in sorted(all_tasks.items(), key=sample_order):
        atts = task.get("attempts") or ()
        if not atts:
            continue
        cur = atts[-1]
        cmd = cur.get("command") or {}
        att_state = str(cur.get("state") or "planned")
        if att_state in {"leased", "running"}:
            active_leases += 1
        elif att_state in {"queued", "pending_dispatch", "planned"}:
            queued_ready += 1
        elif att_state == "recovery_required":
            recovery_required += 1
        deadline_at = cmd.get("deadline_at")
        lease_expires_at: float | None = None
        if att_state in {"leased", "running"}:
            lease_expires_at = (
                float(deadline_at)
                if isinstance(deadline_at, (int, float)) and not isinstance(deadline_at, bool) and float(deadline_at) > now
                else now + 3600.0
            )
        if len(summaries) < limit:
            summaries.append(AvailabilitySummary(
                task_id=task_id, execution_id=cmd.get("execution_id"), state=att_state,
                attempt=int(cur.get("attempt", len(atts)) or 1), fence=1, lease_expires_at=lease_expires_at,
            ))
        else:
            truncated = True
    open_waits = sum(
        1 for w in (snap.get("waits") or {}).values() if isinstance(w, Mapping) and w.get("state") == "open"
    )
    return AvailabilityReport(
        run_id=run_id, run_state=str(snap["state"]), run_revision=int(snap["revision"]),
        observed_at=now, complete=not truncated, summaries_truncated=truncated,
        snapshot_consistency="consistent", kernel_event_sequence=max_seq,
        task_count=len(all_tasks), active_leases=active_leases, expired_leases=0,
        queued_ready=queued_ready, future_retries=0, pending_commands=0,
        pending_result_sync=0, pending_result_delivery=0, open_waits=open_waits,
        waiting_count=open_waits, recovery_required=recovery_required,
        unknown_effects=unknown_effects, missing_executions=0, reason_codes=(), summaries=summaries,
    )


__all__ = [
    "ASSIGNMENT_BASE",
    "ASSIGNMENT_PREFIX",
    "AvailabilityReport",
    "AvailabilitySummary",
    "canonical_task_id",
    "inspect_work_availability_readonly",
    "make_execution_id",
    "read_run_snapshot_readonly",
]
