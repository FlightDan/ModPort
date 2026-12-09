"""Host systemd start/stop receipt paths, wf_driver_history registration adapter, and cgroup proofs."""

from __future__ import annotations

from collections.abc import Mapping
import errno
import json
import math
import os
from pathlib import Path
import subprocess
from typing import Any
from urllib.parse import quote

from .evidence import read_json
from .lifecycle import read_driver_observation_readonly
from .run_monitor import pid_namespace

HOST_STOP_PROPERTIES = (
    "MainPID", "ExecMainPID", "ActiveState", "SubState",
    "KillMode", "ControlGroup", "ExecMainStartTimestampMonotonic",
    "ExecMainExitTimestampMonotonic", "InvocationID",
)


def _proc_mount_matches_namespace(namespace: str) -> bool:
    try:
        return os.readlink("/proc/self/ns/pid") == namespace and os.readlink("/proc/1/ns/pid") == namespace
    except OSError:
        return False


def driver_registration_from_sdk(root: str | Path, run_id: str | None = None) -> dict[str, Any] | None:
    """Derive host driver registration dict from state.sqlite3 wf_driver_history."""
    obs = read_driver_observation_readonly(root, run_id)
    hist = obs.get("driver_history")
    if not isinstance(hist, Mapping):
        return None
    pid = hist.get("pid")
    ticks = hist.get("start_ticks")
    ns = hist.get("pid_namespace")
    if type(pid) is not int or pid <= 0 or type(ticks) is not int or ticks < 0 or not isinstance(ns, str) or not ns:
        return None
    return {
        "pid": pid,
        "namespace": ns,
        "source": "wf_driver_history",
        "birth_identity": {"pid": pid, "namespace": ns, "start_ticks": ticks},
    }


