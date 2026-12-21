"""Single Lifecycle Authority coordinating Run cancel, reopen, continue, recover, and read-only driver observation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import ExitStack, closing
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
from typing import Any
from uuid import uuid4

from .atomic_resource import atomic_publish_file
from .model_policy import load_model_config, validate_model_config
from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path
from .sdk_workflows import open_modport_workflow_engine
from .workflow import STAGE_IDS

RESEARCH_INTERRUPTIBLE_ROLES = frozenset({
    "architect", "skill_lookup", "skill_diff",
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
        if os.name == "nt" and birth.isdecimal():
            birth = f"windows:{birth}"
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
    elif run_state in {"waiting", "parked_action_required"} and not driver_alive:
        status, reason = "stopped", "open_coordination_wait"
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
    cols = "run_id, status, revision, reopen_epoch, driver_owner, driver_epoch, error_json, parked_report_json, updated_at"
    with closing(open_sdk_state_readonly(db_path)) as conn:
        row = conn.execute(f"SELECT {cols} FROM wf_runs WHERE run_id = ?", (run_id,)).fetchone() if run_id is not None else conn.execute(f"SELECT {cols} FROM wf_runs ORDER BY created_at DESC LIMIT 1").fetchone()
        if row is None:
            return obs
        resolved_id, status = str(row[0]), str(row[1])
        obs.update(run_id=resolved_id, status=status, revision=int(row[2] or 0), reopen_epoch=int(row[3] or 0),
                   driver_owner=row[4], driver_epoch=int(row[5] or 0), run_updated_at=row[8],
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
    with closing(open_sdk_state_readonly(db_path)) as conn:
        if (eff_id := run_id) is None:
            r = conn.execute("SELECT run_id FROM wf_runs ORDER BY created_at DESC LIMIT 1").fetchone()
            if r is None:
                return ()
            eff_id = str(r[0])
        rows = conn.execute(
            "SELECT ticket_id, settled_rev FROM wf_tickets WHERE run_id = ? AND settled_rev > 0 AND state = 'settled' ORDER BY ticket_id ASC", (eff_id,),
        ).fetchall()
    return tuple((str(r[0]), int(r[1])) for r in rows if int(r[1] or 0) > 0)


_UNSET: Any = object()


def effective_run_budget(header: Mapping[str, Any], run_cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return effective budget limits overlaying mutable continuation budget_policy onto frozen request.budget."""
    req = header.get("request") if isinstance(header.get("request"), Mapping) else {}
    raw_budget = req.get("budget") if isinstance(req.get("budget"), Mapping) else {}
    out: dict[str, Any] = dict(raw_budget)
    for src in (header.get("budget_policy"), (run_cfg or {}).get("budget_policy")):
        if not isinstance(src, Mapping):
            continue
        if src.get("unlimited_budget") is True:
            out["unlimited_budget"] = True
            out["max_seconds"] = None
            out["max_tokens"] = None
            out["max_agent_assignments"] = None
            continue
        if "unlimited_budget" in src:
            out["unlimited_budget"] = bool(src["unlimited_budget"])
        for key in ("max_seconds", "max_tokens", "max_agent_assignments"):
            if key in src:
                out[key] = src[key]
    return out


def read_sql_run_config_readonly(run_dir: str | Path, run_id: str | None = None) -> dict[str, Any]:
    """Read authoritative run configuration solely from state.sqlite3 (wf_runs + wf_effects)."""
    root = Path(run_dir).resolve()
    cfg: dict[str, Any] = {}
    db_path = sdk_state_db_path(root)
    if db_path.is_file():
        with closing(open_sdk_state_readonly(db_path)) as conn:
            q = "SELECT run_id, request_json FROM wf_runs WHERE run_id = ?" if run_id else "SELECT run_id, request_json FROM wf_runs ORDER BY created_at DESC LIMIT 1"
            row = conn.execute(q, (run_id,) if run_id else ()).fetchone()
            if row:
                effs = conn.execute("SELECT value_json FROM wf_effects WHERE run_id = ? AND effect_key LIKE 'modport_run_config:%' ORDER BY effect_key ASC", (str(row[0]),)).fetchall()
                for raw in (row[1], *(r[0] for r in effs)):
                    doc = json.loads(raw) if raw else None
                    if isinstance(doc, Mapping):
                        if type(doc.get("deadline_epoch")) in (int, float) and math.isfinite(doc["deadline_epoch"]):
                            cfg["deadline_epoch"] = float(doc["deadline_epoch"])
                        elif "deadline_epoch" in doc and doc.get("deadline_epoch") is None:
                            cfg["deadline_epoch"] = None
                        for pkey in ("paused_remaining_seconds", "paused_at", "paused_idle_seconds"):
                            val = doc.get(pkey)
                            if type(val) in (int, float) and math.isfinite(val):
                                cfg[pkey] = max(0.0, float(val)) if pkey != "paused_at" else float(val)
                            elif pkey in doc and val is None and pkey != "paused_idle_seconds":
                                cfg[pkey] = None
                        cfg.update({
                            k: dict(doc[k])
                            for k in ("target_runtime_selection", "model_policy", "continuation", "budget_policy")
                            if isinstance(doc.get(k), Mapping)
                        })
    return cfg


