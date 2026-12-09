"""Host systemd start/stop receipt paths and cgroup containment proof helpers."""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

HOST_STOP_PROPERTIES = (
    "MainPID",
    "ExecMainPID",
    "ActiveState",
    "SubState",
    "KillMode",
    "ControlGroup",
    "ExecMainStartTimestampMonotonic",
    "ExecMainExitTimestampMonotonic",
    "InvocationID",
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
            receipt.get("run_id") != header["run_id"]
            or receipt.get("instance") != Path(root).name
            or receipt.get("unit") != unit
            or receipt.get("boot_id") != boot
            or any((receipt.get("registration") or {}).get(k) != registration.get(k) for k in ("pid", "namespace", "birth_identity"))
        ):
            return None
        if receipt.get("schema") == "modport.host-driver-start.v1":
            facts, marker = receipt["facts"], receipt["driver_marker"]
            if (
                marker.get("execution_run_id") != header["run_id"]
                or marker.get("instance") != Path(root).name
                or marker.get("pid") != registration["pid"]
                or marker.get("pid_namespace") != registration["namespace"]
                or marker.get("birth") != f"{boot}:{birth['start_ticks']}"
                or receipt.get("observed_birth") != marker.get("birth")
                or facts.get("ActiveState") != "active"
                or facts.get("SubState") != "running"
                or facts.get("KillMode") != "control-group"
                or Path(facts["ControlGroup"]).name != unit
                or int(facts["MainPID"]) != registration["pid"]
                or int(facts["ExecMainPID"]) != registration["pid"]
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
            source.get("run_id") != header["run_id"]
            or driver.get("execution_run_id") != header["run_id"]
            or driver.get("pid") != registration["pid"]
            or driver.get("birth") != f"{boot}:{birth['start_ticks']}"
            or driver.get("observed_birth") != driver["birth"]
            or facts.get("ActiveState") != "active"
            or facts.get("SubState") != "running"
            or int(facts["MainPID"]) != registration["pid"]
            or not all(type(v) in {int, float} and math.isfinite(v) for v in (observed, marker_at, finished))
            or not marker_at <= observed <= finished
            or not isinstance(receipt.get("source_path"), str)
            or not Path(receipt["source_path"]).is_absolute()
        ):
            return None
        return {
            "source": "retained_host_start_observation",
            "source_path": receipt["source_path"],
            "observed_from": marker_at,
            "observed_until": finished,
            "observed_at": observed,
            "facts": facts,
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
            receipt.get("schema") != "modport.host-driver-stop.v1"
            or start_proof is None
            or receipt.get("run_id") != header["run_id"]
            or receipt.get("instance") != Path(root).name
            or receipt.get("unit") != unit
            or receipt.get("boot_id") != boot
            or marker.get("execution_run_id") != header["run_id"]
            or marker.get("instance") != Path(root).name
            or marker.get("pid") != pid
            or birth.get("pid") != pid
            or marker.get("pid_namespace") != registration.get("namespace")
            or birth.get("namespace") != registration.get("namespace")
            or marker.get("birth") != f"{boot}:{birth['start_ticks']}"
            or before.get("ActiveState") != "active"
            or before.get("SubState") != "running"
            or before.get("KillMode") != "control-group"
            or int(before["MainPID"]) != pid
            or int(before["ExecMainPID"]) != pid
            or Path(before["ControlGroup"]).name != unit
            or (after.get("ActiveState"), after.get("SubState")) not in {("inactive", "dead"), ("failed", "failed")}
            or after.get("KillMode") != "control-group"
            or after.get("ControlGroup") != ""
            or after.get("MainPID") != "0"
            or int(after["ExecMainPID"]) != pid
            or int(after["ExecMainStartTimestampMonotonic"]) != started
            or exited <= started
            or not before.get("InvocationID")
            or after.get("InvocationID") != before["InvocationID"]
        ):
            return None
        return {
            "source": "persistent_host_supervisor_control_group_empty",
            "state": "confirmed",
            "captured_at": receipt["captured_at"],
            "unit": unit,
            "before": before,
            "facts": after,
            "sdk_cleanup_status": "unknown",
        }
    except (OSError, ValueError, KeyError, TypeError):
        return None