def _driver_state(registration: Any) -> tuple[str, str]:
    """Prove death in the registered namespace, retaining PID birth binding."""
    birth = registration.get("birth_identity") if isinstance(registration, dict) else None
    namespace = registration.get("namespace") if isinstance(registration, dict) else None
    pid = registration.get("pid") if isinstance(registration, dict) else None
    if namespace is None or namespace != pid_namespace() or not _proc_mount_matches_namespace(namespace):
        return "unknown", "driver_pid_namespace_unverified"
    if (
        type(pid) is not int or pid <= 0 or not isinstance(birth, dict)
        or birth.get("pid") != pid or birth.get("namespace") != namespace
        or type(birth.get("start_ticks")) is not int or birth["start_ticks"] < 0
    ):
        return "unknown", "driver_birth_identity_unavailable"
    if pid == os.getpid():
        return "alive", "current_driver_process"
    try:
        with open(f"/proc/{pid}/stat", "rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            return "unknown", "driver_process_stat_unrecognized"
        fields = raw.rsplit(b")", 1)[1].split()
        if int(fields[19]) != birth["start_ticks"]:
            return "dead", "registered_driver_birth_replaced"
        if fields[0] in {b"Z", b"X"}:
            return "dead", "registered_driver_exited"
        return "alive", "registered_driver_alive"
    except (IndexError, ValueError):
        return "unknown", "driver_process_stat_unrecognized"
    except OSError as error:
        try:
            os.kill(pid, 0)
        except OSError as probe:
            if probe.errno == errno.ESRCH:
                return "dead", "registered_driver_not_found"
        return "unknown", f"driver_process_inaccessible:{type(error).__name__}:{error}"


def _exact(identity: Any, execution: Any) -> bool:
    return (
        isinstance(identity, dict) and execution is not None
        and identity.get("execution_id") == execution.execution_id
        and identity.get("attempt") == execution.attempt
        and identity.get("fence") == execution.fence
    )


def host_stop_receipt_path(root: Path | str, run_id: str, boot: str, pid: int, start_ticks: int) -> Path:
    return Path(root) / "artifacts" / "monitor" / "host-driver-stops" / quote(run_id, safe="") / f"{boot}-{pid}-{start_ticks}.json"


def host_start_receipt_path(root: Path | str, run_id: str, boot: str, pid: int, start_ticks: int) -> Path:
    return Path(root) / "artifacts" / "monitor" / "host-driver-starts" / quote(run_id, safe="") / f"{boot}-{pid}-{start_ticks}.json"


def host_start_receipt_proof(root: Path | str, header: dict[str, Any], registration: dict[str, Any], receipt: Any) -> dict[str, Any] | None:
    """Bind an observed systemd main process to its exact SDK driver birth."""
    try:
        if not isinstance(receipt, dict):
            return None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        birth = registration["birth_identity"]
        unit = "modport-" + Path(root).name + ".service"
        if (
            receipt.get("run_id") != header["run_id"] or receipt.get("instance") != Path(root).name
            or receipt.get("unit") != unit or receipt.get("boot_id") != boot
            or any((receipt.get("registration") or {}).get(k) != registration.get(k) for k in ("pid", "namespace", "birth_identity"))
        ):
            return None
        if receipt.get("schema") == "modport.host-driver-start.v1":
            facts, marker = receipt["facts"], receipt["driver_marker"]
            if (
                marker.get("execution_run_id") != header["run_id"] or marker.get("instance") != Path(root).name
                or marker.get("pid") != registration["pid"] or marker.get("pid_namespace") != registration["namespace"]
                or marker.get("birth") != f"{boot}:{birth['start_ticks']}" or receipt.get("observed_birth") != marker.get("birth")
                or facts.get("ActiveState") != "active" or facts.get("SubState") != "running"
                or facts.get("KillMode") != "control-group" or Path(facts["ControlGroup"]).name != unit
                or int(facts["MainPID"]) != registration["pid"] or int(facts["ExecMainPID"]) != registration["pid"]
                or not (birth["start_ticks"] * 1_000_000 // os.sysconf("SC_CLK_TCK") <= int(facts["ExecMainStartTimestampMonotonic"]) <= receipt["captured_monotonic_us"])
                or not facts.get("InvocationID")
            ):
                return None
            return {"source": "observed_systemd_main_process", "invocation_id": facts["InvocationID"], "facts": facts}
        if receipt.get("schema") != "modport.host-driver-start-observation.v1":
            return None
        source = receipt["observation"]
        driver = source["components"]["driver"]
        facts = dict(line.split("=", 1) for line in driver["unit"].splitlines() if "=" in line)
        observed, marker_at = source["at"], driver["at"]
        finished = source.get("finished_at", observed)
        if (
            source.get("run_id") != header["run_id"] or driver.get("execution_run_id") != header["run_id"]
            or driver.get("pid") != registration["pid"] or driver.get("birth") != f"{boot}:{birth['start_ticks']}"
            or driver.get("observed_birth") != driver["birth"]
            or facts.get("ActiveState") != "active" or facts.get("SubState") != "running"
            or int(facts["MainPID"]) != registration["pid"]
            or not all(type(v) in {int, float} and math.isfinite(v) for v in (observed, marker_at, finished))
            or not marker_at <= observed <= finished
            or not isinstance(receipt.get("source_path"), str) or not Path(receipt["source_path"]).is_absolute()
        ):
            return None
        return {
            "source": "retained_host_start_observation", "source_path": receipt["source_path"],
            "observed_from": marker_at, "observed_until": finished, "observed_at": observed, "facts": facts,
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def host_stop_receipt_proof(root: Path | str, header: dict[str, Any], registration: dict[str, Any], receipt: Any) -> dict[str, Any] | None:
    """Validate a host stop record independently of SDK cancellation receipts."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        birth = registration["birth_identity"]
        marker, before, after = receipt["driver_marker"], receipt["before"], receipt["after"]
        unit = "modport-" + Path(root).name + ".service"
        started, exited, pid = int(before["ExecMainStartTimestampMonotonic"]), int(after["ExecMainExitTimestampMonotonic"]), registration["pid"]
        start_proof = host_start_receipt_proof(root, header, registration, {**receipt, "schema": "modport.host-driver-start.v1", "facts": before})
        if (
            receipt.get("schema") != "modport.host-driver-stop.v1" or start_proof is None
            or receipt.get("run_id") != header["run_id"] or receipt.get("instance") != Path(root).name or receipt.get("unit") != unit
            or receipt.get("boot_id") != boot or marker.get("execution_run_id") != header["run_id"]
            or marker.get("instance") != Path(root).name or marker.get("pid") != pid or birth.get("pid") != pid
            or marker.get("pid_namespace") != registration.get("namespace") or birth.get("namespace") != registration.get("namespace")
            or marker.get("birth") != f"{boot}:{birth['start_ticks']}"
            or before.get("ActiveState") != "active" or before.get("SubState") != "running" or before.get("KillMode") != "control-group"
            or int(before["MainPID"]) != pid or int(before["ExecMainPID"]) != pid or Path(before["ControlGroup"]).name != unit
            or (after.get("ActiveState"), after.get("SubState")) not in {("inactive", "dead"), ("failed", "failed")}
            or after.get("KillMode") != "control-group" or after.get("ControlGroup") != ""
            or after.get("MainPID") != "0" or int(after["ExecMainPID"]) != pid
            or int(after["ExecMainStartTimestampMonotonic"]) != started or exited <= started
            or not before.get("InvocationID") or after.get("InvocationID") != before["InvocationID"]
        ):
            return None
        return {
            "source": "persistent_host_supervisor_control_group_empty", "state": "confirmed",
            "captured_at": receipt["captured_at"], "unit": unit, "before": before, "facts": after, "sdk_cleanup_status": "unknown",
        }
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _registered_tree_dead(processes: Any, execution: Any) -> bool:
    if not isinstance(processes, list) or execution is None:
        return False
    expected_roles = {"driver", "supervisor", "worker"}
    by_role: dict[str, dict[str, Any]] = {}
    for row in processes:
        if not isinstance(row, dict) or not _exact(row, execution):
            return False
        role, reg = row.get("process_id"), row.get("registration")
        if role not in expected_roles or role in by_role or not isinstance(reg, dict):
            return False
        by_role[role] = reg
    return set(by_role) == expected_roles and all(_driver_state(by_role[r])[0] == "dead" for r in ("driver", "supervisor", "worker"))


def _missing_worker_ready_cleanup(observation: Any, execution: Any) -> dict[str, Any] | None:
    try:
        if not isinstance(observation, dict) or execution is None or observation.get("current") is not True or not _exact(observation.get("identity"), execution):
            return None
        processes = observation.get("processes")
        if not isinstance(processes, list):
            return None
        by_role: dict[str, dict[str, Any]] = {}
        for row in processes:
            if not isinstance(row, dict) or not _exact(row, execution):
                return None
            role, reg = row.get("process_id"), row.get("registration")
            if role not in {"driver", "supervisor"} or role in by_role or not isinstance(reg, dict):
                return None
            by_role[role] = reg
        if set(by_role) != {"driver", "supervisor"}:
            return None
        drv_reg, sup_reg = by_role["driver"], by_role["supervisor"]
        ns, src = drv_reg.get("namespace"), drv_reg.get("source")
        if not isinstance(ns, str) or not ns or sup_reg.get("namespace") != ns or not isinstance(src, str) or not src or sup_reg.get("source") != src:
            return None
        if any(_driver_state(by_role[r])[0] != "dead" for r in ("driver", "supervisor")):
            return None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        notes = ((observation.get("diagnostics") or {}).get("notes")) or []
        if not isinstance(notes, list):
            return None
        matched = None
        for note in notes:
            if not isinstance(note, dict) or not _exact(note.get("identity"), execution) or note.get("phase") != "worker_ready":
                continue
            if note.get("truncated"):
                return None
            ev = note.get("evidence")
            w_pid = ev.get("worker_pid") if isinstance(ev, dict) else None
            env = ev.get("observed_budget_envelope") if isinstance(ev, dict) else None
            cp = env.get("checkpoint") if isinstance(env, dict) else None
            if (
                type(w_pid) is not int or w_pid <= 0 or not isinstance(cp, dict)
                or cp.get("domain_id") != f"linux-boot:{boot}"
                or type(cp.get("elapsed_at")) not in {int, float} or not math.isfinite(float(cp["elapsed_at"]))
            ):
                return None
            candidate = (w_pid, float(cp["elapsed_at"]), str(cp["domain_id"]))
            if matched is not None and matched != candidate:
                return None
            matched = candidate
        if matched is None or not _proc_mount_matches_namespace(ns):
            return None
        worker_pid, elapsed_at, domain_id = matched
        try:
            os.kill(worker_pid, 0)
            return None
        except OSError as probe:
            if probe.errno != errno.ESRCH:
                return None
        return {"worker_pid": worker_pid, "domain_id": domain_id, "min_stop_monotonic_us": math.ceil(elapsed_at * 1_000_000), "registered_processes": ["driver", "supervisor"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _supervision_unit_file(root: Path, unit: str) -> Path | None:
    for parent in (root.parent, root.parent.parent):
        cand = parent / "supervision" / unit
        if cand.is_file() and not cand.is_symlink():
            return cand
    return None


def _stopped_host_cleanup(
    root: Path | str, header: dict[str, Any], registration: dict[str, Any] | None = None, *,
    processes: Any = (), execution: Any = None, observation: Any = None,
) -> dict[str, Any] | None:
    """Confirm host systemd cgroup containment after driver exit without claiming SDK cleanup."""
    try:
        root_path = Path(root)
        if not isinstance(header, dict):
            return None
        if registration is None:
            registration = driver_registration_from_sdk(root_path, header.get("run_id"))
        if not isinstance(registration, dict):
            return None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        birth = registration["birth_identity"]
        pid, ticks = registration["pid"], birth["start_ticks"]
        if type(pid) is not int or pid <= 0 or birth.get("pid") != pid or birth.get("namespace") != registration.get("namespace") or type(ticks) is not int or ticks < 0:
            return None

        proc_list = list(processes) if isinstance(processes, (list, tuple)) else []
        missing_ready = None
        if not _registered_tree_dead(proc_list, execution):
            missing_ready = _missing_worker_ready_cleanup(observation, execution)
            if missing_ready is None:
                return None
        reg_summaries = [{"process_id": r["process_id"], "pid": r["registration"]["pid"]} for r in proc_list]

        stop_path = host_stop_receipt_path(root_path, header["run_id"], boot, pid, ticks)
        if stop_path.is_file() and not stop_path.is_symlink():
            proof = host_stop_receipt_proof(root_path, header, registration, read_json(stop_path))
            if proof is not None and missing_ready is None:
                return {**proof, "registered_processes": reg_summaries}

        start_path = host_start_receipt_path(root_path, header["run_id"], boot, pid, ticks)
        if not start_path.is_file() or start_path.is_symlink():
            return None
        start_proof = host_start_receipt_proof(root_path, header, registration, read_json(start_path))
        if start_proof is None or not start_proof.get("invocation_id"):
            return None
        start_facts, inv_id = start_proof["facts"], str(start_proof["invocation_id"])
        started_us = int(start_facts["ExecMainStartTimestampMonotonic"])

        unit = "modport-" + root_path.name + ".service"
        unit_file = _supervision_unit_file(root_path, unit)
        if unit_file is None or "KillMode=control-group" not in unit_file.read_text(encoding="utf-8"):
            return None

        completed = subprocess.run(["systemctl", "--user", "show", unit, *(f"--property={p}" for p in HOST_STOP_PROPERTIES)], text=True, capture_output=True, timeout=10, check=False)
        if completed.returncode != 0:
            return None
        after = dict(line.split("=", 1) for line in completed.stdout.splitlines() if "=" in line)
        if (after.get("ActiveState"), after.get("SubState")) not in {("inactive", "dead"), ("failed", "failed")} or after.get("ControlGroup", "") != "" or after.get("MainPID") != "0":
            return None

        if (
            after.get("KillMode") == "control-group" and after.get("InvocationID") == inv_id
            and after.get("ExecMainPID", "").isdigit() and int(after["ExecMainPID"]) == pid
            and after.get("ExecMainStartTimestampMonotonic", "").isdigit() and int(after["ExecMainStartTimestampMonotonic"]) == started_us
            and after.get("ExecMainExitTimestampMonotonic", "").isdigit() and int(after["ExecMainExitTimestampMonotonic"]) > started_us
        ):
            exited_us = int(after["ExecMainExitTimestampMonotonic"])
            if missing_ready is not None and exited_us < missing_ready["min_stop_monotonic_us"]:
                return None
            out: dict[str, Any] = {
                "source": "persistent_host_supervisor_control_group_empty", "state": "confirmed",
                "unit": unit, "before": start_facts, "facts": after, "sdk_cleanup_status": "unknown",
                "registered_processes": reg_summaries,
            }
            if missing_ready is not None:
                out["missing_worker_ready"] = missing_ready
            return out

        j_proc = subprocess.run(["journalctl", "--user", "-o", "json", f"UNIT={unit}", f"INVOCATION_ID={inv_id}"], text=True, capture_output=True, timeout=10, check=False)
        if j_proc.returncode != 0 or not j_proc.stdout.strip():
            return None
        boot_nodash = boot.replace("-", "")
        birth_us = ticks * 1_000_000 // os.sysconf("SC_CLK_TCK")
        start_stamps: list[int] = []
        stop_stamps: list[int] = []
        for raw_line in j_proc.stdout.splitlines():
            if not raw_line.strip():
                continue
            row = json.loads(raw_line)
            ts_raw = row.get("__MONOTONIC_TIMESTAMP") if isinstance(row, dict) else None
            if (
                not isinstance(row, dict) or row.get("_BOOT_ID") != boot_nodash
                or str(row.get("_PID")) != "1" or row.get("UNIT") != unit
                or row.get("INVOCATION_ID") != inv_id or row.get("JOB_RESULT") != "done"
                or not isinstance(ts_raw, str) or not ts_raw.isdigit()
            ):
                continue
            if row.get("JOB_TYPE") == "start":
                start_stamps.append(int(ts_raw))
            elif row.get("JOB_TYPE") == "stop":
                stop_stamps.append(int(ts_raw))
        if not start_stamps or not stop_stamps:
            return None
        min_start, max_stop = min(start_stamps), max(stop_stamps)
        if min_start < max(birth_us, started_us) or max_stop <= min_start:
            return None
        if missing_ready is not None and max_stop < missing_ready["min_stop_monotonic_us"]:
            return None
        out_j: dict[str, Any] = {
            "source": "persistent_host_supervisor_journal_stop_job_done", "state": "confirmed",
            "unit": unit, "invocation_id": inv_id, "sdk_cleanup_status": "unknown",
            "registered_processes": reg_summaries,
        }
        if missing_ready is not None:
            out_j["missing_worker_ready"] = missing_ready
        return out_j
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
