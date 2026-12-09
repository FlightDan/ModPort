"""Durable SDK notification intake and read-only progress window observations."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
from urllib.parse import quote
import warnings

from .evidence import atomic_json, read_json, workspace_lock
from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path, sdk_state_dir


@dataclass(frozen=True)
class StallPolicy:
    policy_id: str
    metrics: tuple[str, ...] = ("model",)
    sample_interval: float = 600.0
    consecutive_windows: int = 1
    version: int = 1
    wait_exemptions: tuple[str, ...] = ()


class ObservationError(RuntimeError):
    pass


def enabled(header: Mapping[str, Any], app: Mapping[str, Any] | None = None) -> bool:
    if (header.get("watchdog_policy") or {}).get("enabled") is False:
        return False
    return bool(
        (header.get("watchdog_policy") or {}).get("enabled") is True
        or ((app or {}).get("watchdog") or {}).get("authorized") is True
    )


def _sqlite_contention(error: BaseException) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 255) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
    return code is None and str(error).lower() in {"database is locked", "database table is locked"}


def _transient_observation_error(error: BaseException) -> bool:
    if isinstance(error, sqlite3.OperationalError):
        return _sqlite_contention(error)
    if not isinstance(error, TimeoutError):
        return False
    if str(error) in {"Kernel control lock admission timed out", "Kernel control admission budget elapsed"}:
        return True
    return str(error) in {
        "observation schema admission budget elapsed",
        "observation write admission budget elapsed",
        "observation write operation budget elapsed",
    } and getattr(error, "rollback_confirmed", None) is True


def _sqlite_interrupt(error: BaseException) -> bool:
    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 255) == sqlite3.SQLITE_INTERRUPT
    return code is None and str(error).lower() == "interrupted"


def _publish_observation(header: Mapping[str, Any], operation: str, diagnostic: dict[str, Any]) -> None:
    path = (
        Path(header["run_dir"])
        / "artifacts"
        / "watchdog"
        / quote(str(header["run_id"]), safe="")
        / "observation-errors"
        / (quote(operation, safe="") + ".json")
    )
    try:
        if path.resolve() != path.absolute():
            raise ValueError("unsafe watchdog observation diagnostic path")
        atomic_json(path, diagnostic)
    except (OSError, ValueError) as error:
        diagnostic["diagnostic_write_error"] = {"type": type(error).__name__, "detail": str(error)}
        warnings.warn("Watchdog observation diagnostic unavailable: " + str(error), RuntimeWarning)


def observe_optional(
    owner: Any, header: Mapping[str, Any], operation: str, callback: Any, *,
    monotonic: Any = time.monotonic, retry_safe_interrupt: bool = False,
) -> dict[str, Any]:
    """Defer known optional SDK admission contention failures once per cooldown."""
    observations = getattr(owner, "_modport_watchdog_observation", None)
    if observations is None:
        observations = {}
        owner._modport_watchdog_observation = observations
    previous = observations.get(operation)
    now = monotonic()
    if previous is not None and previous["status"] == "deferred" and now < previous["retry_at"]:
        return {"completed": False, "diagnostic": previous}
    try:
        value = callback()
    except (sqlite3.OperationalError, TimeoutError) as error:
        interrupted_watch = retry_safe_interrupt and _sqlite_interrupt(error)
        if not (_transient_observation_error(error) or interrupted_watch):
            raise
        failures = (previous or {}).get("failures", 0) + 1
        diagnostic: dict[str, Any] = {
            "operation": operation, "status": "deferred", "failures": failures,
            "retry_at": monotonic() + min(30.0, 2.0 ** min(failures - 1, 5)),
            "observed_at": time.time(), "error_type": type(error).__name__, "detail": str(error),
            "sqlite_errorcode": getattr(error, "sqlite_errorcode", None),
            "sqlite_errorname": getattr(error, "sqlite_errorname", None),
            "rollback_confirmed": getattr(error, "rollback_confirmed", None),
        }
        if interrupted_watch:
            diagnostic.update(retry_safety="idempotent_watch_registration", outcome="unknown")
        observations[operation] = diagnostic
        _publish_observation(header, operation, diagnostic)
        return {"completed": False, "diagnostic": diagnostic}
    if previous is not None and previous["status"] == "deferred":
        resolved = {**previous, "status": "resolved", "resolved_at": time.time()}
        observations[operation] = resolved
        _publish_observation(header, operation, resolved)
    return {"completed": True, "value": value}


def collect_runtime_notifications(
    sdk: Any, header: Mapping[str, Any], app: Mapping[str, Any] | None = None, *,
    owner: str | None = None, limit: int = 100, monotonic: Any = time.monotonic,
) -> dict[str, Any]:
    if not enabled(header, app):
        return {"enabled": False, "completed": True}
    collected = observe_optional(sdk, header, "notification-collect", lambda: sdk.collect_notifications(limit=limit), monotonic=monotonic)
    if not collected["completed"]:
        return {"enabled": True, "completed": False, "collect": collected}
    delivered = observe_optional(
        sdk, header, "notification-deliver",
        lambda: sdk.deliver_notifications(
            lambda notice: accept_notification(header["run_dir"], notice),
            owner=owner or "modport-driver-start:" + str(header["run_id"]), limit=limit,
        ),
        monotonic=monotonic,
    )
    return {"enabled": True, "completed": delivered["completed"], "collect": collected, "deliver": delivered}


def accept_notification(root: str | Path, notification: Mapping[str, Any]) -> str:
    root_p = Path(root).resolve()
    identity = notification.get("notification_id")
    run_id = notification.get("run_id") or (notification.get("target") or {}).get("run_id")
    if not isinstance(identity, str) or not identity or not isinstance(run_id, str) or not run_id:
        raise ValueError("watchdog notification requires SDK notification and Run identity")
    directory = root_p / "artifacts" / "watchdog" / quote(run_id, safe="") / "events"
    path = directory / (quote(identity, safe="") + ".json")
    if path.resolve() != path.absolute():
        raise ValueError("unsafe watchdog notification path")
    with workspace_lock(root_p / ".locks" / "watchdog-events"):
        if not path.exists():
            atomic_json(path, dict(notification))
    return path.relative_to(root_p).as_posix()


def notifications(root: str | Path, run_id: str) -> Iterator[tuple[dict[str, Any], str]]:
    root_p = Path(root).resolve()
    directory = root_p / "artifacts" / "watchdog" / quote(run_id, safe="") / "events"
    if directory.resolve() != directory.absolute():
        raise ValueError("unsafe watchdog mailbox")
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink():
            raise ValueError("unsafe watchdog notification")
        yield read_json(path), path.relative_to(root_p).as_posix()


_PRE_MODEL_STALL_PHASES = frozenset({
    "dispatched", "worker_entered", "input_loading", "input_ready",
    "restoring_inputs", "waiting_workspace", "handler_entered",
})


def _measure_execution_sample(root_path: Path, execution_id: str, control_dbs: list[sqlite3.Connection]) -> dict[str, Any]:
    """Measure bounded SDK invocation, trace, and ephemeral workspace progress indicators."""
    ws_file_count = ws_total_bytes = 0
    ws_parent = sdk_state_dir(root_path) / ".sdk" / "workspaces"
    if ws_parent.is_dir() and not ws_parent.is_symlink():
        for dirpath, dirnames, filenames in os.walk(ws_parent, followlinks=False):
            rel_parts = Path(dirpath).relative_to(ws_parent).parts
            if len(rel_parts) >= 6:
                dirnames[:] = []
                continue
            dirnames[:] = [
                d for d in dirnames
                if d not in {".git", ".gradle", "build", "node_modules"} and not (Path(dirpath) / d).is_symlink()
            ]
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                try:
                    st = fpath.lstat()
                except OSError:
                    continue
                if not fpath.is_symlink():
                    ws_file_count += 1
                    ws_total_bytes += int(st.st_size)
                    if ws_file_count >= 2000:
                        break
            if ws_file_count >= 2000:
                break
    msg_seq = msg_count = 0
    for state_db in control_dbs:
        try:
            row = state_db.execute(
                "SELECT COUNT(*), COALESCE(MAX(CAST(updated_at * 1000 AS INTEGER)), 0) "
                "FROM sdk_invocations WHERE request_id = ? OR request_id LIKE ?",
                (execution_id, f"{execution_id}:%"),
            ).fetchone()
            if row is not None and int(row[0] or 0) > 0:
                msg_seq = max(msg_seq, int(row[1] or 0))
            mb_row = state_db.execute(
                "SELECT COUNT(*) FROM sdk_mailbox m JOIN sdk_invocations i ON i.invocation_id = m.invocation_id "
                "WHERE i.request_id = ? OR i.request_id LIKE ?",
                (execution_id, f"{execution_id}:%"),
            ).fetchone()
            if mb_row is not None:
                msg_count += int(mb_row[0] or 0)
        except sqlite3.Error:
            pass
    return {
        "ws_file_count": ws_file_count, "ws_total_bytes": ws_total_bytes,
        "msg_count": msg_count, "msg_seq": msg_seq,
    }


def observe_useful_progress_windows(
    root: str | Path, header: Mapping[str, Any], snapshot: Mapping[str, Any], *, now: Any = time.time,
) -> list[dict[str, Any]]:
    """Track 10-minute progress windows, pre-model startup stalls, and orphan running executions."""
    if not enabled(header, snapshot.get("application_state")):
        return []
    from .execution_progress import read_execution_progress
    from .run_monitor import process_identity_state
    from .workflow import agent_stage

    root_path = Path(root).resolve()
    run_id = str(header["run_id"])
    policy = header.get("watchdog_policy") or {}
    interval = max(1.0, float(policy.get("observation_interval_seconds", 600) or 600))
    inactivity_sec = max(1.0, float(policy.get("inactivity_seconds", interval) or interval))
    required_windows = max(1, int(policy.get("idle_windows_before_review", 3) or 3))
    now_ts = float(now() if callable(now) else now)

    state_path = root_path / "artifacts" / "watchdog" / quote(run_id, safe="") / "progress-windows.json"
    state = read_json(state_path) if state_path.is_file() else {}
    if not isinstance(state, dict):
        state = {}
    entries = dict(state.get("executions") or {})
    had_file = state_path.is_file()

    control_dbs: list[sqlite3.Connection] = []
    state_db = sdk_state_db_path(root_path)
    if state_db.is_file() and not state_db.is_symlink():
        try:
            control_dbs.append(open_sdk_state_readonly(state_db))
        except sqlite3.Error:
            pass

    emitted: list[dict[str, Any]] = []
    active_ids: set[str] = set()
    dirty = False
    try:
        for task_id, task in sorted((snapshot.get("tasks") or {}).items()):
            attempts = task.get("attempts") or []
            if not attempts:
                continue
            att_idx = len(attempts) - 1
            attempt = attempts[-1]
            if attempt.get("state") not in {"running", "leased"}:
                continue
            cmd = attempt.get("command") or {}
            cmd_payload = cmd.get("payload") if isinstance(cmd.get("payload"), Mapping) else {}
            stage_id = str(cmd_payload.get("stage_id") or str(task_id).split(".", 1)[0])
            if stage_id == "supervisor":
                continue
            is_agent_stage = bool(agent_stage(header, stage_id))
            execution_id = str(cmd.get("execution_id") or cmd_payload.get("command_id") or f"{run_id}:{task_id}:{att_idx + 1}")
            active_ids.add(execution_id)
            gen = attempt.get("generation", snapshot.get("generation", 0))
            prog = read_execution_progress(root_path, execution_id)
            if isinstance(prog, dict):
                w_pid, w_birth = prog.get("worker_pid"), prog.get("worker_birth")
                if isinstance(w_pid, int) and w_pid > 0 and isinstance(w_birth, str) and w_birth:
                    if process_identity_state(w_pid, w_birth) is False:
                        prev_orphan = entries.get(execution_id) or {}
                        if prev_orphan.get("orphan_notified_pid") != w_pid:
                            orphan_notice = {
                                "notification_id": f"modport-orphan-running:{execution_id}:{w_pid}",
                                "kind": "stalled", "run_id": run_id, "generation": gen,
                                "task_id": task_id, "execution_id": execution_id,
                                "reason": f"Active {attempt.get('state')} execution {execution_id} on {task_id} belongs to dead worker pid={w_pid}",
                                "target": {"run_id": run_id, "task_id": task_id, "generation": gen, "task_attempt": att_idx},
                                "observed_at": now_ts,
                            }
                            accept_notification(root_path, orphan_notice)
                            emitted.append(orphan_notice)
                            entries[execution_id] = {**(prev_orphan if isinstance(prev_orphan, dict) else {}), "task_id": task_id, "orphan_notified_pid": w_pid, "last_observed_at": now_ts}
                            dirty = True
            if not is_agent_stage:
                continue
            sample = _measure_execution_sample(root_path, execution_id, control_dbs)
            if isinstance(prog, dict):
                sample["progress_phase"] = prog.get("phase")
            prev = entries.get(execution_id)
            if not isinstance(prev, dict) or "sample" not in prev:
                entries[execution_id] = {
                    "task_id": task_id, "sample": sample, "window_started_at": now_ts, "last_observed_at": now_ts,
                    "stagnant_windows": 0, "streak_id": 1, "notified_streak": None, "premodel_notified_streak": None,
                    **({"orphan_notified_pid": prev["orphan_notified_pid"]} if isinstance(prev, dict) and "orphan_notified_pid" in prev else {}),
                }
                dirty = True
                continue
            if prev.get("sample") != sample:
                entries[execution_id] = {
                    "task_id": task_id, "sample": sample, "window_started_at": now_ts, "last_observed_at": now_ts,
                    "stagnant_windows": 0, "streak_id": int(prev.get("streak_id", 1)) + 1,
                    "notified_streak": None, "premodel_notified_streak": None,
                    **({"orphan_notified_pid": prev["orphan_notified_pid"]} if "orphan_notified_pid" in prev else {}),
                }
                dirty = True
                continue
            streak_id = int(prev.get("streak_id", 1))
            premodel_notified = prev.get("premodel_notified_streak")
            if (
                isinstance(prog, dict) and prog.get("phase") in _PRE_MODEL_STALL_PHASES
                and sample.get("msg_count", 0) == 0
                and now_ts - float(prog.get("phase_started_at", prog.get("last_progress_at", now_ts))) >= inactivity_sec
                and premodel_notified != streak_id
            ):
                pm_notice = {
                    "notification_id": f"modport-premodel-stall:{execution_id}:s{streak_id}",
                    "kind": "stalled", "run_id": run_id, "generation": gen,
                    "task_id": task_id, "execution_id": execution_id,
                    "reason": f"No model session or stage transition observed for >= {int(inactivity_sec)}s in pre-model phase {prog.get('phase')} on {task_id}",
                    "target": {"run_id": run_id, "task_id": task_id, "generation": gen, "task_attempt": att_idx},
                    "observed_at": now_ts,
                }
                accept_notification(root_path, pm_notice)
                emitted.append(pm_notice)
                premodel_notified = streak_id
                prev = {**prev, "premodel_notified_streak": premodel_notified}
                entries[execution_id] = prev
                dirty = True
            window_started = float(prev.get("window_started_at", now_ts))
            elapsed = now_ts - window_started
            if elapsed < interval:
                continue
            windows_passed = max(1, int(elapsed // interval))
            stagnant = int(prev.get("stagnant_windows", 0)) + windows_passed
            notified_streak = prev.get("notified_streak")
            if stagnant >= required_windows and notified_streak != streak_id:
                notice = {
                    "notification_id": f"modport-progress:{execution_id}:s{streak_id}",
                    "kind": "no_useful_progress", "run_id": run_id, "generation": gen,
                    "task_id": task_id, "execution_id": execution_id,
                    "reason": f"No useful progress measured across {stagnant} consecutive {int(interval)}s windows on {task_id} ({execution_id})",
                    "target": {"run_id": run_id, "task_id": task_id, "generation": gen, "task_attempt": att_idx},
                    "observed_at": now_ts,
                }
                accept_notification(root_path, notice)
                emitted.append(notice)
                notified_streak = streak_id
            entries[execution_id] = {
                "task_id": task_id, "sample": sample, "window_started_at": window_started + windows_passed * interval,
                "last_observed_at": now_ts, "stagnant_windows": stagnant, "streak_id": streak_id,
                "notified_streak": notified_streak, "premodel_notified_streak": premodel_notified,
                **({"orphan_notified_pid": prev["orphan_notified_pid"]} if "orphan_notified_pid" in prev else {}),
            }
            dirty = True
    finally:
        for control_db in control_dbs:
            control_db.close()

    pruned = {eid: val for eid, val in entries.items() if eid in active_ids}
    if len(pruned) != len(entries):
        dirty = True
    if dirty or (had_file and not pruned and entries):
        state_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(state_path, {"run_id": run_id, "updated_at": now_ts, "executions": pruned})
    return emitted
