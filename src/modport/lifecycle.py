"""Single Lifecycle Authority coordinating Run cancel, reopen, continue, recover, and read-only driver observation."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack
import json
import math
from pathlib import Path
import stat
import time
from typing import Any
from uuid import uuid4

from .atomic_resource import atomic_publish_file
from .model_policy import load_model_config, validate_model_config
from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path
from .sdk_workflows import open_modport_workflow_engine
from .workflow import STAGE_IDS

RESEARCH_INTERRUPTIBLE_ROLES = frozenset({
    "research_cleanup", "background", "skill_lookup", "skill_resolve", "preparation", "project_init",
})
UNSUPPORTED_BUDGET_EXTENSION_KEYS = frozenset({
    "max_seconds", "max_agent_assignments", "max_rework_rounds", "max_tokens", "execution_max_attempts",
})
TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled"})
DRIVER_HEARTBEAT_TIMEOUT_SECONDS = 30


def driver_snapshot_from_observation(obs: Mapping[str, Any] | None, *, now: float | None = None) -> dict[str, Any] | None:
    """Convert `read_driver_observation_readonly` facts into a normalized driver snapshot dict."""
    if not isinstance(obs, Mapping):
        return None
    if "pid" in obs and "birth" in obs:
        return dict(obs)
    eff_now = time.time() if now is None else float(now)
    lease_held = bool(obs.get("lease_held"))
    hist = obs.get("driver_history")
    if isinstance(hist, Mapping):
        pid = hist.get("pid")
        birth = hist.get("birth")
        if not isinstance(birth, str) or not birth:
            boot, ticks = hist.get("boot_id"), hist.get("start_ticks")
            birth = f"{boot}:{ticks}" if boot and ticks is not None else str(ticks or "")
        snap: dict[str, Any] = {
            "run_id": obs.get("run_id"),
            "pid": pid,
            "birth": birth,
            "status": hist.get("status") or ("running" if (lease_held or not hist.get("released_at")) else "stopped"),
            "timestamp": hist.get("timestamp") if "timestamp" in hist else (eff_now if lease_held else (hist.get("released_at") or hist.get("acquired_at"))),
            "driver_epoch": hist.get("driver_epoch", obs.get("driver_epoch", 0)),
        }
        if "pid_namespace" in hist and hist.get("pid_namespace") is not None:
            snap["pid_namespace"] = hist["pid_namespace"]
        return snap
    if lease_held:
        return {
            "run_id": obs.get("run_id"),
            "pid": 0,
            "birth": "lease-held",
            "status": "running",
            "timestamp": eff_now,
            "driver_epoch": obs.get("driver_epoch", 0),
        }
    return None


def read_run_availability(
    root: Path, run_id: str, *, sample_limit: int | None = 100, effect_scan_limit: int = 1000
) -> Any:
    from .native_projection import inspect_work_availability_readonly

    db_file = Path(root) / ".modport/sdk/state.sqlite3"
    info = db_file.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(".modport/sdk/state.sqlite3 is not an existing regular database")
    return inspect_work_availability_readonly(root, run_id, sample_limit=sample_limit, effect_scan_limit=effect_scan_limit)


def _runner_health(
    *,
    driver_alive: bool,
    run_state: str,
    now: float,
    snapshot: Mapping[str, Any] | None = None,
    worker_activity: bool | None = None,
    namespace_match: bool | None = None,
) -> dict[str, Any]:
    heartbeat_age = None
    reported_status = None
    if isinstance(snapshot, Mapping):
        reported_status = snapshot.get("status")
        timestamp = snapshot.get("timestamp")
        if not isinstance(timestamp, bool) and isinstance(timestamp, (int, float)) and math.isfinite(timestamp):
            heartbeat_age = max(0.0, now - float(timestamp))
    if run_state in TERMINAL_STATES:
        status, reason = "stopped", "sdk_run_terminal"
    elif reported_status in {"failed", "stopped"}:
        status, reason = "interrupted", "driver_reported_" + str(reported_status)
    elif not driver_alive and namespace_match is False:
        if heartbeat_age is not None and heartbeat_age > DRIVER_HEARTBEAT_TIMEOUT_SECONDS:
            status, reason = "unresponsive", "driver_heartbeat_stale_pid_namespace_unverified"
        else:
            status, reason = "uncertain", "driver_pid_namespace_unverified"
    elif not driver_alive and reported_status == "running" and heartbeat_age is not None and heartbeat_age <= DRIVER_HEARTBEAT_TIMEOUT_SECONDS:
        status, reason = "uncertain", "recent_heartbeat_process_not_visible"
    elif not driver_alive:
        status, reason = "interrupted", "driver_process_not_alive"
    elif heartbeat_age is not None and heartbeat_age > DRIVER_HEARTBEAT_TIMEOUT_SECONDS:
        status, reason = "unresponsive", "driver_heartbeat_stale"
    else:
        status, reason = "healthy", "driver_process_alive"
    return {
        "status": status,
        "reason": reason,
        "driver_alive": driver_alive,
        "reported_status": reported_status,
        "heartbeat_age_seconds": heartbeat_age,
        "heartbeat_timeout_seconds": DRIVER_HEARTBEAT_TIMEOUT_SECONDS,
        "worker_activity_observed": worker_activity,
        "pid_namespace_match": namespace_match,
    }


def _reject_unsupported_budget_extensions(budget_overrides: Mapping[str, Any] | None, extra: Mapping[str, Any]) -> None:
    non_none = {k: v for k, v in (budget_overrides or {}).items() if v is not None}
    bad = sorted(set(non_none) | (set(extra) & UNSUPPORTED_BUDGET_EXTENSION_KEYS))
    if bad:
        raise ValueError(f"in-place reopen/continue cannot extend frozen budget parameters ({', '.join(bad)}); submit a new Run")


def _load_run_header(root: Path) -> dict[str, Any]:
    run_file = root / "run.json"
    return dict(json.loads(run_file.read_text(encoding="utf-8"))) if run_file.is_file() else {}


def _save_run_header(root: Path, header: Mapping[str, Any]) -> None:
    atomic_publish_file(root / "run.json", json.dumps(dict(header), indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def read_driver_observation_readonly(run_dir: str | Path, run_id: str | None = None) -> dict[str, Any]:
    """Return authoritative Run status + non-blocking flock liveness + wf_driver_history identity."""
    from .runner import is_driver_lease_held

    root = Path(run_dir).resolve()
    lease_held = is_driver_lease_held(root)
    db_path = sdk_state_db_path(root)
    obs: dict[str, Any] = {
        "run_id": run_id, "status": "unknown", "revision": 0, "reopen_epoch": 0, "driver_epoch": 0,
        "lease_held": lease_held, "alive": lease_held, "execution_health": "healthy" if lease_held else "stopped",
        "driver_history": None, "driver_sig": "", "open_waits": [], "error": None, "parked_report": None,
    }
    if not db_path.is_file():
        return obs
    cols = "run_id, status, revision, reopen_epoch, driver_owner, driver_epoch, error_json, parked_report_json"
    with open_sdk_state_readonly(db_path) as conn:
        row = conn.execute(f"SELECT {cols} FROM wf_runs WHERE run_id = ?", (run_id,)).fetchone() if run_id is not None else conn.execute(f"SELECT {cols} FROM wf_runs ORDER BY created_at DESC LIMIT 1").fetchone()
        if row is None:
            return obs
        resolved_id, status = str(row[0]), str(row[1])
        obs.update(run_id=resolved_id, status=status, revision=int(row[2] or 0), reopen_epoch=int(row[3] or 0),
                   driver_owner=row[4], driver_epoch=int(row[5] or 0),
                   error=json.loads(row[6]) if row[6] else None, parked_report=json.loads(row[7]) if row[7] else None)
        waits = conn.execute("SELECT wait_key FROM wf_waits WHERE run_id = ? AND state = 'open' ORDER BY created_at ASC", (resolved_id,)).fetchall()
        obs["open_waits"] = [str(w[0]) for w in waits]
        hist_row = conn.execute("SELECT v FROM sdk_kv_meta WHERE namespace = 'wf_driver_history' AND k = ?", (resolved_id,)).fetchone()
        if hist_row and hist_row[0]:
            hist = json.loads(hist_row[0])
            obs["driver_history"] = hist
            obs["driver_sig"] = f"epoch:{hist.get('driver_epoch', obs['driver_epoch'])}:{hist.get('pid', 0)}:{hist.get('start_ticks', '')}"
        elif obs["driver_epoch"] > 0:
            obs["driver_sig"] = f"epoch:{obs['driver_epoch']}:{row[4] or 'none'}"
    obs["execution_health"] = "interrupted" if (status == "running" and not lease_held) else ("healthy" if lease_held else "stopped")
    return obs


def read_business_progress_key_readonly(run_dir: str | Path, run_id: str | None = None) -> tuple[tuple[str, int], ...]:
    """Return the sole valid Watchdog zero-progress key: sorted settled (ticket_id, settled_rev) pairs."""
    db_path = sdk_state_db_path(Path(run_dir).resolve())
    if not db_path.is_file():
        return ()
    with open_sdk_state_readonly(db_path) as conn:
        if (eff_id := run_id) is None:
            r = conn.execute("SELECT run_id FROM wf_runs ORDER BY created_at DESC LIMIT 1").fetchone()
            if r is None:
                return ()
            eff_id = str(r[0])
        rows = conn.execute(
            "SELECT ticket_id, settled_rev FROM wf_tickets WHERE run_id = ? AND settled_rev > 0 AND state = 'settled' ORDER BY ticket_id ASC", (eff_id,),
        ).fetchall()
    return tuple((str(r[0]), int(r[1])) for r in rows if int(r[1] or 0) > 0)


def read_run_config_readonly(run_dir: str | Path, run_id: str | None = None) -> dict[str, Any]:
    """Read frozen/updated target_runtime_selection and model_policy from state.sqlite3 or run.json."""
    root = Path(run_dir).resolve()
    header = _load_run_header(root)
    cfg: dict[str, Any] = {k: dict(header[k]) for k in ("target_runtime_selection", "model_policy") if isinstance(header.get(k), Mapping)}
    if isinstance(header.get("deadline_epoch"), (int, float)) and not isinstance(header.get("deadline_epoch"), bool):
        cfg["deadline_epoch"] = float(header["deadline_epoch"])
    db_path = sdk_state_db_path(root)
    if db_path.is_file():
        with open_sdk_state_readonly(db_path) as conn:
            q = "SELECT run_id, request_json FROM wf_runs WHERE run_id = ?" if run_id else "SELECT run_id, request_json FROM wf_runs ORDER BY created_at DESC LIMIT 1"
            row = conn.execute(q, (run_id,) if run_id else ()).fetchone()
            if row:
                effs = conn.execute("SELECT value_json FROM wf_effects WHERE run_id = ? AND effect_key LIKE 'modport_run_config:%' ORDER BY effect_key ASC", (str(row[0]),)).fetchall()
                for raw in (row[1], *(r[0] for r in effs)):
                    doc = json.loads(raw) if raw else None
                    if isinstance(doc, Mapping):
                        cfg.update({k: dict(doc[k]) for k in ("target_runtime_selection", "model_policy") if isinstance(doc.get(k), Mapping)})
    return cfg


def cancel_run(
    run_dir: str | Path, run_id: str, *, reason: str = "user_cancelled",
    active_engine: Any = None, wait_quiescent_seconds: float = 0.0,
) -> dict[str, Any]:
    """Atomically cancel wf_runs, wf_tickets, and sdk_invocations via SDK WorkflowEngine."""
    from .evidence import workspace_lock
    from .runner import is_driver_lease_held

    root = Path(run_dir).resolve()

    def _apply_cancel(eng: Any) -> dict[str, Any]:
        res = eng.cancel_run(run_id, reason=reason)
        if str(res.get("status")) == "failed":
            eng.store.update_run_status(
                run_id,
                "cancelled",
                error={"type": "Cancelled", "message": reason},
                allowed_from=("running", "waiting", "parked_action_required", "failed"),
            )
            res = eng.store.get_run(run_id)
        return res

    if active_engine is not None:
        result = _apply_cancel(active_engine)
    else:
        with workspace_lock(root / ".locks" / "continuation"):
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                result = _apply_cancel(eng)
            finally:
                eng.close()
    if wait_quiescent_seconds > 0:
        deadline = time.monotonic() + float(wait_quiescent_seconds)
        while time.monotonic() < deadline and is_driver_lease_held(root):
            time.sleep(0.05)
    return result


def _persist_run_config(
    root: Path, eng: Any, run_id: str, next_epoch: int, *, reason: str,
    isolate_test_runtime: bool = False, model_config: Mapping[str, Any] | str | Path | None = None,
) -> None:
    from .evidence import atomic_json, digest
    from .runtime_selection import new_runtime_selection

    cur_cfg = read_run_config_readonly(root, run_id)
    header = _load_run_header(root)
    selection = cur_cfg.get("target_runtime_selection") or header.get("target_runtime_selection")
    if isolate_test_runtime:
        selection = new_runtime_selection(reason)
    policy = cur_cfg.get("model_policy") or header.get("model_policy")
    if model_config is not None:
        policy = validate_model_config(model_config) if isinstance(model_config, Mapping) else load_model_config(model_config)
        atomic_json(root / "artifacts" / "model-policy.json", policy)
    cfg_patch = {k: dict(v) for k, v in (("target_runtime_selection", selection), ("model_policy", policy)) if isinstance(v, Mapping)}
    if cfg_patch:
        eng.store.put_effect(run_id, f"modport_run_config:{next_epoch:06d}", cfg_patch)
    if header:
        header.update(cfg_patch, generation=int(header.get("generation", 1)) + 1,
                      continuation={"previous_run_id": run_id, "reason": reason, "continued_at": time.time()})
        if "header_sha256" in header:
            header.pop("header_sha256", None)
            header["header_sha256"] = digest(header)
        _save_run_header(root, header)


def reopen_run(
    run_dir: str | Path, run_id: str, *, reason: str = "reopened",
    start_stage: str | None = None, isolate_test_runtime: bool = False,
    model_config: Mapping[str, Any] | str | Path | None = None,
    budget_overrides: Mapping[str, Any] | None = None, **extra_kwargs: Any,
) -> dict[str, Any]:
    """Reopen a parked/waiting/failed Run under fixed continuation -> driver_lease lock order."""
    from .runner import hold_driver_lock_nonblocking
    from .evidence import workspace_lock

    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reopen/continue requires a non-empty reason")
    _reject_unsupported_budget_extensions(budget_overrides, extra_kwargs)
    unknown = set(extra_kwargs) - UNSUPPORTED_BUDGET_EXTENSION_KEYS
    if unknown:
        raise ValueError(f"unsupported lifecycle options: {', '.join(sorted(unknown))}")
    eff_stage = None if start_stage == "contract_diagnose" else start_stage
    if eff_stage is not None and eff_stage not in STAGE_IDS:
        raise ValueError(f"unknown start_stage {start_stage!r}")

    root = Path(run_dir).resolve()
    with ExitStack() as stack:
        stack.enter_context(workspace_lock(root / ".locks" / "continuation", blocking=False))
        stack.enter_context(hold_driver_lock_nonblocking(root))
        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            cur = eng.store.get_run(run_id)
            if str(cur["status"]) in ("cancelled", "succeeded"):
                raise ValueError(f"{cur['status']} workflow run cannot be reopened")
            res = eng.reopen_run(run_id, reason=reason.strip(), reset_stage=eff_stage, allow_cancelled=False)
            _persist_run_config(root, eng, run_id, eng.store.get_reopen_epoch(run_id), reason=reason.strip(),
                                isolate_test_runtime=isolate_test_runtime, model_config=model_config)
            return res
        finally:
            eng.close()


def continue_run(run_dir: str | Path, run_id: str, *, reason: str = "continue", **kwargs: Any) -> dict[str, Any]:
    """User continuation entrypoint delegating to reopen_run with full parameter validation."""
    return reopen_run(run_dir, run_id, reason=reason, **kwargs)


def recover_run(run_dir: str | Path, run_id: str, *, cancel_interrupted_research: bool = False) -> dict[str, Any]:
    """Reconcile interrupted in-flight tickets after verifying no active Driver holds DriverLease."""
    from .runner import hold_driver_lock_nonblocking
    from .evidence import workspace_lock

    root = Path(run_dir).resolve()
    with ExitStack() as stack:
        stack.enter_context(workspace_lock(root / ".locks" / "continuation"))
        stack.enter_context(hold_driver_lock_nonblocking(root))
        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            run_row = eng.store.get_run(run_id)
            if str(run_row["status"]) in ("succeeded", "cancelled"):
                return run_row
            cancelled_tids, requeued_tids = [], []
            for row in eng.store.list_tickets(run_id):
                if row["state"] not in ("running", "supervising"):
                    continue
                tid, rev = str(row["ticket_id"]), int(row["current_rev"])
                if cancel_interrupted_research and str(row["role"]) in RESEARCH_INTERRUPTIBLE_ROLES:
                    eng.store.set_ticket_state(run_id, tid, "cancelled", expected_rev=rev,
                                               error={"type": "InterruptedResearchCancelled", "message": "cancelled on recover"})
                    eng.store.open_wait(run_id, f"research_cancelled:{tid}", payload={"ticket_id": tid, "role": row["role"]})
                    eng.store.record_trace(run_id, "interrupted_research_cancelled", ticket_id=tid, rev=rev, payload={"role": row["role"]})
                    cancelled_tids.append(tid)
                else:
                    eng.store.set_ticket_state(run_id, tid, "pending", expected_rev=rev)
                    requeued_tids.append(tid)
            return {
                "run_id": run_id, "status": eng.store.get_run(run_id)["status"],
                "cancelled_research_tickets": cancelled_tids, "requeued_tickets": requeued_tids,
            }
        finally:
            eng.close()


def import_research(
    run_dir: str | Path, run_id: str, *, ticket_id: str,
    data: Mapping[str, Any], artifacts: Mapping[str, tuple[bytes | str, str]] | None = None,
) -> dict[str, Any]:
    """Settle a cancelled research ticket with operator-imported artifacts and release its wait gate."""
    from dispatcher_sdk.workflows.contracts import validate_schema
    from .evidence import workspace_lock
    from .runner import hold_driver_lock_nonblocking
    from .sdk_workflows import ALL_WORKFLOW_ROLES

    root = Path(run_dir).resolve()
    with ExitStack() as stack:
        stack.enter_context(workspace_lock(root / ".locks" / "continuation"))
        stack.enter_context(hold_driver_lock_nonblocking(root))
        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            trow = eng.store.get_ticket(run_id, ticket_id)
            if trow is None:
                raise KeyError(f"unknown research ticket {ticket_id!r}")
            role_name = str(trow["role"])
            if role_name not in RESEARCH_INTERRUPTIBLE_ROLES:
                raise ValueError(f"ticket {ticket_id!r} ({role_name}) is not an importable research stage")
            c_obj = ALL_WORKFLOW_ROLES.get(role_name)
            norm_data = dict(data)
            if c_obj is not None and c_obj.output_schema is not None:
                norm_data = validate_schema(norm_data, c_obj.output_schema, path=f"{role_name}.output")
            sealed: dict[str, dict[str, Any]] = {}
            for art_name, (content, rel_path) in (artifacts or {}).items():
                h = eng.blobs.put_bytes(content, name=art_name, source_path=rel_path) if isinstance(content, bytes) else eng.blobs.put_text(str(content), name=art_name, source_path=rel_path)
                sealed[art_name] = h.to_dict()
            if c_obj is not None:
                missing_arts = [k for k, d in c_obj.declared_artifacts.items() if d.required and k not in sealed]
                if missing_arts:
                    raise ValueError(f"research-import for {role_name!r} missing required declared artifacts: {missing_arts!r}")
            eng.store.settle_ticket(
                run_id=run_id, ticket_id=ticket_id, rev=int(trow["current_rev"]), role=role_name,
                instance_key=trow["instance_key"], input_digest=str(trow["input_digest"]),
                input_lineage=trow["input_lineage"], data=norm_data, artifacts=sealed,
                git_commit=None, session_id=None, invocation_id=f"research-import:{uuid4().hex[:12]}",
                waived=True, allow_cancelled_ticket=True,
            )
            eng.release_wait(run_id, f"research_cancelled:{ticket_id}", payload={"imported": True})
            return eng.store.get_run(run_id)
        finally:
            eng.close()


def watchdog_recover(run_dir: str | Path, run_id: str, *, reason: str = "watchdog_auto_recover") -> dict[str, Any]:
    """Recover an interrupted or failed recoverable Run for DesktopWatchdog relaunch."""
    obs = read_driver_observation_readonly(run_dir, run_id)
    if obs["lease_held"]:
        return {"status": "blocked", "reason": "driver_lease_held", "run_id": run_id}
    st = obs["status"]
    if st in ("succeeded", "cancelled"):
        return {"status": "terminal", "reason": st, "run_id": run_id}
    if st in ("waiting", "parked_action_required") or obs["open_waits"]:
        return {"status": "blocked", "reason": "open_coordination_wait", "run_id": run_id}
    err = obs.get("error") if isinstance(obs.get("error"), Mapping) else {}
    err_rep = err.get("report") if isinstance(err.get("report"), Mapping) else {}
    err_msg = str(err.get("message") or err.get("type") or "")
    if st == "failed" and (err.get("type") == "BudgetError" or err_rep.get("hard_stop") is True or "quota" in err_msg):
        return {"status": "terminal", "reason": err_msg or "unrecoverable_budget_stop", "run_id": run_id}
    if st == "failed":
        reopen_run(run_dir, run_id, reason=reason)
        return {"status": "reopened", "run_id": run_id}
    if st == "running":
        rec = recover_run(run_dir, run_id, cancel_interrupted_research=False)
        if str(rec.get("status")) in ("waiting", "parked_action_required"):
            return {"status": "blocked", "reason": "open_coordination_wait", "run_id": run_id}
        return {"status": "reopened", "run_id": run_id}
    return {"status": "blocked", "reason": f"unhandled_state:{st}", "run_id": run_id}