def _merge_header_and_sql_run_config(
    header: Mapping[str, Any],
    root: Path,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Build run configuration from a caller-supplied header overlaid with authoritative state.sqlite3 config."""
    cfg: dict[str, Any] = {
        k: dict(header[k])
        for k in ("target_runtime_selection", "model_policy", "budget_policy")
        if isinstance(header.get(k), Mapping)
    }
    if isinstance(header.get("deadline_epoch"), (int, float)) and not isinstance(header.get("deadline_epoch"), bool) and math.isfinite(header["deadline_epoch"]):
        cfg["deadline_epoch"] = float(header["deadline_epoch"])
    elif "deadline_epoch" in header and header.get("deadline_epoch") is None:
        cfg["deadline_epoch"] = None
    for pkey in ("paused_remaining_seconds", "paused_at", "paused_idle_seconds"):
        val = header.get(pkey)
        if type(val) in (int, float) and math.isfinite(val):
            cfg[pkey] = max(0.0, float(val)) if pkey != "paused_at" else float(val)
        elif pkey in header and val is None and pkey != "paused_idle_seconds":
            cfg[pkey] = None
    cfg.update(read_sql_run_config_readonly(root, run_id))
    return cfg


def read_run_config_readonly(run_dir: str | Path, run_id: str | None = None) -> dict[str, Any]:
    """Read frozen/updated target_runtime_selection, model_policy, and budget state from state.sqlite3 or run.json."""
    root = Path(run_dir).resolve()
    return _merge_header_and_sql_run_config(_load_run_header(root), root, run_id)


def compute_time_budget_state(
    run_dir: str | Path,
    run_id: str | None,
    header: Mapping[str, Any],
    *,
    obs: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute active-only time budget state, excluding paused/blocked/waiting idle wall-clock intervals."""
    root = Path(run_dir).resolve()
    eff_now = time.time() if now is None else float(now)
    cfg = _merge_header_and_sql_run_config(header, root, run_id)
    eff_budget = effective_run_budget(header, cfg)
    obs_doc = obs if obs is not None else read_driver_observation_readonly(root, run_id)
    lease_held = bool(obs_doc.get("lease_held"))
    run_status = str(obs_doc.get("status") or "unknown")
    hist = obs_doc.get("driver_history") if isinstance(obs_doc.get("driver_history"), Mapping) else None

    started_raw = header.get("started_at")
    started_at = float(started_raw) if (type(started_raw) in (int, float) and math.isfinite(started_raw)) else None
    paused_idle = float(cfg.get("paused_idle_seconds") or 0.0)
    paused_at_raw = cfg.get("paused_at")
    paused_at = float(paused_at_raw) if (type(paused_at_raw) in (int, float) and math.isfinite(paused_at_raw)) else None

    raw_max_seconds = eff_budget.get("max_seconds")
    dl = cfg["deadline_epoch"] if "deadline_epoch" in cfg else header.get("deadline_epoch")
    unlimited = (
        ("deadline_epoch" in cfg and cfg["deadline_epoch"] is None)
        or (raw_max_seconds is None)
        or ("deadline_epoch" not in cfg and "deadline_epoch" in header and header.get("deadline_epoch") is None)
    )

    paused = False
    remaining_seconds: float | None = None
    exhausted = False
    eff_pause_at: float | None = paused_at
    if unlimited:
        dl_out: float | None = None
    else:
        dl_out = float(dl) if (type(dl) in (int, float) and math.isfinite(dl)) else None
        saved_rem = cfg.get("paused_remaining_seconds")
        if not lease_held and type(saved_rem) in (int, float) and math.isfinite(saved_rem):
            remaining_seconds = max(0.0, float(saved_rem))
            paused = True
            exhausted = remaining_seconds <= 0.0
        elif dl_out is not None:
            hist_rel = hist.get("released_at") if hist else None
            hist_epoch = int(hist.get("reopen_epoch", 0) or 0) if hist else -1
            cur_epoch = int(obs_doc.get("reopen_epoch", 0) or 0)
            if (
                not lease_held
                and run_status in {"parked_action_required", "waiting", "cancelled", "failed"}
                and not is_budget_exhausted_error(obs_doc.get("error"))
                and hist is not None
                and type(hist_rel) in (int, float)
                and math.isfinite(hist_rel)
                and hist_epoch == cur_epoch
                and float(hist_rel) < dl_out
            ):
                remaining_seconds = max(0.0, dl_out - float(hist_rel))
                paused = True
                exhausted = False
                eff_pause_at = float(hist_rel)
            else:
                remaining_seconds = max(0.0, dl_out - eff_now)
                paused = False
                exhausted = eff_now >= dl_out

    ref_end = eff_now
    if not lease_held:
        if eff_pause_at is not None:
            ref_end = eff_pause_at
        elif (
            run_status in {"parked_action_required", "waiting", "cancelled", "failed", "succeeded"}
            and hist is not None
            and type(hist.get("released_at")) in (int, float)
            and math.isfinite(hist["released_at"])
        ):
            ref_end = float(hist["released_at"])
    active_elapsed = max(0.0, ref_end - started_at - paused_idle) if started_at is not None else 0.0
    return {
        "unlimited": unlimited,
        "max_seconds": None if unlimited or raw_max_seconds is None else int(raw_max_seconds),
        "deadline_epoch": dl_out,
        "remaining_seconds": remaining_seconds,
        "paused": paused,
        "paused_at": eff_pause_at,
        "exhausted": exhausted,
        "active_elapsed_seconds": active_elapsed,
    }


def _put_run_config_patch(store: Any, root: Path, run_id: str, patch: Mapping[str, Any]) -> None:
    """Persist mutable run configuration updates to modport_run_config:{epoch:06d} (and run.json if reopened)."""
    epoch = int(store.get_reopen_epoch(run_id) or 0)
    effect_key = f"modport_run_config:{epoch:06d}"
    _, existing = store.get_effect(run_id, effect_key)
    merged = {**(dict(existing) if isinstance(existing, Mapping) else {}), **dict(patch)}
    merged.setdefault("generation", epoch + 1)
    store.put_effect(run_id, effect_key, merged)
    header = _load_run_header(root)
    if header.get("run_id") == run_id and isinstance(header.get("continuation"), Mapping):
        restore_run_config(root, run_id)


def pause_run_time_budget(
    store: Any,
    root: Path,
    run_id: str,
    header: Mapping[str, Any],
    *,
    remaining_seconds: float,
    now: float | None = None,
) -> None:
    """Freeze remaining execution time budget when a Run stops in a non-running state."""
    del header
    ts = time.time() if now is None else float(now)
    rem = max(0.0, float(remaining_seconds))
    _put_run_config_patch(
        store,
        root,
        run_id,
        {"paused_remaining_seconds": rem, "paused_at": ts},
    )


def resume_run_time_budget_on_driver_start(
    store: Any,
    root: Path,
    run_id: str,
    header: Mapping[str, Any],
    *,
    now: float | None = None,
) -> float | None:
    """Materialize a fresh active deadline_epoch from paused_remaining_seconds when a driver resumes."""
    ts = time.time() if now is None else float(now)
    cfg = read_run_config_readonly(root, run_id)
    eff_budget = effective_run_budget(header, cfg)
    if eff_budget.get("max_seconds") is None or ("deadline_epoch" in cfg and cfg["deadline_epoch"] is None):
        return None
    saved_rem = cfg.get("paused_remaining_seconds")
    if type(saved_rem) not in (int, float) or not math.isfinite(saved_rem):
        return float(cfg["deadline_epoch"]) if type(cfg.get("deadline_epoch")) in (int, float) else None
    new_dl = ts + max(0.0, float(saved_rem))
    prev_idle = float(cfg.get("paused_idle_seconds") or 0.0)
    paused_at = cfg.get("paused_at")
    extra_idle = max(0.0, ts - float(paused_at)) if (type(paused_at) in (int, float) and math.isfinite(paused_at)) else 0.0
    _put_run_config_patch(
        store,
        root,
        run_id,
        {
            "deadline_epoch": new_dl,
            "paused_remaining_seconds": None,
            "paused_at": None,
            "paused_idle_seconds": prev_idle + extra_idle,
        },
    )
    return new_dl


def _authoritative_deadline_epoch(root: Path, run_id: str | None, header: Mapping[str, Any]) -> Any:
    cfg = read_run_config_readonly(root, run_id)
    if "deadline_epoch" in cfg:
        return cfg["deadline_epoch"]
    return header.get("deadline_epoch")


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
                if str(result.get("status")) == "cancelled" and reason == "user_cancelled" and (root / "run.json").is_file():
                    header_for_pause = _load_run_header(root)
                    tstate_for_pause = compute_time_budget_state(root, run_id, header_for_pause)
                    if (
                        not tstate_for_pause["unlimited"]
                        and not tstate_for_pause["exhausted"]
                        and not tstate_for_pause["paused"]
                        and tstate_for_pause["remaining_seconds"] is not None
                    ):
                        pause_run_time_budget(
                            eng.store,
                            root,
                            run_id,
                            header_for_pause,
                            remaining_seconds=float(tstate_for_pause["remaining_seconds"]),
                            now=time.time(),
                        )
            finally:
                eng.close()
            if str(result.get("status")) == "cancelled" and reason == "user_cancelled" and (root / "run.json").is_file():
                from .desktop_state import managed_instance_id, managed_state

                header = _load_run_header(root)
                d_state = managed_state(header)
                instance_id = managed_instance_id(header)
                if d_state is not None and instance_id is not None:
                    try:
                        d_state.request_stop(instance_id)
                    except KeyError:
                        pass
                    atomic_publish_file(
                        root / "desktop-watchdog-control.json",
                        json.dumps({"instance": instance_id, "suppressed": True, "reason": "user_cancelled", "at": time.time()}, indent=2, sort_keys=True) + "\n",
                    )
    if wait_quiescent_seconds > 0:
        deadline = time.monotonic() + float(wait_quiescent_seconds)
        while time.monotonic() < deadline and is_driver_lease_held(root):
            time.sleep(0.05)
    return result


def restore_run_config(root: Path, run_id: str) -> None:
    """Rebuild file projections of the current committed generation while holding DriverLease."""
    from .evidence import atomic_json, digest

    header = _load_run_header(root)
    with closing(open_sdk_state_readonly(sdk_state_db_path(root))) as conn:
        row = conn.execute("SELECT reopen_epoch FROM wf_runs WHERE run_id=?", (run_id,)).fetchone()
        if not row or not row[0]:
            return
        record = conn.execute("SELECT value_json FROM wf_effects WHERE run_id=? AND effect_key=?",
                              (run_id, f"modport_run_config:{row[0]:06d}")).fetchone()
    cfg = json.loads(record[0]) if record else {}
    if "continuation" not in cfg:
        return
    if header.get("run_id") != run_id:
        raise ValueError("configuration projection run identity mismatch")
    policy = root / "artifacts" / "model-policy.json"
    if "model_policy" in cfg:
        try:
            projected = json.loads(policy.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            projected = None
        if projected != cfg["model_policy"]:
            atomic_json(policy, cfg["model_policy"])
    if any(header.get(key) != value for key, value in cfg.items()):
        header.update(cfg)
        if "header_sha256" in header:
            header.pop("header_sha256")
            header["header_sha256"] = digest(header)
        _save_run_header(root, header)


def is_budget_exhausted_error(error: Any) -> bool:
    if not isinstance(error, Mapping):
        return False
    if error.get("type") in {"BudgetError", "DeadlineExceeded"} or error.get("error_type") in {"BudgetError", "DeadlineExceeded"}:
        return True
    if str(error.get("code") or "").startswith("budget_"):
        return True
    details = error.get("details")
    if isinstance(details, Mapping):
        if details.get("type") in {"BudgetError", "DeadlineExceeded"} or details.get("error_type") in {"BudgetError", "DeadlineExceeded"}:
            return True
        if str(details.get("code") or "").startswith("budget_"):
            return True
    orig = error.get("original_error")
    if isinstance(orig, Mapping) and is_budget_exhausted_error(orig):
        return True
    return False


def is_hard_stop_error(error: Any) -> bool:
    if not isinstance(error, Mapping):
        return False
    if is_budget_exhausted_error(error):
        return True
    report = error.get("report")
    if isinstance(report, Mapping) and (
        report.get("hard_stop") is True or report.get("provider_failure_kind") == "provider_quota"
    ):
        return True
    msg = str(error.get("message") or error.get("type") or "").lower()
    if "quota" in msg or "budgeterror" in msg:
        return True
    orig = error.get("original_error")
    if isinstance(orig, Mapping) and is_hard_stop_error(orig):
        return True
    return False


def _hard_stop(run: Mapping[str, Any]) -> bool:
    return is_hard_stop_error(run.get("error"))


def decode_crash_tracker(saved: Mapping[str, Any]) -> dict[str, Any]:
    tracker = dict(saved.get("crash_tracker") or {})
    tracker["crashes"] = int(tracker.get("crashes", saved.get("zero_progress_crashes", 0)) or 0)
    return tracker


def breaker_open(tracker: Mapping[str, Any], key: list) -> bool:
    return tracker.get("progress_key") == key and tracker["crashes"] >= 4


def reopen_run(
    run_dir: str | Path, run_id: str, *, reason: str = "reopened",
    start_stage: str | None = None, isolate_test_runtime: bool = False,
    model_config: Mapping[str, Any] | str | Path | None = None,
    budget_overrides: Mapping[str, Any] | None = None, operation_id: str | None = None,
    authorized_deadline_epoch: float | None = None, **extra_kwargs: Any,
) -> dict[str, Any]:
    """Explicit operator authorization to reopen and release coordination waits."""
    return _transition_run(run_dir, run_id, reason=reason, start_stage=start_stage,
                           isolate_test_runtime=isolate_test_runtime, model_config=model_config,
                           budget_overrides=budget_overrides, operation_id=operation_id,
                           authorized_deadline_epoch=authorized_deadline_epoch, options=extra_kwargs)


def _reset_watchdog_state_on_reopen(root: Path, run_id: str, *, reason: str, reopen_epoch: int | None = None) -> None:
    wd_path = root / "desktop-watchdog-state.json"
    if not wd_path.is_file() or wd_path.is_symlink():
        return
    try:
        saved = json.loads(wd_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    if isinstance(saved, Mapping) and saved.get("execution_run_id") == run_id:
        reset_wd = {
            **dict(saved),
            **({"pid": None, "birth": None} if saved.get("state") == "terminal" else {}),
            "zero_progress_crashes": 0,
            "crash_tracker": {},
            "last_driver_restart": None,
            "driver_restart_retry": None,
            "recovery": None,
            "budget_settlement_driver": None,
            **({"reopen_epoch": int(reopen_epoch)} if reopen_epoch is not None else {}),
            "state": "reopened",
            "reason": reason,
            "at": time.time(),
        }
        atomic_publish_file(wd_path, json.dumps(reset_wd, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def _record_reopen_config_and_receipt(
    store: Any,
    root: Path,
    run_id: str,
    header: Mapping[str, Any],
    *,
    epoch: int,
    target_epoch: int | None = None,
    reason: str,
    res: Mapping[str, Any],
    receipt_key: str,
    change: Mapping[str, Any],
    effective_policy: Mapping[str, Any] | None = None,
    authorized_deadline_epoch: float | None = None,
    selection: Mapping[str, Any] | None = None,
    reset_watchdog: bool = True,
    budget_policy: Mapping[str, Any] | None = None,
    exact_deadline_epoch: Any = _UNSET,
    paused_remaining_seconds: Any = _UNSET,
    paused_at: Any = _UNSET,
    paused_idle_seconds: float | None = None,
) -> None:
    _, previous = store.get_effect(run_id, f"modport_run_config:{epoch:06d}")
    effective = {**header, **(previous or {})}
    eff_target_epoch = epoch + 1 if target_epoch is None else int(target_epoch)
    cfg: dict[str, Any] = {
        "generation": eff_target_epoch + 1,
        "continuation": {
            "previous_run_id": run_id,
            "reason": reason,
            "continued_at": time.time(),
            "reset_watchdog": bool(reset_watchdog),
        },
    }
    if effective_policy is not None:
        cfg["model_policy"] = dict(effective_policy)
    elif isinstance(effective.get("model_policy"), Mapping):
        cfg["model_policy"] = dict(effective["model_policy"])
    if exact_deadline_epoch is not _UNSET:
        cfg["deadline_epoch"] = None if exact_deadline_epoch is None else float(exact_deadline_epoch)
    elif "deadline_epoch" in effective:
        eff_dl = effective.get("deadline_epoch")
        if isinstance(eff_dl, (int, float)) and not isinstance(eff_dl, bool):
            cfg["deadline_epoch"] = min(float(eff_dl), float(authorized_deadline_epoch) if authorized_deadline_epoch is not None else float(eff_dl))
        elif authorized_deadline_epoch is not None:
            cfg["deadline_epoch"] = float(authorized_deadline_epoch)
        elif eff_dl is None:
            cfg["deadline_epoch"] = None
    if budget_policy is not None:
        cfg["budget_policy"] = dict(budget_policy)
    elif isinstance(effective.get("budget_policy"), Mapping):
        cfg["budget_policy"] = dict(effective["budget_policy"])
    if paused_remaining_seconds is not _UNSET:
        cfg["paused_remaining_seconds"] = None if paused_remaining_seconds is None else max(0.0, float(paused_remaining_seconds))
    elif "paused_remaining_seconds" in effective:
        cfg["paused_remaining_seconds"] = effective.get("paused_remaining_seconds")
    if paused_at is not _UNSET:
        cfg["paused_at"] = None if paused_at is None else float(paused_at)
    elif "paused_at" in effective:
        cfg["paused_at"] = effective.get("paused_at")
    if paused_idle_seconds is not None:
        cfg["paused_idle_seconds"] = max(0.0, float(paused_idle_seconds))
    elif isinstance(effective.get("paused_idle_seconds"), (int, float)) and not isinstance(effective.get("paused_idle_seconds"), bool):
        cfg["paused_idle_seconds"] = max(0.0, float(effective["paused_idle_seconds"]))
    if selection is not None:
        cfg["target_runtime_selection"] = dict(selection)
    elif isinstance(effective.get("target_runtime_selection"), Mapping):
        cfg["target_runtime_selection"] = dict(effective["target_runtime_selection"])
    store.put_effect(run_id, f"modport_run_config:{eff_target_epoch:06d}", cfg)
    result_metadata = {key: value for key, value in res.items() if key != "request"}
    store.put_effect(run_id, receipt_key, {"change": dict(change), "result": result_metadata})


def _transition_run(
    run_dir: str | Path, run_id: str, *, reason: str = "reopened",
    start_stage: str | None = None, isolate_test_runtime: bool = False,
    model_config: Mapping[str, Any] | str | Path | None = None,
    budget_overrides: Mapping[str, Any] | None = None, operation_id: str | None = None,
    authorized_deadline_epoch: float | None = None, _expected: Mapping[str, Any] | None = None, options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Reopen a parked/waiting/failed Run under fixed continuation -> driver_lease lock order."""
    from .runner import hold_driver_lock_nonblocking
    from .evidence import workspace_lock

    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reopen/continue requires a non-empty reason")
    _reject_unsupported_budget_extensions(budget_overrides, options or {})
    unknown = set(options or {}) - UNSUPPORTED_BUDGET_EXTENSION_KEYS
    if unknown:
        raise ValueError(f"unsupported lifecycle options: {', '.join(sorted(unknown))}")
    eff_stage = None if start_stage == "contract_diagnose" else start_stage
    if eff_stage is not None and eff_stage not in STAGE_IDS:
        raise ValueError(f"unknown start_stage {start_stage!r}")

    root = Path(run_dir).resolve()
    with ExitStack() as stack:
        stack.enter_context(workspace_lock(root / ".locks" / "continuation", blocking=False))
        stack.enter_context(hold_driver_lock_nonblocking(root))
        from .desktop_state import ensure_driver_workspace
        from .runtime_selection import new_runtime_selection, validate_runtime_selection

        header = _load_run_header(root)
        if header.get("run_id") != run_id:
            raise ValueError("Run identity mismatch")
        if authorized_deadline_epoch is not None and (
            type(authorized_deadline_epoch) not in (int, float) or not math.isfinite(authorized_deadline_epoch)
            or authorized_deadline_epoch <= 0
        ):
            raise ValueError("invalid authorized_deadline_epoch")
        if operation_id is not None and (not isinstance(operation_id, str) or not operation_id.strip() or len(operation_id) > 160):
            raise ValueError("invalid reopen operation_id")
        op_id = operation_id or uuid4().hex
        policy = None if model_config is None else (
            validate_model_config(model_config) if isinstance(model_config, Mapping) else load_model_config(model_config))
        current_config = read_run_config_readonly(root, run_id)
        effective_policy = policy or current_config.get("model_policy")
        if effective_policy is not None:
            effective_policy = validate_model_config(effective_policy)
        selection = new_runtime_selection(reason) if isolate_test_runtime else current_config.get("target_runtime_selection")
        if selection is not None:
            selection = validate_runtime_selection(selection)
        reason = reason.strip()
        change = {"reason": reason, "stage": eff_stage, "model_policy": policy, "isolate": isolate_test_runtime,
                  "authorized_deadline_epoch": authorized_deadline_epoch}
        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            store = eng.store
            if store.get_run(run_id)["status"] not in {"succeeded", "cancelled"}:
                ensure_driver_workspace(header)
            with store.run_transaction(run_id, control=True):
                cur = store.get_run(run_id)
                epoch = store.get_reopen_epoch(run_id)
                receipt_key = "reopen-op:" + op_id
                found, receipt = store.get_effect(run_id, receipt_key) if operation_id else (False, None)
                if found:
                    if receipt["change"] != change:
                        raise ValueError("operation_id already used with different reopen parameters")
                    res = {**receipt["result"], "request": cur["request"]}
                else:
                    if _expected is not None and (
                        (cur["status"], epoch, cur["revision"]) !=
                        (_expected["status"], _expected["reopen_epoch"], _expected["revision"])
                        or store.list_open_waits(run_id) or _hard_stop(cur)
                    ):
                        return {"status": "blocked", "run_id": run_id, "reason": "recovery_guard_changed"}
                    if cur["status"] in ("cancelled", "succeeded"):
                        raise ValueError(f"{cur['status']} workflow run cannot be reopened")
                    if _expected is not None and cur["status"] == "running":
                        for ticket in store.list_tickets(run_id):
                            if ticket["state"] in ("running", "supervising"):
                                store.set_ticket_state(run_id, ticket["ticket_id"], "pending", expected_rev=ticket["current_rev"])
                        return cur
                    if _expected is None:
                        if eff_stage is None:
                            release_waits_arg: Any = True
                        else:
                            from dispatcher_sdk.core.machines import TicketLineageMachine

                            rows = {t["ticket_id"]: t for t in store.list_tickets(run_id)}
                            related: set[str] = set()
                            for tid, row in rows.items():
                                disp = f"{row['role']}[{row['instance_key']}]" if row.get("instance_key") is not None else ""
                                if eff_stage in (tid, row["role"], disp):
                                    related.update(TicketLineageMachine.compute_rework_invalidation(rows, tid).keys())
                                    if row.get("kind") == "subworkflow":
                                        prefix = f"{tid}/"
                                        for c_tid, c_row in rows.items():
                                            c_scope = str(c_row.get("scope_path") or "")
                                            if c_scope == tid or c_scope.startswith(prefix):
                                                related.add(c_tid)
                            other_waiting_tickets = [
                                tid
                                for tid, row in rows.items()
                                if tid not in related and row["state"] == "waiting"
                            ]
                            if other_waiting_tickets:
                                release_waits_arg = None
                            else:
                                open_wait_keys = [str(w["wait_key"]) for w in store.list_open_waits(run_id)]
                                release_waits_arg = [
                                    wk
                                    for wk in open_wait_keys
                                    if not (
                                        wk.startswith("research_cancelled:")
                                        and wk.split(":", 1)[1] not in related
                                    )
                                ]
                        res = eng.reopen_run(
                            run_id,
                            reason=reason,
                            reset_stage=eff_stage,
                            release_waits=release_waits_arg,
                            allow_cancelled=False,
                        )
                    else:
                        res = eng.recover_failed_run(run_id, reason=reason, expected_epoch=epoch, expected_revision=cur["revision"])
                        if res["status"] == "blocked":
                            return res
                    _record_reopen_config_and_receipt(
                        store, root, run_id, header,
                        epoch=epoch, reason=reason, res=res,
                        receipt_key=receipt_key, change=change,
                        effective_policy=effective_policy,
                        authorized_deadline_epoch=authorized_deadline_epoch,
                        selection=selection,
                        reset_watchdog=(_expected is None),
                    )
                new_reopen_epoch = store.get_reopen_epoch(run_id)
            restore_run_config(root, run_id)
            if _expected is None:
                _reset_watchdog_state_on_reopen(root, run_id, reason=reason, reopen_epoch=new_reopen_epoch)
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
            for observed in eng.store.list_tickets(run_id):
                store = eng.store
                tid, rev = observed["ticket_id"], observed["current_rev"]
                with store.run_transaction(run_id, control=True):
                    row = store.get_ticket(run_id, tid)
                    if store.get_run(run_id)["status"] in {"succeeded", "cancelled"} or row["current_rev"] != rev:
                        continue
                    reason = {"type": "InterruptedResearchCancelled", "message": "cancelled on recover"}
                    legacy = row["state"] == "cancelled" and row.get("error") == reason
                    if row["state"] not in {"running", "supervising"} and not legacy:
                        continue
                    if (cancel_interrupted_research or legacy) and row["role"] in RESEARCH_INTERRUPTIBLE_ROLES:
                        key = f"research_cancelled:{tid}"
                        wait = store.get_wait(run_id, key)
                        if legacy and wait and (wait["payload"] or {}).get("rev", rev) == rev:
                            continue
                        identity = {"run_id": run_id, "ticket_id": tid, "rev": rev, "wait_id": uuid4().hex}
                        store.set_ticket_state(run_id, tid, "cancelled", expected_rev=rev, error=reason)
                        store.open_wait(run_id, key, payload={**identity, "role": row["role"]})
                        store.record_trace(run_id, "interrupted_research_cancelled", ticket_id=tid, rev=rev,
                                           payload={**identity, "role": row["role"]})
                        cancelled_tids.append(tid)
                    elif not legacy:
                        store.set_ticket_state(run_id, tid, "pending", expected_rev=rev)
                        requeued_tids.append(tid)
            return {
                "run_id": run_id, "status": eng.store.get_run(run_id)["status"],
                "cancelled_research_tickets": cancelled_tids, "requeued_tickets": requeued_tids,
            }
        finally:
            eng.close()


def import_research(
    run_dir: str | Path, run_id: str, *, ticket_id: str | None,
    data: Mapping[str, Any], artifacts: Mapping[str, tuple[bytes | str, str]] | None = None,
    rev: int | None = None, wait_id: str | None = None, submission: Mapping[str, Any] | None = None,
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
            if ticket_id is None:
                evidence = [e for e in eng.store.trace_events(run_id) if e["event_type"] == "interrupted_research_cancelled"]
                if len(evidence) != 1:
                    raise ValueError("legacy research import requires a uniquely recorded ticket and revision")
                ticket_id = evidence[0]["ticket_id"]
            trow = eng.store.get_ticket(run_id, ticket_id)
            if trow is None:
                raise KeyError(f"unknown research ticket {ticket_id!r}")
            role_name = str(trow["role"])
            if role_name not in RESEARCH_INTERRUPTIBLE_ROLES:
                raise ValueError(f"ticket {ticket_id!r} ({role_name}) is not an importable research stage")
            c_obj = ALL_WORKFLOW_ROLES.get(role_name)
            if c_obj is not None and hasattr(c_obj, "for_instance"):
                c_obj = c_obj.for_instance(trow.get("instance_key"))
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
            store = eng.store
            key = f"research_cancelled:{ticket_id}"
            with store.run_transaction(run_id, control=True):
                trow = store.get_ticket(run_id, ticket_id)
                gate = store.get_wait(run_id, key)
                terminal = store.get_run(run_id)["status"] in {"cancelled", "succeeded"}
                if not gate or (terminal and gate["state"] != "released"):
                    raise ValueError("research import has no authorized wait")
                identity = dict(gate["payload"] or {})
                if (rev is None) != (wait_id is None):
                    raise ValueError("research import requires rev and wait_id together")
                if rev is None or "rev" not in identity:
                    events = [e for e in store.trace_events(run_id) if e["ticket_id"] == ticket_id
                              and e["event_type"] == "interrupted_research_cancelled"]
                    if len(events) != 1 or events[0]["rev"] != trow["current_rev"]:
                        raise ValueError("legacy research import cannot identify a unique revision")
                    identity.setdefault("rev", events[0]["rev"])
                    identity.setdefault("wait_id", f"legacy:{key}:{events[0]['seq']}")
                    identity.setdefault("run_id", run_id)
                    identity.setdefault("ticket_id", ticket_id)
                    if rev is None:
                        rev, wait_id = identity["rev"], identity["wait_id"]
                if (type(rev) is not int or not isinstance(wait_id, str) or not wait_id or
                        (identity.get("run_id"), identity.get("ticket_id"), identity.get("rev"), identity.get("wait_id"))
                        != (run_id, ticket_id, rev, wait_id) or rev != trow["current_rev"]):
                    raise ValueError("stale research import identity")
                previous = store.get_snapshot(run_id, ticket_id, rev)
                if previous is None:
                    if gate["state"] != "open" or trow["state"] != "cancelled":
                        raise ValueError("research wait is no longer open")
                    store.settle_ticket(run_id=run_id, ticket_id=ticket_id, rev=rev, role=role_name,
                                        instance_key=trow["instance_key"], input_digest=trow["input_digest"],
                                        input_lineage=trow["input_lineage"], data=norm_data, artifacts=sealed,
                                        git_commit=None, session_id=None, invocation_id=f"research-import:{wait_id}",
                                        waived=True, allow_cancelled_ticket=True)
                elif (trow["state"] != "settled" or trow["settled_rev"] != rev or
                      previous["rev"] != rev or not previous["waived"] or
                      previous["input_lineage"] != trow["input_lineage"] or
                      json.dumps([previous["data"], previous["artifacts"]], sort_keys=True) !=
                      json.dumps([norm_data, sealed], sort_keys=True)):
                    raise ValueError("conflicting research import")
                receipt = {**identity, "imported": True}
                if gate["state"] == "open":
                    if not eng.release_wait(run_id, key, payload=receipt):
                        raise ValueError("research wait changed")
                elif not identity.get("imported"):
                    raise ValueError("research wait was released by another operation")
            if submission is not None:
                from .evidence import atomic_json
                atomic_json(root / "artifacts" / "imported-research.json", {**submission, **receipt})
            return receipt
        finally:
            eng.close()


def settle_watchdog_terminal_run(
    run_dir: str | Path,
    run_id: str,
    *,
    error: Mapping[str, Any],
) -> dict[str, Any]:
    """Atomically settle an abandoned non-terminal Run to failed under continuation + driver locks."""
    from .desktop_state import publish_snapshot_safely
    from .evidence import workspace_lock
    from .native_projection import read_run_snapshot_readonly
    from .runner import DriverLeaseBusyError, hold_driver_lock_nonblocking

    root = Path(run_dir).resolve()
    if not (root / ".modport" / "sdk" / "state.sqlite3").is_file():
        return {"settled": True, "status": "absent"}
    err_doc = dict(error)
    try:
        with workspace_lock(root / ".locks" / "continuation", blocking=False), hold_driver_lock_nonblocking(root):
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                try:
                    cur = eng.store.get_run(run_id)
                except KeyError:
                    return {"settled": True, "status": "absent"}
                cur_st = str(cur["status"] or "")
                if cur_st not in TERMINAL_STATES:
                    with eng.store.run_transaction(run_id, control=True):
                        cur = eng.store.get_run(run_id)
                        cur_st = str(cur["status"] or "")
                        if cur_st not in TERMINAL_STATES:
                            eng.store.update_run_status(
                                run_id,
                                "failed",
                                error=err_doc,
                                allowed_from=("running", "waiting", "parked_action_required"),
                            )
                            for ticket in eng.store.list_tickets(run_id):
                                if ticket["state"] in ("running", "supervising"):
                                    eng.store.set_ticket_state(
                                        run_id,
                                        ticket["ticket_id"],
                                        "failed",
                                        error=err_doc,
                                        expected_rev=ticket["current_rev"],
                                    )
                            cur_st = str(eng.store.get_run(run_id)["status"] or "failed")
            finally:
                eng.close()
            if (root / "run.json").is_file():
                header = _load_run_header(root)
                snap = read_run_snapshot_readonly(root, run_id)
                publish_snapshot_safely(header, snap, force=True)
            return {"settled": True, "status": cur_st}
    except (BlockingIOError, DriverLeaseBusyError):
        return {"settled": False, "reason": "lock_busy"}


def watchdog_recover(run_dir: str | Path, run_id: str, *, reason: str = "watchdog_auto_recover") -> dict[str, Any]:
    """Recover an interrupted or failed recoverable Run for DesktopWatchdog relaunch."""
    from .runner import DriverLeaseBusyError

    obs = read_driver_observation_readonly(run_dir, run_id)
    if obs["lease_held"]:
        return {"status": "blocked", "reason": "driver_lease_held", "run_id": run_id}
    st = obs["status"]
    if st in ("succeeded", "cancelled"):
        return {"status": "terminal", "reason": st, "run_id": run_id}
    if st in ("waiting", "parked_action_required") or obs["open_waits"]:
        return {"status": "blocked", "reason": "open_coordination_wait", "run_id": run_id}
    err = obs.get("error") if isinstance(obs.get("error"), Mapping) else {}
    err_msg = str(err.get("message") or err.get("error_type") or err.get("type") or "")
    if st == "failed" and is_hard_stop_error(err):
        return {"status": "terminal", "reason": err_msg or "unrecoverable_budget_stop", "run_id": run_id}
    if st in {"failed", "running"}:
        try:
            result = _transition_run(run_dir, run_id, reason=reason, _expected=obs)
        except (BlockingIOError, DriverLeaseBusyError):
            return {"status": "blocked", "reason": "recovery_lock_busy", "run_id": run_id}
        return result if result["status"] == "blocked" else {"status": "reopened", "run_id": run_id}
    return {"status": "blocked", "reason": f"unhandled_state:{st}", "run_id": run_id}


_RESETTABLE_GATE_ROLES = frozenset({
    "target_integrate_build", "target_verify", "compile_inventory", "plan_lock",
})


def _ticket_display(row: Mapping[str, Any]) -> str:
    role = str(row.get("role") or "")
    ikey = row.get("instance_key")
    return f"{role}[{ikey}]" if ikey else role


def _read_bounded_control_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        raw = path.read_bytes()
        if len(raw) > 65536:
            return None
        doc = json.loads(raw.decode("utf-8"))
        return doc if isinstance(doc, dict) else None
    except Exception:
        return None


def _resolve_recommendation_from_records(
    *,
    sdk_status: str,
    lease_held: bool,
    open_waits: Sequence[str],
    obs_error: Mapping[str, Any] | None,
    parked_report: Mapping[str, Any] | None,
    tickets_in_order: Sequence[Mapping[str, Any]],
    decisions_newest_first: Sequence[Mapping[str, Any]],
    wd_state: Mapping[str, Any] | None,
    ctrl_state: Mapping[str, Any] | None,
    deadline_exhausted: bool,
    token_exhausted: bool,
    open_wait_records: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    tickets_by_id = {str(t["ticket_id"]): t for t in tickets_in_order}

    def _is_active_reworkable(t: Mapping[str, Any]) -> bool:
        if not bool(t.get("reworkable")) or t.get("state") == "invalidated":
            return False
        return True

    def _is_selectable_target(t: Mapping[str, Any]) -> bool:
        if t.get("state") == "invalidated":
            return False
        if str(t.get("kind") or "") == "subworkflow":
            return False
        if str(t.get("role") or "") == "supervisor":
            return False
        return True

    def _is_selectable_tid(tid: str) -> bool:
        row = tickets_by_id.get(tid)
        if row is None or not _is_selectable_target(row):
            return False
        return True

    def _valid_tids(raw_ids: Any) -> list[str]:
        out: list[str] = []
        if isinstance(raw_ids, (list, tuple)):
            for item in raw_ids:
                s = str(item or "")
                if s and _is_selectable_tid(s) and s not in out:
                    out.append(s)
        elif isinstance(raw_ids, str) and raw_ids and _is_selectable_tid(raw_ids):
            out.append(raw_ids)
        return out

    reworkable_targets = [t for t in tickets_in_order if _is_active_reworkable(t)]
    selectable_targets = [t for t in tickets_in_order if _is_selectable_target(t)]
    available_targets = [
        {
            "ticket_id": str(t["ticket_id"]),
            "role": str(t.get("role") or ""),
            "instance_key": t.get("instance_key"),
            "display": _ticket_display(t),
            "reworkable": bool(t.get("reworkable")),
            "state": str(t.get("state") or "unknown"),
        }
        for t in selectable_targets[:128]
    ]

    user_cancelled = sdk_status == "cancelled" or bool(
        ctrl_state and ctrl_state.get("suppressed") is True and ctrl_state.get("reason") == "user_cancelled"
    )
    superseded = bool(
        ctrl_state and ctrl_state.get("suppressed") is True and str(ctrl_state.get("reason") or "").startswith("superseded")
    )
    hard_budget_stop = _hard_stop({"error": obs_error}) or deadline_exhausted or token_exhausted
    has_research_wait = any(str(w).startswith("research_cancelled:") for w in open_waits)

    disabled_reason: str | None = None
    can_unblock = False
    if superseded:
        block_kind = "terminal"
        disabled_reason = "superseded"
    elif hard_budget_stop:
        block_kind = "budget_exhausted"
        disabled_reason = "budget_or_quota_exhausted"
    elif has_research_wait:
        block_kind = "research_import_required"
        disabled_reason = "research_import_required"
    elif user_cancelled:
        can_unblock = True
        block_kind = "user_cancelled"
    elif sdk_status == "succeeded":
        if available_targets:
            can_unblock = True
            block_kind = "post_delivery_rework"
        else:
            block_kind = "terminal"
            disabled_reason = "succeeded"
    elif sdk_status == "running" and lease_held and not open_waits:
        block_kind = "active"
        disabled_reason = "driver_active"
    elif sdk_status in {"parked_action_required", "waiting", "failed", "running"}:
        can_unblock = True
        if sdk_status == "failed":
            block_kind = "failed"
        elif sdk_status == "running" and not open_waits:
            block_kind = (
                "watchdog_breaker"
                if (wd_state or {}).get("reason") == "zero_progress_crash_circuit_breaker"
                else "driver_interrupted"
            )
        else:
            block_kind = "parked_escalated"
    else:
        block_kind = "unavailable"
        disabled_reason = "unknown_status"

    unapplied = next(
        (d for d in decisions_newest_first if not d.get("applied") and d.get("action") in ("rework", "retry")),
        None,
    )
    if can_unblock and unapplied is not None and block_kind == "parked_escalated":
        block_kind = "converge_breaker"

    parked = parked_report if isinstance(parked_report, Mapping) else {}
    err = obs_error if isinstance(obs_error, Mapping) else {}
    open_wait_set = {str(w) for w in open_waits if w}
    active_wait_decision = next(
        (
            d for d in decisions_newest_first
            if d.get("action") == "wait"
            and (
                (open_wait_set and str(d.get("wait_key") or "") in open_wait_set)
                or (not open_wait_set and sdk_status == "waiting")
            )
        ),
        None,
    )
    wait_payloads: list[Mapping[str, Any]] = []
    for wrec in open_wait_records:
        if not isinstance(wrec, Mapping):
            continue
        pdoc = wrec.get("payload")
        if isinstance(pdoc, str) and pdoc:
            try:
                pdoc = json.loads(pdoc)
            except ValueError:
                pdoc = None
        if not isinstance(pdoc, Mapping):
            raw_p = wrec.get("payload_json")
            if isinstance(raw_p, str) and raw_p:
                try:
                    pdoc = json.loads(raw_p)
                except ValueError:
                    pdoc = None
            elif isinstance(raw_p, Mapping):
                pdoc = raw_p
        if isinstance(pdoc, Mapping):
            wait_payloads.append(pdoc)
    for t in tickets_in_order:
        if t.get("state") == "waiting" and isinstance(t.get("error"), Mapping):
            wait_payloads.append(t["error"])

    rec_tids: list[str] = []
    rec_instructions: str | None = None
    if unapplied is not None:
        data_doc = unapplied.get("data") if isinstance(unapplied.get("data"), Mapping) else {}
        rec_tids = _valid_tids(data_doc.get("target_ticket_ids")) or _valid_tids(unapplied.get("target_ticket_id"))
        inst = unapplied.get("instructions") or unapplied.get("reason")
        if isinstance(inst, str) and inst.strip():
            rec_instructions = inst.strip()
    if not rec_tids and parked:
        rec_tids = _valid_tids(parked.get("target_ticket_ids")) or _valid_tids(parked.get("target_ticket_id"))
    if not rec_tids and parked:
        parked_tid = parked.get("ticket_id")
        if isinstance(parked_tid, str) and parked_tid in tickets_by_id:
            pt_row = tickets_by_id[parked_tid]
            if bool(pt_row.get("reworkable")):
                rec_tids = [parked_tid]
            else:
                loop_key = pt_row.get("owner_loop_key")
                applied_rework = next(
                    (
                        d for d in decisions_newest_first
                        if d.get("applied") and d.get("action") == "rework"
                        and (loop_key is None or d.get("loop_key") == loop_key)
                    ),
                    None,
                )
                if applied_rework is not None:
                    ddata = applied_rework.get("data") if isinstance(applied_rework.get("data"), Mapping) else {}
                    cands = _valid_tids(ddata.get("target_ticket_ids")) or _valid_tids(applied_rework.get("target_ticket_id"))
                    rec_tids = [tid for tid in cands if _is_active_reworkable(tickets_by_id[tid])]
                if not rec_tids:
                    integrate_row = next(
                        (
                            t for t in reworkable_targets
                            if t.get("role") == "coder" and t.get("instance_key") == "__integrate__"
                        ),
                        None,
                    )
                    if integrate_row is not None:
                        rec_tids = [str(integrate_row["ticket_id"])]
                    else:
                        loop_coders = [
                            t for t in reworkable_targets
                            if t.get("role") == "coder" and (loop_key is None or t.get("owner_loop_key") == loop_key)
                        ]
                        if len(loop_coders) == 1:
                            rec_tids = [str(loop_coders[0]["ticket_id"])]
                        else:
                            rec_tids = [parked_tid]
    if not rec_tids and active_wait_decision is not None:
        wdata = active_wait_decision.get("data") if isinstance(active_wait_decision.get("data"), Mapping) else {}
        rec_tids = _valid_tids(wdata.get("target_ticket_ids")) or _valid_tids(active_wait_decision.get("target_ticket_id"))
    if not rec_tids and sdk_status == "failed":
        err_tid = err.get("ticket_id")
        if isinstance(err_tid, str) and err_tid in tickets_by_id and _is_selectable_target(tickets_by_id[err_tid]):
            rec_tids = [err_tid]
    if not rec_tids and sdk_status == "succeeded" and available_targets:
        integrate_row = next(
            (
                t for t in reworkable_targets
                if t.get("role") == "coder" and t.get("instance_key") == "__integrate__"
            ),
            None,
        )
        if integrate_row is not None:
            rec_tids = [str(integrate_row["ticket_id"])]
        else:
            coder_rows = [t for t in reworkable_targets if t.get("role") == "coder"]
            if coder_rows:
                rec_tids = [str(coder_rows[-1]["ticket_id"])]
            elif reworkable_targets:
                rec_tids = [str(reworkable_targets[0]["ticket_id"])]
            else:
                rec_tids = [str(available_targets[0]["ticket_id"])]

    wait_inst = next(
        (str(wp.get("instructions")).strip() for wp in wait_payloads if isinstance(wp.get("instructions"), str) and str(wp.get("instructions")).strip()),
        None,
    )
    wait_reason = next(
        (str(wp.get("reason")).strip() for wp in wait_payloads if isinstance(wp.get("reason"), str) and str(wp.get("reason")).strip()),
        None,
    )

    if rec_instructions is None and sdk_status not in {"succeeded", "cancelled"} and not user_cancelled:
        for candidate in (
            parked.get("instructions"),
            (parked.get("senior_escalation_audit") or {}).get("auditor_reason") if isinstance(parked.get("senior_escalation_audit"), Mapping) else None,
            (active_wait_decision or {}).get("instructions") if active_wait_decision else None,
            wait_inst,
            parked.get("reason"),
            (active_wait_decision or {}).get("reason") if active_wait_decision else None,
            wait_reason,
        ):
            if isinstance(candidate, str) and candidate.strip():
                rec_instructions = candidate.strip()
                break

    orig_err = err.get("original_error") if isinstance(err.get("original_error"), Mapping) else {}
    orig_msg = str(orig_err.get("message") or "").strip()
    top_err_msg = str(err.get("message") or "").strip()
    combined_err_msg = (
        f"{orig_msg} (Supervisor: {top_err_msg})"
        if orig_msg and top_err_msg and orig_msg not in top_err_msg
        else (orig_msg or top_err_msg or None)
    )

    block_reason: str | None = None
    for candidate in (
        (unapplied or {}).get("reason") if unapplied else None,
        parked.get("reason"),
        (active_wait_decision or {}).get("reason") if active_wait_decision else None,
        wait_reason,
        combined_err_msg,
        (wd_state or {}).get("reason"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            block_reason = candidate.strip()
            break

    rec_displays = [_ticket_display(tickets_by_id[tid]) for tid in rec_tids if tid in tickets_by_id]
    can_extend_budget = bool(
        not superseded
        and not has_research_wait
        and not (sdk_status == "running" and lease_held and not open_waits)
    )
    return {
        "can_unblock": can_unblock,
        "can_extend_budget": can_extend_budget,
        "time_exhausted": bool(deadline_exhausted),
        "token_exhausted": bool(token_exhausted),
        "block_kind": block_kind,
        "block_reason": block_reason,
        "disabled_reason": disabled_reason,
        "recommended_targets": rec_tids,
        "recommended_displays": rec_displays,
        "recommended_instructions": rec_instructions,
        "available_targets": available_targets,
    }


def inspect_rework_recommendation_readonly(run_dir: str | Path, run_id: str | None = None) -> dict[str, Any]:
    """Read-only inspection of current block classification, recommended rework targets, and instructions."""
    root = Path(run_dir).resolve()
    db_path = sdk_state_db_path(root)
    if not db_path.is_file() or db_path.is_symlink():
        return {
            "can_unblock": False,
            "can_extend_budget": False,
            "time_exhausted": False,
            "token_exhausted": False,
            "block_kind": "unavailable",
            "block_reason": None,
            "disabled_reason": "storage_unavailable",
            "recommended_targets": [],
            "recommended_displays": [],
            "recommended_instructions": None,
            "available_targets": [],
        }

    obs = read_driver_observation_readonly(root, run_id)
    resolved_id = obs.get("run_id") or run_id
    if not isinstance(resolved_id, str) or not resolved_id:
        return {
            "can_unblock": False,
            "can_extend_budget": False,
            "time_exhausted": False,
            "token_exhausted": False,
            "block_kind": "unavailable",
            "block_reason": None,
            "disabled_reason": "storage_unavailable",
            "recommended_targets": [],
            "recommended_displays": [],
            "recommended_instructions": None,
            "available_targets": [],
        }

    header = _load_run_header(root)
    ctrl_state = _read_bounded_control_json(root / "desktop-watchdog-control.json")
    wd_state = _read_bounded_control_json(root / "desktop-watchdog-state.json")
    from .desktop_state import read_sdk_token_budget_readonly

    tstate = compute_time_budget_state(root, resolved_id, header, obs=obs)
    deadline_exhausted = bool(tstate["exhausted"])
    token_exhausted = bool(read_sdk_token_budget_readonly(root, resolved_id).get("exhausted"))

    tickets_in_order: list[dict[str, Any]] = []
    decisions_newest_first: list[dict[str, Any]] = []
    open_wait_records: list[dict[str, Any]] = []
    with closing(open_sdk_state_readonly(db_path)) as conn:
        trows = conn.execute(
            "SELECT ticket_id, role, instance_key, kind, reworkable, state, current_rev, settled_rev, owner_loop_key, error_json "
            "FROM wf_tickets WHERE run_id = ? ORDER BY rowid ASC",
            (resolved_id,),
        ).fetchall()
        for r in trows:
            terr = None
            if isinstance(r[9], str) and r[9]:
                try:
                    parsed_err = json.loads(r[9])
                    terr = parsed_err if isinstance(parsed_err, Mapping) else None
                except ValueError:
                    terr = None
            elif isinstance(r[9], Mapping):
                terr = r[9]
            tickets_in_order.append({
                "ticket_id": str(r[0]),
                "role": str(r[1]),
                "instance_key": r[2],
                "kind": str(r[3]),
                "reworkable": bool(r[4]),
                "state": str(r[5]),
                "current_rev": int(r[6] or 0),
                "settled_rev": int(r[7] or 0),
                "owner_loop_key": r[8],
                "error": terr,
            })
        drows = conn.execute(
            "SELECT decision_key, reviewer_ticket_id, action, target_ticket_id, instructions, reason, "
            "data_json, report_json, loop_key, round_num, applied, wait_key "
            "FROM wf_decisions WHERE run_id = ? ORDER BY rowid DESC LIMIT 12",
            (resolved_id,),
        ).fetchall()
        for r in drows:
            decisions_newest_first.append({
                "decision_key": str(r[0]),
                "reviewer_ticket_id": str(r[1]),
                "action": str(r[2]),
                "target_ticket_id": r[3],
                "instructions": r[4],
                "reason": r[5],
                "data": json.loads(r[6]) if isinstance(r[6], str) and r[6] else (r[6] if isinstance(r[6], Mapping) else None),
                "report": json.loads(r[7]) if isinstance(r[7], str) and r[7] else (r[7] if isinstance(r[7], Mapping) else None),
                "loop_key": r[8],
                "round_num": r[9],
                "applied": bool(r[10]),
                "wait_key": r[11],
            })
        wrows = conn.execute(
            "SELECT wait_key, payload_json FROM wf_waits WHERE run_id = ? AND state = 'open' ORDER BY rowid DESC",
            (resolved_id,),
        ).fetchall()
        for r in wrows:
            open_wait_records.append({
                "wait_key": str(r[0] or ""),
                "payload_json": r[1],
            })

    return _resolve_recommendation_from_records(
        sdk_status=str(obs.get("status") or "unknown"),
        lease_held=bool(obs.get("lease_held")),
        open_waits=list(obs.get("open_waits") or ()),
        obs_error=obs.get("error") if isinstance(obs.get("error"), Mapping) else None,
        parked_report=obs.get("parked_report") if isinstance(obs.get("parked_report"), Mapping) else None,
        tickets_in_order=tickets_in_order,
        decisions_newest_first=decisions_newest_first,
        wd_state=wd_state,
        ctrl_state=ctrl_state,
        deadline_exhausted=deadline_exhausted,
        token_exhausted=token_exhausted,
        open_wait_records=open_wait_records,
    )


def _resolve_requested_targets(
    requested: Sequence[str],
    tickets_in_order: Sequence[Mapping[str, Any]],
) -> list[str]:
    by_id = {str(t["ticket_id"]): t for t in tickets_in_order}
    resolved: list[str] = []
    for raw in requested:
        item = str(raw).strip()
        if not item:
            raise ValueError("target_ticket_ids cannot contain empty entries")
        if item in by_id:
            tid = item
        else:
            all_matches = [
                t for t in tickets_in_order
                if _ticket_display(t) == item or (t.get("role") == item)
            ]
            if not all_matches:
                raise ValueError(f"unknown target ticket {item!r}")
            active_matches = [str(t["ticket_id"]) for t in all_matches if t.get("state") != "invalidated"]
            matches = active_matches if active_matches else [str(t["ticket_id"]) for t in all_matches]
            if len(matches) > 1:
                raise ValueError(f"ambiguous target selector {item!r}")
            tid = matches[0]
        t_row = by_id[tid]
        if t_row.get("state") == "invalidated":
            disp = _ticket_display(t_row)
            raise ValueError(f"{disp} 在当前轮次未激活（invalidated），请选择有效的活跃任务或重置阶段")
        if tid not in resolved:
            resolved.append(tid)
    return resolved


def submit_rework_or_unblock(
    run_dir: str | Path,
    run_id: str,
    *,
    target_ticket_ids: Sequence[str] | None = None,
    instructions: str | None = None,
    reason: str | None = None,
    resume_only: bool = False,
    model_config: Mapping[str, Any] | str | Path | None = None,
    operation_id: str | None = None,
    additional_seconds: int | None = None,
    additional_tokens: int | None = None,
    additional_agent_assignments: int | None = None,
    unlimited_budget: bool | None = None,
) -> dict[str, Any]:
    """Atomically reopen a blocked/parked/interrupted Run, optionally extending budget or dispatching rework."""
    from dispatcher_sdk import BudgetSpec
    from dispatcher_sdk.workflows import Decision
    from dispatcher_sdk.workflows.convergence import apply_unified_decision
    from .desktop_state import ensure_driver_workspace, read_sdk_token_budget_readonly
    from .evidence import workspace_lock
    from .runner import DriverLeaseBusyError, hold_driver_lock_nonblocking
    from .storage_budget import check_storage_budget

    if type(resume_only) is not bool:
        raise ValueError("resume_only must be a boolean")
    if unlimited_budget is not None and type(unlimited_budget) is not bool:
        raise ValueError("unlimited_budget must be a boolean")
    if additional_seconds is not None and (
        type(additional_seconds) is not int or not 0 <= additional_seconds <= 31_536_000
    ):
        raise ValueError("additional_seconds must be an integer between 0 and 31536000")
    if additional_tokens is not None and (
        type(additional_tokens) is not int or not 0 <= additional_tokens <= 100_000_000_000
    ):
        raise ValueError("additional_tokens must be an integer between 0 and 100000000000")
    if additional_agent_assignments is not None and (
        type(additional_agent_assignments) is not int or not 0 <= additional_agent_assignments <= 1_000_000
    ):
        raise ValueError("additional_agent_assignments must be an integer between 0 and 1000000")
    if instructions is not None and (not isinstance(instructions, str) or len(instructions) > 8000):
        raise ValueError("instructions must be a string of at most 8000 characters")
    if target_ticket_ids is not None:
        if isinstance(target_ticket_ids, (str, bytes)) or not isinstance(target_ticket_ids, Sequence):
            raise ValueError("target_ticket_ids must be a list of strings")
        if not 1 <= len(target_ticket_ids) <= 16 or any(not isinstance(t, str) or not t.strip() or len(t) > 256 for t in target_ticket_ids):
            raise ValueError("target_ticket_ids must contain 1–16 non-empty strings")
    if operation_id is not None and (not isinstance(operation_id, str) or not operation_id.strip() or len(operation_id) > 160):
        raise ValueError("invalid rework operation_id")

    eff_reason = (reason or "operator rework").strip()
    if not eff_reason:
        eff_reason = "operator rework"
    root = Path(run_dir).resolve()
    op_id = operation_id or uuid4().hex
    has_any_budget_extension = bool(
        unlimited_budget is True
        or (additional_seconds or 0) > 0
        or (additional_tokens or 0) > 0
        or (additional_agent_assignments or 0) > 0
    )
    budget_ext_sig = (
        {
            **({"additional_seconds": additional_seconds} if additional_seconds is not None else {}),
            **({"additional_tokens": additional_tokens} if additional_tokens is not None else {}),
            **({"additional_agent_assignments": additional_agent_assignments} if additional_agent_assignments is not None else {}),
            **({"unlimited_budget": unlimited_budget} if unlimited_budget is not None else {}),
        }
        if any(v is not None for v in (additional_seconds, additional_tokens, additional_agent_assignments, unlimited_budget))
        else None
    )

    try:
        stack = ExitStack()
        stack.enter_context(workspace_lock(root / ".locks" / "continuation", blocking=False))
        stack.enter_context(hold_driver_lock_nonblocking(root))
    except (BlockingIOError, DriverLeaseBusyError) as exc:
        stack.close()
        raise ValueError("当前驱动正在运行或正在执行另一项恢复操作，请等待其停止后重试") from exc
    except BaseException:
        stack.close()
        raise

    with stack:
        header = _load_run_header(root)
        if header.get("run_id") != run_id:
            raise ValueError("Run identity mismatch")
        ctrl_state = _read_bounded_control_json(root / "desktop-watchdog-control.json")
        if ctrl_state and ctrl_state.get("suppressed") is True and str(ctrl_state.get("reason") or "").startswith("superseded"):
            raise ValueError("superseded workflow run cannot be reopened")
        now = time.time()
        cur_cfg = read_run_config_readonly(root, run_id)
        eff_budget = effective_run_budget(header, cur_cfg)
        obs = read_driver_observation_readonly(root, run_id)
        tstate = compute_time_budget_state(root, run_id, header, obs=obs, now=now)
        tok_info = read_sdk_token_budget_readonly(root, run_id)
        if unlimited_budget is True:
            next_deadline_epoch: float | None = None
            next_max_seconds: int | None = None
            next_max_tokens: int | None = None
            next_max_calls: int | None = None
            next_budget_policy: dict[str, Any] = {
                "unlimited_budget": True,
                "max_seconds": None,
                "max_tokens": None,
                "max_agent_assignments": None,
            }
        else:
            if tstate["unlimited"]:
                next_max_seconds = None
                next_deadline_epoch = None
            else:
                base_rem = float(tstate["remaining_seconds"] or 0.0)
                add_sec = int(additional_seconds or 0)
                next_rem = base_rem + add_sec
                cur_max_s = eff_budget.get("max_seconds")
                next_max_seconds = int(cur_max_s if cur_max_s is not None else 0) + add_sec
                next_deadline_epoch = (now + next_rem) if next_rem > 0 else float(tstate["deadline_epoch"] or now)
            cur_max_tok = tok_info.get("max_tokens") if tok_info.get("max_tokens") is not None else eff_budget.get("max_tokens")
            used_tok = int(tok_info.get("used_tokens") or 0)
            add_tok = int(additional_tokens or 0)
            if cur_max_tok is None:
                next_max_tokens = None
            else:
                next_max_tokens = (max(int(cur_max_tok), used_tok) + add_tok) if add_tok > 0 else int(cur_max_tok)
            cur_max_calls = tok_info.get("max_calls") if tok_info.get("max_calls") is not None else eff_budget.get("max_agent_assignments")
            used_calls = int(tok_info.get("used_calls") or 0)
            add_calls = int(additional_agent_assignments or 0)
            if cur_max_calls is None:
                next_max_calls = None
            else:
                next_max_calls = (max(int(cur_max_calls), used_calls) + add_calls) if add_calls > 0 else int(cur_max_calls)
            next_budget_policy = {
                "unlimited_budget": bool(next_max_seconds is None and next_max_tokens is None and next_max_calls is None),
                "max_seconds": next_max_seconds,
                "max_tokens": next_max_tokens,
                "max_agent_assignments": next_max_calls,
            }
        prev_idle = float(cur_cfg.get("paused_idle_seconds") or 0.0)
        pause_started = tstate.get("paused_at")
        next_paused_idle = prev_idle + (
            max(0.0, now - float(pause_started))
            if (type(pause_started) in (int, float) and math.isfinite(pause_started))
            else 0.0
        )
        if next_deadline_epoch is not None and now >= float(next_deadline_epoch):
            raise ValueError("原有执行总时间预算已用完，请追加执行时长或切换为无限预算后继续")
        if next_max_tokens is not None and int(tok_info.get("used_tokens") or 0) >= int(next_max_tokens):
            raise ValueError("原有 Token 预算已用完，请追加 Token 预算或切换为无限预算后继续")
        if next_max_calls is not None and int(tok_info.get("used_calls") or 0) >= int(next_max_calls):
            raise ValueError("原有调用次数预算已用完，请追加预算或切换为无限预算后继续")
        check_storage_budget(root, phase="recover-reopen")
        policy = None if model_config is None else (
            validate_model_config(model_config) if isinstance(model_config, Mapping) else load_model_config(model_config)
        )

        eng = open_modport_workflow_engine(root, enable_dbos=False)
        budget_applied = False
        try:
            store = eng.store
            ensure_driver_workspace(header)
            with store.run_transaction(run_id, control=True):
                cur = store.get_run(run_id)
                epoch = store.get_reopen_epoch(run_id)
                is_cancelled_reopen = cur["status"] == "cancelled"
                is_succeeded_rework = cur["status"] == "succeeded"
                if (
                    is_budget_exhausted_error(cur.get("error"))
                    and not has_any_budget_extension
                    and (tstate["exhausted"] or tok_info.get("exhausted"))
                ):
                    raise ValueError("原有预算或配额已耗尽，请追加预算或切换为无限预算后继续")
                open_waits = store.list_open_waits(run_id)
                if any(str(w.get("wait_key") or "").startswith("research_cancelled:") for w in open_waits):
                    raise ValueError("存在待导入研究结果等待门禁，请先完成 research-import")

                receipt_key = "reopen-op:" + op_id
                found, receipt = store.get_effect(run_id, receipt_key) if operation_id else (False, None)
                tickets = store.list_tickets(run_id)
                tickets_by_id = {str(t["ticket_id"]): t for t in tickets}
                if found:
                    saved_change = receipt.get("change") if isinstance(receipt.get("change"), Mapping) else {}
                    req_change_sig = {
                        "action": "rework_or_unblock",
                        "requested_targets": list(target_ticket_ids) if target_ticket_ids is not None else None,
                        "requested_instructions": (instructions or "").strip() or None,
                        "resume_only": resume_only,
                        "reason": eff_reason,
                        **({"model_policy": policy} if policy is not None else {}),
                        **({"budget_extension": budget_ext_sig} if budget_ext_sig is not None else {}),
                    }
                    if saved_change.get("action") != "rework_or_unblock" or saved_change.get("request_signature") != req_change_sig:
                        raise ValueError("operation_id already used with different rework parameters")
                    res = {**receipt["result"], "request": cur["request"]}
                    new_reopen_epoch = store.get_reopen_epoch(run_id)
                    chosen_tids = list(saved_change.get("targets") or ())
                    applied_action = str(saved_change.get("applied_action") or ("rework" if chosen_tids else "reopen"))
                    final_instructions = saved_change.get("instructions")
                else:
                    decisions_desc = list(reversed(store.list_decisions(run_id)))
                    rec_info = _resolve_recommendation_from_records(
                        sdk_status=str(cur["status"]),
                        lease_held=False,
                        open_waits=[str(w.get("wait_key") or "") for w in open_waits],
                        obs_error=cur.get("error") if isinstance(cur.get("error"), Mapping) else None,
                        parked_report=cur.get("parked_report") if isinstance(cur.get("parked_report"), Mapping) else None,
                        tickets_in_order=tickets,
                        decisions_newest_first=decisions_desc,
                        wd_state=_read_bounded_control_json(root / "desktop-watchdog-state.json"),
                        ctrl_state=ctrl_state,
                        deadline_exhausted=False,
                        token_exhausted=False,
                        open_wait_records=open_waits,
                    )
                    prior_inst = str(rec_info.get("recommended_instructions") or "").strip()
                    if resume_only:
                        if is_succeeded_rework:
                            raise ValueError("已完成的实例发起返工需要选择至少一个返工目标或重置阶段")
                        chosen_tids = []
                    elif target_ticket_ids is not None:
                        chosen_tids = _resolve_requested_targets(target_ticket_ids, tickets)
                    else:
                        chosen_tids = list(rec_info.get("recommended_targets") or ())

                    if is_succeeded_rework and not chosen_tids:
                        raise ValueError("已完成的实例没有可返工的目标任务，请选择具体的返工目标")

                    if len(chosen_tids) > 1 and not all(bool(tickets_by_id[t].get("reworkable")) for t in chosen_tids):
                        raise ValueError("多目标返工仅支持可返工的 Agent 任务（例如 coder / architect）")

                    user_inst = (instructions or "").strip()
                    if user_inst and prior_inst and prior_inst not in user_inst:
                        final_instructions = f"{user_inst}\n\n[挂起前审查/监督诊断]\n{prior_inst}"
                    else:
                        final_instructions = user_inst or prior_inst

                    if chosen_tids and all(bool(tickets_by_id[t].get("reworkable")) for t in chosen_tids):
                        res = eng.reopen_run(
                            run_id,
                            reason=eff_reason,
                            reset_stage=chosen_tids[0] if is_succeeded_rework else None,
                            release_waits=True,
                            allow_cancelled=is_cancelled_reopen,
                            max_rounds_delta=1 if is_succeeded_rework else 0,
                        )
                        apply_unified_decision(
                            store,
                            run_id=run_id,
                            decision_key=f"operator_rework:{op_id}",
                            source_kind="supervisor",
                            reviewer_ticket_id="operator:ui",
                            decision=Decision.rework(
                                target=chosen_tids[0] if len(chosen_tids) == 1 else None,
                                targets=list(chosen_tids) if len(chosen_tids) > 1 else None,
                                instructions=final_instructions or eff_reason,
                                reason=eff_reason,
                            ),
                            allowed_target_ids=list(chosen_tids),
                            loop_key=None,
                        )
                        applied_action = "rework"
                    elif chosen_tids:
                        reopen_reason = f"{eff_reason}: {final_instructions}"[:500] if final_instructions else eff_reason
                        needs_cancelled_clear = False
                        if is_cancelled_reopen:
                            from dispatcher_sdk.core.machines import TicketLineageMachine

                            inv_cone = set(TicketLineageMachine.compute_rework_invalidation(tickets_by_id, chosen_tids[0]).keys())
                            needs_cancelled_clear = any(
                                t.get("state") == "cancelled" and str(t["ticket_id"]) not in inv_cone
                                for t in tickets
                            )
                        if needs_cancelled_clear:
                            eng.reopen_run(
                                run_id,
                                reason=reopen_reason,
                                reset_stage=None,
                                release_waits=True,
                                allow_cancelled=True,
                            )
                        res = eng.reopen_run(
                            run_id,
                            reason=reopen_reason,
                            reset_stage=chosen_tids[0],
                            release_waits=True,
                            allow_cancelled=is_cancelled_reopen and not needs_cancelled_clear,
                            max_rounds_delta=1 if is_succeeded_rework else 0,
                        )
                        applied_action = "reset_stage"
                    else:
                        reopen_reason = f"{eff_reason}: {final_instructions}"[:500] if final_instructions else eff_reason
                        res = eng.reopen_run(
                            run_id,
                            reason=reopen_reason,
                            reset_stage=None,
                            release_waits=True,
                            allow_cancelled=is_cancelled_reopen,
                            max_rounds_delta=1 if rec_info.get("block_kind") == "converge_breaker" else 0,
                        )
                        applied_action = "reopen"

                    new_reopen_epoch = store.get_reopen_epoch(run_id)
                    effective_policy = policy or (
                        validate_model_config(cur_cfg["model_policy"])
                        if isinstance(cur_cfg.get("model_policy"), Mapping)
                        else None
                    )
                    change = {
                        "action": "rework_or_unblock",
                        "applied_action": applied_action,
                        "targets": chosen_tids,
                        "instructions": final_instructions,
                        "resume_only": resume_only,
                        "reason": eff_reason,
                        "model_policy": policy,
                        "request_signature": {
                            "action": "rework_or_unblock",
                            "requested_targets": list(target_ticket_ids) if target_ticket_ids is not None else None,
                            "requested_instructions": user_inst or None,
                            "resume_only": resume_only,
                            "reason": eff_reason,
                            **({"model_policy": policy} if policy is not None else {}),
                            **({"budget_extension": budget_ext_sig} if budget_ext_sig is not None else {}),
                        },
                    }
                    _record_reopen_config_and_receipt(
                        store, root, run_id, header,
                        epoch=epoch, target_epoch=new_reopen_epoch, reason=eff_reason, res=res,
                        receipt_key=receipt_key, change=change,
                        effective_policy=effective_policy,
                        selection=cur_cfg.get("target_runtime_selection") if isinstance(cur_cfg.get("target_runtime_selection"), Mapping) else None,
                        reset_watchdog=True,
                        budget_policy=next_budget_policy,
                        exact_deadline_epoch=next_deadline_epoch,
                        paused_remaining_seconds=None,
                        paused_at=None,
                        paused_idle_seconds=next_paused_idle,
                    )
                    budget_applied = True
            if budget_applied:
                eng.configure_run_budget(
                    run_id,
                    BudgetSpec(
                        seconds=None if next_deadline_epoch is None else max(0.0, float(next_deadline_epoch) - now),
                        agent_calls=next_max_calls,
                        model_turns=None,
                        tokens=next_max_tokens,
                    ),
                    now=now,
                    replace_limits=True,
                    deadline=next_deadline_epoch,
                )
            restore_run_config(root, run_id)
            if ctrl_state and ctrl_state.get("suppressed") is True and not str(ctrl_state.get("reason") or "").startswith("superseded"):
                from .desktop_state import managed_instance_id

                inst_for_ctrl = ctrl_state.get("instance") or managed_instance_id(header) or run_id
                atomic_publish_file(
                    root / "desktop-watchdog-control.json",
                    json.dumps(
                        {
                            "instance": inst_for_ctrl,
                            "suppressed": False,
                            "reason": "operator_resume" if resume_only else "operator_rework",
                            "at": time.time(),
                        },
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n",
                )
            _reset_watchdog_state_on_reopen(root, run_id, reason=eff_reason, reopen_epoch=new_reopen_epoch)
            return {
                "run_id": run_id,
                "status": str(res.get("status") or "running"),
                "reopen_epoch": int(new_reopen_epoch),
                "applied_action": applied_action,
                "target_ticket_ids": chosen_tids,
                "target_displays": [_ticket_display(tickets_by_id[t]) for t in chosen_tids if t in tickets_by_id],
                "instructions_applied": final_instructions or None,
            }
        finally:
            eng.close()


def _await_worker(root: Path, run_id: str, baseline: Mapping[str, Any], timeout: float) -> bool:
    """A supervisor receipt alone does not prove entry into the run."""
    deadline = time.monotonic() + timeout
    while True:
        current = read_driver_observation_readonly(root, run_id)
        if current.get("reopen_epoch") != baseline.get("reopen_epoch"):
            return False
        if current.get("lease_held") or current.get("driver_epoch", 0) > baseline.get("driver_epoch", 0):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0 or current.get("status") != "running":
            return False
        time.sleep(min(0.1, remaining))


def ensure_run_driver_active(
    run_dir: str | Path,
    run_id: str,
    *,
    supervisor: Any = None,
    startup_timeout: float = 2.5,
    environment: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Ensure a background driver is running for a reopened Run (desktop supervisor or CLI drive)."""
    from .desktop_state import managed_instance_id, managed_state, publish_snapshot_safely
    from .evidence import workspace_lock
    from .native_projection import read_run_snapshot_readonly
    from .platform_runtime import driver_namespace_match, process_identity_state
    from .runner import is_driver_lease_held

    root = Path(run_dir).resolve()
    if is_driver_lease_held(root):
        return {"driver_launched": False, "driver_mode": "lease_already_held"}

    header = _load_run_header(root)
    d_state = managed_state(header)
    instance_id = managed_instance_id(header)

    with workspace_lock(root / ".locks" / "continuation"):
        if is_driver_lease_held(root):
            return {"driver_launched": False, "driver_mode": "lease_already_held"}
        header = _load_run_header(root)
        snap = read_run_snapshot_readonly(root, run_id)
        obs = read_driver_observation_readonly(root, run_id)
        ctrl_state = _read_bounded_control_json(root / "desktop-watchdog-control.json")
        obs_status = str(obs.get("status") or "")
        snap_state = str(snap.get("state") or "")
        user_cancelled = (
            snap_state == "cancelled"
            or obs_status == "cancelled"
            or bool(ctrl_state and ctrl_state.get("suppressed") is True and ctrl_state.get("reason") == "user_cancelled")
        )
        if user_cancelled or snap_state in TERMINAL_STATES or obs_status in TERMINAL_STATES:
            term_label = "cancelled" if user_cancelled else (obs_status if obs_status in TERMINAL_STATES else (snap_state or "cancelled"))
            return {"driver_launched": False, "driver_mode": f"terminal_{term_label}"}
        if d_state is not None and instance_id is not None:
            with d_state.transaction() as db:
                db.execute("UPDATE instances SET desired_state='running', launch_error=NULL WHERE id=?", (instance_id,))
            d_state.update_supervisor_atomic(
                instance_id,
                lambda cur, _lc: (
                    {**cur, "watchdog": {**(cur.get("watchdog") or {}), "state": "reopened", "reason": "operator_rework"}}
                    if isinstance(cur.get("watchdog"), Mapping) and (cur.get("watchdog") or {}).get("state") == "suppressed"
                    else None
                ),
            )
            atomic_publish_file(
                root / "desktop-watchdog-control.json",
                json.dumps({"instance": instance_id, "suppressed": False, "reason": "operator_rework", "at": time.time()}, indent=2, sort_keys=True) + "\n",
            )
            publish_snapshot_safely(header, snap, force=True)
            from .desktop_driver import PersistentSupervisor, _read_saved_host_environment, refresh_saved_host_environment

            eff_env = environment
            if eff_env is None:
                settings_file = d_state.root / "model-settings" / "settings.json"
                if settings_file.is_file() and not settings_file.is_symlink():
                    from .desktop_model_settings import ModelSettingsStore

                    eff_env = {**ModelSettingsStore(d_state.root).runtime_environment(), "MODPORT_DATA_ROOT": str(d_state.root)}
            if eff_env is not None:
                refresh_saved_host_environment(d_state, instance_id, eff_env)


    # Worker admission takes the continuation lock non-blockingly. Polling or
    # launching while holding it can make the worker fail before taking a lease.
    def receipt(mode: str) -> dict[str, Any]:
        confirmed = _await_worker(root, run_id, obs, startup_timeout)
        return {"driver_launched": confirmed, "driver_mode": mode if confirmed else "worker_unconfirmed"}

    if d_state is not None and instance_id is not None:
        wd_state = _read_bounded_control_json(root / "desktop-watchdog-state.json")
        if (
            wd_state
            and wd_state.get("instance") == instance_id
            and wd_state.get("execution_run_id") == run_id
            and wd_state.get("state") != "terminal"
            and driver_namespace_match(wd_state) is not False
            and process_identity_state(wd_state.get("pid"), wd_state.get("birth")) is True
        ):
            result = receipt("watchdog_respawn")
            if result["driver_launched"]:
                return result
            current = read_driver_observation_readonly(root, run_id)
            ctrl = _read_bounded_control_json(root / "desktop-watchdog-control.json") or {}
            if (current.get("status") != "running" or current.get("open_waits")
                    or current.get("reopen_epoch") != obs.get("reopen_epoch") or ctrl.get("suppressed")):
                return result
            if current.get("lease_held") or current.get("driver_epoch", 0) > obs.get("driver_epoch", 0):
                return {"driver_launched": True, "driver_mode": "watchdog_respawn"}

        sup = supervisor or PersistentSupervisor(d_state)
        watchdog_enabled = (header.get("watchdog_policy") or {}).get("enabled") is not False
        if not watchdog_enabled and callable(getattr(sup, "launch_driver", None)):
            sup.launch_driver(instance_id, environment=eff_env)
            return receipt("persistent_driver")
        sup_ready = callable(getattr(sup, "check", None)) and sup.check()[0]
        if sup_ready and callable(getattr(sup, "launch", None)):
            sup.launch(instance_id, environment=eff_env)
            return receipt("persistent_supervisor")
        from .platform_files import file_os as _fos

        saved_env = _read_saved_host_environment(d_state, instance_id)
        child_env = {**os.environ, **saved_env, **(dict(eff_env) if eff_env else {}), "MODPORT_DATA_ROOT": str(d_state.root)}
        log_path = root / "desktop-driver.log"
        fd = _fos.open(log_path, _fos.O_CREAT | _fos.O_WRONLY | _fos.O_APPEND | _fos.O_NOFOLLOW, 0o600)
        popen_extra = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
        with os.fdopen(fd, "ab") as log_stream:
            subprocess.Popen(
                sup.command(instance_id),
                stdin=subprocess.DEVNULL,
                stdout=log_stream,
                stderr=log_stream,
                env=child_env,
                start_new_session=True,
                close_fds=True,
                **popen_extra,
            )
        return receipt("detached_desktop_driver")

    from .platform_files import file_os as _fos

    source_dir = str(Path(__file__).resolve().parents[1])
    code = f"import sys; sys.path.insert(0, {source_dir!r}); from modport.cli import main; raise SystemExit(main())"
    argv = [sys.executable, "-I", "-c", code, "drive", "--run-dir", str(root), "--run-id", run_id]
    log_path = root / "web-driver.log"
    fd = _fos.open(log_path, _fos.O_CREAT | _fos.O_WRONLY | _fos.O_APPEND | _fos.O_NOFOLLOW, 0o600)
    popen_extra = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
    with os.fdopen(fd, "ab") as log_stream:
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log_stream,
            stderr=log_stream,
            env={**os.environ, **(dict(environment) if environment else {})},
            start_new_session=True,
            close_fds=True,
            **popen_extra,
        )
    return receipt("detached_cli_driver")
