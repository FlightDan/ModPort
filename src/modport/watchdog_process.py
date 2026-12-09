"""Independent desktop watchdog: durable SDK wakeups and exact-driver recovery.

Lifecycle authority lives solely in SDK state.sqlite3 (`wf_runs`, `wf_tickets`,
and `wf_driver_history`). Zero-progress crash tracking binds exclusively to
settled `(ticket_id, settled_rev)` business progress, never `(generation, revision)`.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import json
import math
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import threading
import time
from typing import Any
from uuid import uuid4

from .desktop_driver import PersistentSupervisor, restore_host_environment
from .desktop_state import DesktopState, managed_instance_id, read_json, read_sdk_token_budget_readonly
from .evidence import atomic_json
from .lifecycle import read_business_progress_key_readonly, read_driver_observation_readonly
from .native_projection import read_run_snapshot_readonly
from .platform_runtime import process_birth
from .run_monitor import driver_namespace_match, process_identity_state
from .runner import is_driver_lease_held
from .sdk_compat import open_sdk_state_readonly, require_compatible_storage, sdk_state_db_path
from .sdk_workflows import open_modport_workflow_engine
from .watchdog_events import accept_notification as accept_watchdog_notification


def business_progress_key(snapshot_or_root: Any, run_id: str | None = None) -> list[list[Any]]:
    """Stable settled business progress summary invariant to reopen_run generation/revision bumps."""
    if isinstance(snapshot_or_root, (str, Path)):
        return [[tid, rev] for tid, rev in read_business_progress_key_readonly(snapshot_or_root, run_id)]
    tasks = snapshot_or_root.get("tasks") if isinstance(snapshot_or_root, Mapping) else None
    if not isinstance(tasks, Mapping):
        return []
    settled: list[list[Any]] = []
    for tid, task in sorted(tasks.items()):
        if not isinstance(task, Mapping):
            continue
        latest_ok = None
        for att in task.get("attempts") or ():
            if isinstance(att, Mapping) and att.get("state") == "succeeded":
                cmd = att.get("command") or {}
                latest_ok = str(cmd.get("execution_id") or att.get("attempt") or "")
        if latest_ok is not None:
            settled.append([str(tid), latest_ok])
    return settled


class _ReadonlyWatchdogSDK:
    """Strictly read-only SDK facade for the independent desktop watchdog."""

    def __init__(self, db_or_root: Path | str, _unused: Any = None) -> None:
        p = Path(db_or_root).resolve()
        self.root = p.parent.parent.parent if (p.name == "state.sqlite3" and p.parent.name == "sdk" and p.parent.parent.name == ".modport") else p

    def get_run(self, run_id: str) -> dict[str, Any]:
        return read_run_snapshot_readonly(self.root, run_id)

    def get_run_summary(self, run_id: str) -> dict[str, Any]:
        snap = read_run_snapshot_readonly(self.root, run_id)
        db_key = [[tid, rev] for tid, rev in read_business_progress_key_readonly(self.root, run_id)]
        return {
            "run_id": snap["run_id"],
            "state": snap["state"],
            "sdk_workflow_status": snap.get("sdk_workflow_status", snap["state"]),
            "generation": snap["generation"],
            "revision": snap["revision"],
            "open_waits": [k for k, w in (snap.get("waits") or {}).items() if isinstance(w, Mapping) and w.get("state") == "open"],
            "application_state": snap.get("application_state") or {},
            "business_progress": db_key if db_key else business_progress_key(snap),
        }

    def _scoped_run_id(self) -> str | None:
        header_path = self.root / "run.json"
        if not header_path.is_file() or header_path.is_symlink():
            return None
        try:
            doc = read_json(header_path, limit=262144)
        except Exception:
            return None
        rid = doc.get("run_id") if isinstance(doc, dict) else None
        return str(rid) if isinstance(rid, str) and rid.strip() else None

    def deliver_notifications(
        self, callback: Any, *, owner: str = "", lease_seconds: int = 30, retry_delay: int = 1, limit: int = 32,
    ) -> int:
        del owner, lease_seconds, retry_delay
        db_path = sdk_state_db_path(self.root)
        expected_run_id = self._scoped_run_id()
        if not db_path.is_file() or db_path.is_symlink() or not expected_run_id:
            return 0
        conn = None
        try:
            conn = open_sdk_state_readonly(db_path)
            has_pending = conn.execute(
                "SELECT 1 FROM sdk_mailbox WHERE state = 'pending' AND target_key = 'stall_notification' AND run_id = ? LIMIT 1",
                (expected_run_id,),
            ).fetchone()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                return 0
            raise
        finally:
            if conn is not None:
                conn.close()
        if has_pending is None:
            return 0
        engine = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            return engine.store.deliver_notifications(
                expected_run_id, callback, target_key="stall_notification", limit=limit, blobs=engine.blobs,
            )
        finally:
            engine.close()

    def enqueue_stall_notification(self, notice: dict[str, Any]) -> None:
        accept_watchdog_notification(self.root, notice)

    def close(self) -> None:
        return None


class DesktopWatchdog:
    def __init__(
        self, store: DesktopState, instance_id: str, sdk: Any, *,
        operations: Any = None, supervisor: Any = None, accept_notification: Any = None, clock: Any = time.time,
    ):
        self.store = store
        self.instance = instance_id
        self.root = store.run_dir(instance_id)
        self.header = read_json(self.root / "run.json")
        if managed_instance_id(self.header) != instance_id or Path(self.header["run_dir"]).resolve() != self.root.resolve():
            raise ValueError("Registered instance does not match the frozen Run")
        self.run_id = self.header["run_id"]
        initial = sdk.get_run_summary(self.run_id)
        if initial["run_id"] != self.run_id:
            raise ValueError("SDK watchdog observation belongs to another Run")
        self.business_state = initial["state"]
        self.sdk = sdk
        self.operations = operations
        self.supervisor = supervisor or PersistentSupervisor(store)
        self.accept_notification = accept_notification or accept_watchdog_notification
        self.clock = clock
        self.owner = "modport-watchdog-" + uuid4().hex
        self.marker = self.root / "desktop-watchdog-state.json"
        previous = read_json(self.marker, limit=65536) if self.marker.exists() else {}
        same_inst = previous.get("instance") == instance_id and previous.get("execution_run_id") == self.run_id
        self.last_restart = previous.get("last_driver_restart") if previous.get("instance") == instance_id else None
        self.recovery_retry = previous.get("recovery_retry") if previous.get("instance") == instance_id else None
        self.notification_error = previous.get("notification_error") if previous.get("instance") == instance_id else None
        self.driver_restart_retry = previous.get("driver_restart_retry") if same_inst else None
        self.budget_settlement_requested = bool(previous.get("budget_settlement_requested") and same_inst)
        raw_tracker = previous.get("crash_tracker") if same_inst else None
        self.crash_tracker = (
            dict(raw_tracker)
            if isinstance(raw_tracker, dict)
            else {"progress_key": None, "seen_drivers": [], "restarts": 0, "zero_progress_crashes": 0, "cooldown_until": 0.0}
        )
        self.notifications_delivered = int(previous.get("notifications_delivered") or 0) if same_inst else 0
        self.mode: str | None = None
        self.birth = process_birth(os.getpid())
        if not self.birth:
            raise RuntimeError("Watchdog process birth identity is unavailable")

    def publish(self, state: str = "running", **facts: Any) -> dict[str, Any]:
        value = {
            "instance": self.instance, "execution_run_id": self.run_id,
            "pid": os.getpid(), "birth": self.birth, "at": self.clock(),
            "state": state, "last_driver_restart": self.last_restart,
            "business_state": self.business_state, "recovery_retry": self.recovery_retry,
            "driver_restart_retry": self.driver_restart_retry,
            "budget_settlement_requested": self.budget_settlement_requested,
            "crash_tracker": self.crash_tracker, "notification_error": self.notification_error,
            "notifications_delivered": self.notifications_delivered, "mode": self.mode, **facts,
        }
        atomic_json(self.marker, value)
        if state == "terminal":
            try:
                self.store.release_workspace_if_quiescent(
                    self.instance, self.root, state=self.business_state or "failed", watchdog_terminal=True,
                )
            except Exception:
                pass
        return value

    def suppressed(self) -> bool:
        path = self.root / "desktop-watchdog-control.json"
        if not path.exists():
            return False
        value = read_json(path, limit=65536)
        if value.get("instance") != self.instance or type(value.get("suppressed")) is not bool:
            raise ValueError("Invalid watchdog suppression control")
        return value["suppressed"]

    def driver_identity(self) -> tuple[bool | None, dict[str, Any] | None]:
        """Observe driver liveness solely via kernel DriverLease flock + wf_driver_history in state.sqlite3."""
        obs = read_driver_observation_readonly(self.root, self.run_id)
        hist = obs.get("driver_history") if isinstance(obs.get("driver_history"), Mapping) else None
        def _hist_birth(d: Mapping[str, Any]) -> str:
            if isinstance(d.get("birth"), str) and d["birth"]:
                return d["birth"]
            boot, ticks = d.get("boot_id"), d.get("start_ticks")
            return f"{boot}:{ticks}" if boot and ticks is not None else str(ticks or "")

        if obs.get("lease_held") or is_driver_lease_held(self.root):
            if hist is not None:
                return True, {**dict(hist), "run_id": self.run_id, "birth": _hist_birth(hist)}
            return True, {"run_id": self.run_id, "pid": 0, "birth": "lease-held", "driver_epoch": obs.get("driver_epoch", 0)}
        if not hist:
            return None, None
        birth = _hist_birth(hist)
        health = {**dict(hist), "run_id": self.run_id, "birth": birth}
        if driver_namespace_match(health) is False:
            return None, health
        state = process_identity_state(health.get("pid") if type(health.get("pid")) is int else None, birth if isinstance(birth, str) else None)
        return state, health

    def _notification(self, notification: dict[str, Any]) -> None:
        try:
            self.accept_notification(self.root, notification)
            self.notification_error = None
        except Exception as error:
            self.notification_error = {
                "notification_id": notification.get("notification_id"),
                "type": type(error).__name__, "detail": str(error)[:3000],
            }
            raise

    def _driver_loss(self, summary: Mapping[str, Any], health: Mapping[str, Any]) -> dict[str, Any]:
        identity = {
            "run_id": self.run_id, "generation": summary["generation"],
            "driver_epoch": health.get("driver_epoch", 0),
            "pid": health.get("pid"), "birth": health.get("birth"),
        }
        notification = {
            "notification_id": f"driver-lost:{self.run_id}:{identity['driver_epoch']}:{identity['pid']}:{identity['birth']}",
            "run_id": self.run_id, "generation": summary["generation"], "kind": "driver_lost",
            "payload": {"driver": identity, "health": dict(health)},
        }
        self.accept_notification(self.root, notification)
        return identity

    def _systemd_auto_restart_pending(self) -> bool:
        if not isinstance(self.supervisor, PersistentSupervisor) or self.supervisor.platform != "Linux":
            return False
        unit = f"modport-{self.instance}.service"
        if not (self.store.root / "supervision" / unit).exists():
            return False
        try:
            output = self.supervisor._run(self.supervisor._systemctl("show", unit, "--property=ActiveState", "--property=SubState"))
            facts = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
            return facts.get("ActiveState") == "deactivating" or (
                facts.get("ActiveState") == "activating" and facts.get("SubState") in {"auto-restart", "start-pre", "start"}
            )
        except Exception:
            return False

    def _resolve_business_progress_key(self, summary: Mapping[str, Any]) -> list[Any]:
        """Return the sole valid business progress key (settled tickets), NEVER (generation, revision)."""
        if "business_progress" in summary and isinstance(summary["business_progress"], (list, tuple)):
            return [list(item) if isinstance(item, (list, tuple)) else item for item in summary["business_progress"]]
        db_key = [[tid, rev] for tid, rev in read_business_progress_key_readonly(self.root, self.run_id)]
        if db_key:
            return db_key
        return business_progress_key(summary)

    def step(self) -> dict[str, Any]:
        if self.suppressed():
            self.mode = "suppressed"
            return self.publish("terminal", reason="user_suppressed")
        delivered = self.sdk.deliver_notifications(self._notification, owner=self.owner, lease_seconds=30, retry_delay=1, limit=32)
        self.notifications_delivered += delivered
        summary = self.sdk.get_run_summary(self.run_id)
        if summary["run_id"] != self.run_id:
            raise ValueError("SDK watchdog observation belongs to another Run")
        self.business_state = summary["state"]
        if summary["state"] in {"succeeded", "cancelled"}:
            return self.publish("terminal", business_state=summary["state"])
        deadline = self.header.get("deadline_epoch")
        if type(deadline) not in {int, float} or not math.isfinite(deadline):
            raise ValueError("Watchdog requires the original finite Run deadline")
        exhausted = self.clock() >= deadline or read_sdk_token_budget_readonly(self.root, self.run_id)["exhausted"]
        self.publish()
        if exhausted and summary["state"] == "failed":
            return self.publish("terminal", reason="original_budget_exhausted", business_state="failed")

        raw_sdk_status = summary.get("sdk_workflow_status", summary["state"])
        open_waits = summary.get("open_waits") or []
        if raw_sdk_status in {"waiting", "parked_action_required"} or open_waits:
            self.mode = "blocked"
            return self.publish(reason="open_coordination_wait", business_state=summary["state"])

        alive, health = self.driver_identity()
        self.mode = "recovery" if alive is False else "standby"
        if alive is not False or health is None:
            return self.publish(
                driver_identity="alive" if alive is True else "unknown",
                business_state=summary["state"],
                reason="original_budget_exhausted" if exhausted else None,
            )

        identity = self._driver_loss(summary, health)
        if self.suppressed():
            self.mode = "suppressed"
            return self.publish("terminal", reason="user_suppressed")

        needs_recovery = bool(not exhausted and summary["state"] == "failed")
        if not needs_recovery and self.last_restart == identity:
            return self.publish(reason="driver_restart_already_requested", driver_identity="dead")
        if exhausted and self.budget_settlement_requested:
            return self.publish("terminal", reason="original_budget_exhausted", driver_identity="dead")

        progress_key = self._resolve_business_progress_key(summary)
        progress_changed = self.crash_tracker.get("progress_key") != progress_key
        cand_tracker = (
            {"progress_key": progress_key, "seen_drivers": [], "restarts": 0, "zero_progress_crashes": 0, "cooldown_until": 0.0}
            if progress_changed
            else dict(self.crash_tracker)
        )
        driver_sig = f"epoch:{health.get('driver_epoch', 0)}:{health.get('pid')}:{health.get('birth')}"
        seen_drivers = list(cand_tracker.get("seen_drivers") or ())
        prev_crashes = int(cand_tracker.get("zero_progress_crashes", 0))
        was_initial_unlaunched = False
        if driver_sig not in seen_drivers:
            was_initial_unlaunched = len(seen_drivers) == 0 and prev_crashes == 0
            seen_drivers.append(driver_sig)
            if len(seen_drivers) > 32:
                seen_drivers = seen_drivers[-32:]
            crashes = max(int(cand_tracker.get("restarts", 0)), len(seen_drivers) - 1)
            cand_tracker["seen_drivers"] = seen_drivers
            cand_tracker["zero_progress_crashes"] = crashes
            if crashes >= 3:
                cand_tracker["cooldown_until"] = self.clock() + 1800.0
            elif crashes >= 1:
                cand_tracker["cooldown_until"] = self.clock() + min(300.0, 30.0 * (2 ** min(crashes - 1, 4)))
        crashes = int(cand_tracker.get("zero_progress_crashes", 0))
        cooldown_until = float(cand_tracker.get("cooldown_until", 0.0) or 0.0)

        # Trip circuit breaker BEFORE calling watchdog_recover()/reopen_run() so terminal crashes stay status='failed'.
        if crashes >= 4:
            self.crash_tracker = cand_tracker
            self.mode = "terminal"
            return self.publish("terminal", reason="zero_progress_crash_circuit_breaker", driver_identity="dead", zero_progress_crashes=crashes)
        if exhausted and crashes >= 3:
            self.crash_tracker = cand_tracker
            return self.publish("terminal", reason="original_budget_exhausted", driver_identity="dead")
        if not exhausted and self.clock() < cooldown_until:
            self.crash_tracker = cand_tracker
            return self.publish(
                reason="zero_progress_crash_cooldown" if crashes >= 3 else "driver_restart_deferred",
                driver_identity="dead", zero_progress_crashes=crashes, cooldown_until=cooldown_until,
            )

        local_ws = (self.header.get("request") or {}).get("local_workspace")
        if isinstance(local_ws, dict) and isinstance(local_ws.get("path"), str) and local_ws["path"]:
            try:
                self.store.ensure_workspace_reserved(self.instance, local_ws["path"])
            except (OSError, ValueError) as error:
                self.mode = "terminal"
                return self.publish("terminal", reason="workspace_reservation_conflict", driver_identity="dead", error=str(error)[:2000])

        if needs_recovery:
            observation = {key: summary.get(key) for key in ("state", "generation", "revision")}
            if self.recovery_retry and self.recovery_retry.get("observation") == observation and self.clock() < self.recovery_retry.get("at", 0) and delivered == 0:
                return self.publish(reason="recovery_blocked", driver_identity="dead", recovery=self.recovery_retry.get("result"))
            if self.operations is None:
                from .operations import MigrationOperations
                restore_host_environment(self.store, self.instance)
                self.operations = MigrationOperations()
            recovery = self.operations.watchdog_recover(self.root, self.run_id)
            if not isinstance(recovery, dict) or recovery.get("status") not in {"reopened", "terminal", "blocked"}:
                raise ValueError("Watchdog recovery returned an invalid status")
            if recovery["status"] == "blocked":
                latest = self.sdk.get_run_summary(self.run_id)
                self.business_state = latest["state"]
                self.recovery_retry = {"observation": {k: latest.get(k) for k in ("state", "generation", "revision")}, "at": self.clock() + 30, "result": recovery}
                return self.publish(reason="recovery_blocked", driver_identity="dead", recovery=recovery)
            self.recovery_retry = None
            if recovery["status"] == "terminal":
                self.business_state = self.sdk.get_run_summary(self.run_id)["state"]
                return self.publish("terminal", reason=recovery.get("reason") or recovery["status"], recovery=recovery)
            summary = self.sdk.get_run_summary(self.run_id)
            self.business_state = summary["state"]
            if summary["run_id"] != self.run_id or summary["state"] != "running":
                raise ValueError("Recovered SDK Run is not the same running execution")
            identity["generation"] = summary["generation"]

        if self.last_restart == identity:
            return self.publish(reason="driver_restart_already_requested", driver_identity="dead")
        self.crash_tracker = cand_tracker
        if not exhausted and summary["state"] == "running" and self._systemd_auto_restart_pending():
            return self.publish(reason="systemd_auto_restart_pending", driver_identity="dead")

        retry = self.driver_restart_retry
        if retry and retry.get("identity") == identity and retry.get("status") == "deferred":
            if exhausted:
                return self.publish(reason="original_budget_exhausted", driver_identity="dead")
            if self.clock() < retry["retry_at"]:
                return self.publish(reason="driver_restart_deferred", driver_identity="dead")

        if self.suppressed():
            self.mode = "suppressed"
            return self.publish("terminal", reason="user_suppressed")
        current = self.sdk.get_run_summary(self.run_id)
        alive, current_health = self.driver_identity()
        if (
            current["state"] != "running" or current["generation"] != identity["generation"]
            or alive is not False or not current_health
            or current_health.get("pid") != identity["pid"] or current_health.get("birth") != identity["birth"]
        ):
            return self.publish(reason="restart_observation_changed")
        if not exhausted and self.clock() >= deadline:
            return self.publish(reason="original_budget_exhausted", driver_identity="dead")
        try:
            self.supervisor.launch_driver(self.instance)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            if was_initial_unlaunched and driver_sig in self.crash_tracker.get("seen_drivers", ()):
                self.crash_tracker["seen_drivers"] = [sig for sig in self.crash_tracker["seen_drivers"] if sig != driver_sig]
            failures = (retry.get("failures", 0) if retry and retry.get("identity") == identity else 0) + 1
            self.driver_restart_retry = {
                "identity": identity, "status": "deferred", "failures": failures,
                "observed_at": self.clock(), "retry_at": min(deadline, self.clock() + min(300, 30 * (2 ** min(failures - 1, 4)))),
                "error_type": type(error).__name__, "error": str(error)[:6000],
            }
            return self.publish(reason="driver_restart_deferred", driver_identity="dead")
        if retry and retry.get("identity") == identity and retry.get("status") == "deferred":
            self.driver_restart_retry = {**retry, "status": "resolved", "resolved_at": self.clock()}
        self.last_restart = identity
        self.crash_tracker["restarts"] = int(self.crash_tracker.get("restarts", 0)) + 1
        if exhausted:
            self.budget_settlement_requested = True
        return self.publish(reason="original_budget_settlement_requested" if exhausted else "dead_driver_restarted", driver_identity="dead")


def run_watchdog(
    data_root: str | Path, instance_id: str, *, stop_event: threading.Event | None = None,
    poll_seconds: float = 1.0, sdk_factory: Any = _ReadonlyWatchdogSDK,
    operations: Any = None, supervisor: Any = None, accept_notification: Any = None,
) -> int:
    if isinstance(poll_seconds, bool) or not math.isfinite(poll_seconds) or poll_seconds <= 0:
        raise ValueError("watchdog poll interval must be positive and finite")
    store = DesktopState(data_root)
    store.get(instance_id)
    root = store.run_dir(instance_id)
    sdk = None
    watchdog = None
    stop_event = stop_event or threading.Event()
    try:
        state_db = sdk_state_db_path(root)
        if state_db.is_symlink() or not state_db.is_file():
            raise ValueError("Watchdog requires existing SDK store: .modport/sdk/state.sqlite3")
        require_compatible_storage(root)
        sdk = sdk_factory(state_db, None)
        watchdog = DesktopWatchdog(store, instance_id, sdk, operations=operations, supervisor=supervisor, accept_notification=accept_notification)
        while not stop_event.is_set():
            if watchdog.step()["state"] == "terminal":
                if callable(getattr(watchdog.supervisor, "disable_terminal_watchdog_unit", None)):
                    watchdog.supervisor.disable_terminal_watchdog_unit(instance_id)
                return 0
            stop_event.wait(poll_seconds)
        if watchdog.suppressed():
            watchdog.mode = "suppressed"
            watchdog.publish("terminal", reason="user_suppressed")
            if callable(getattr(watchdog.supervisor, "disable_terminal_watchdog_unit", None)):
                watchdog.supervisor.disable_terminal_watchdog_unit(instance_id)
        else:
            watchdog.mode = "stopped"
            watchdog.publish("stopped", reason="service_stopped")
        return 0
    except BaseException as error:
        if watchdog is not None:
            watchdog.publish("failed", error=str(error)[:6000], error_type=type(error).__name__)
        else:
            atomic_json(root / "desktop-watchdog-state.json", {
                "instance": instance_id, "pid": os.getpid(), "birth": process_birth(os.getpid()),
                "at": time.time(), "state": "failed", "error": str(error)[:6000], "error_type": type(error).__name__,
            })
        store.update_launch(instance_id, error="Independent watchdog failed: " + str(error)[:6000])
        raise
    finally:
        if sdk is not None:
            sdk.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Independently supervise one registered ModPort desktop instance")
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    args = parser.parse_args(argv)
    stop = threading.Event()
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
    return run_watchdog(args.data_root, args.instance, stop_event=stop, poll_seconds=args.poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
