"""Persistent host supervision of an exact registered desktop migration Run."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import csv
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import time
from typing import Any
from xml.etree import ElementTree as ET

from .desktop_state import (
    TERMINAL,
    DesktopState,
    _watchdog_terminal_or_suppressed,
    managed_instance_id,
    note_desktop_error,
    publish_snapshot_safely,
    read_json,
)
from .evidence import atomic_json
from .lifecycle import read_driver_observation_readonly
from . import platform_runtime
from .run_monitor import pid_namespace, read_run_availability
from .runner import DriverLeaseBusyError, is_driver_lease_held
from .user_paths import configured_path

HOST_ENV_KEYS = frozenset({
    "PATH", "Path", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE",
    "TERM", "TMPDIR", "TMP", "TEMP", "NO_COLOR", "XDG_DATA_HOME", "MODPORT_OPENCODE_BIN",
    "MODPORT_DATA_ROOT", "MODPORT_OUTPUT_ROOT", "MODPORT_SKILL_STORE", "MODPORT_ARCHIVE_ROOT",
    "MODPORT_STORAGE_ROOT", "MODPORT_SDK_STORAGE_LIMIT_MIB", "MODPORT_SDK_STORAGE_SAFETY_MIB",
    "MODPORT_RUN_STORAGE_LIMIT_MIB", "MODPORT_STORAGE_MIN_FREE_MIB", "MODPORT_ENV_FILE",
    "OPENCODE_BIN", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_ORGANIZATION",
    "OPENAI_PROJECT_ID", "OPENAI_PROJECT", "BAILIAN_BASE_URL", "BAILIAN_API_KEY",
    "SystemRoot", "WINDIR", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "JAVA_HOME",
})
_HOST_PATH_OVERRIDES = frozenset({
    "MODPORT_DATA_ROOT", "MODPORT_OUTPUT_ROOT", "MODPORT_STORAGE_ROOT",
    "MODPORT_SKILL_STORE", "MODPORT_ARCHIVE_ROOT",
})


def save_host_environment(store: DesktopState, instance_id: str, environment: Mapping[str, str] | None = None) -> Path:
    from .desktop_model_settings import provider_environment_key
    from .platform_files import assert_host_owned, atomic_write, make_private_directory

    store.get(instance_id)
    private = make_private_directory(store.root / "host-runtime")
    source = dict(os.environ)
    if environment is not None:
        source.update(environment)
    names = {key.upper(): key for key in HOST_ENV_KEYS}
    names["PATH"] = "PATH"
    values = {
        names.get(key.upper(), key): str(value)
        for key, value in source.items()
        if key.upper() in names or provider_environment_key(key)
    }
    for key in _HOST_PATH_OVERRIDES:
        if values.get(key):
            values[key] = str(configured_path(values[key]))
    encoded = json.dumps(values, ensure_ascii=False).encode("utf-8")
    if len(encoded) > 65536:
        raise ValueError("Private host environment exceeds its size limit")
    destination = private / (instance_id + ".json")
    atomic_write(destination, encoded, mode=0o600)
    assert_host_owned(destination)
    return destination


def _load_validated_host_environment(private: Path, path: Path) -> dict[str, str]:
    from .desktop_model_settings import provider_environment_key
    from .platform_files import assert_host_owned, safe_open

    assert_host_owned(private)
    assert_host_owned(path)
    descriptor = safe_open(private, path.name)
    with os.fdopen(descriptor, "rb") as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError("Private host environment exceeds its size limit")
    values = json.loads(data)
    if (
        not isinstance(values, dict)
        or any(key not in HOST_ENV_KEYS and not provider_environment_key(key) for key in values)
        or any(not isinstance(value, str) or "\0" in value for value in values.values())
    ):
        raise ValueError("Invalid private host environment snapshot")
    return values


def _read_saved_host_environment(store: DesktopState, instance_id: str) -> dict[str, str]:
    store.get(instance_id)
    private = store.root / "host-runtime"
    path = private / (instance_id + ".json")
    if not private.is_dir() or private.is_symlink() or not path.is_file() or path.is_symlink():
        return {}
    return dict(_load_validated_host_environment(private, path))


def restore_host_environment(store: DesktopState, instance_id: str) -> dict[str, str]:
    from .desktop_model_settings import provider_environment_key

    store.get(instance_id)
    private = store.root / "host-runtime"
    values = _load_validated_host_environment(private, private / (instance_id + ".json"))
    for key in list(os.environ):
        if key in HOST_ENV_KEYS or provider_environment_key(key):
            os.environ.pop(key, None)
    os.environ.update(values)
    from .opencode_provider import ENV_FILE_ENV, load_provider_env_file

    if values.get(ENV_FILE_ENV):
        load_provider_env_file(values[ENV_FILE_ENV], override=False)
    elif ENV_FILE_ENV in values and not values[ENV_FILE_ENV].strip():
        pass
    elif not any(k in values for k in ("OPENAI_API_KEY", "BAILIAN_API_KEY", "MODPORT_DESKTOP_PROVIDER_CONFIG")):
        load_provider_env_file(override=False)
    return values


def _driver_marker_from_history(instance_id: str, run_id: str, hist: Mapping[str, Any]) -> dict[str, Any] | None:
    pid = hist.get("pid")
    ticks = hist.get("start_ticks")
    boot = hist.get("boot_id")
    ns = hist.get("pid_namespace")
    birth = hist.get("birth") or (f"{boot}:{ticks}" if boot and ticks is not None else (str(ticks) if ticks is not None else None))
    if type(pid) is not int or pid <= 0 or not isinstance(birth, str) or not birth or (ns is not None and not isinstance(ns, str)):
        return None
    return {
        "instance": instance_id,
        "execution_run_id": run_id,
        "pid": pid,
        "birth": birth,
        "pid_namespace": ns,
        "at": float(hist.get("acquired_at") or time.time()),
    }


class PersistentSupervisor:
    def __init__(self, state: DesktopState, *, platform_name: str | None = None, execute: Any = subprocess.run):
        self.state = state
        self.platform = platform_name or platform.system()
        self.execute = execute
        self.user = self.platform == "Linux" and hasattr(os, "geteuid") and os.geteuid() != 0

    def _systemctl(self, *args: str) -> list[str]:
        return ["systemctl", *(["--user"] if self.user else []), *args]

    def _run(self, argv: list[str]) -> str:
        result = self.execute(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or f"{argv[0]} failed")[-3000:].strip())
        return result.stdout

    def check(self) -> tuple[bool, str]:
        if self.platform == "Linux":
            if not shutil.which("systemctl"):
                return False, "systemd is required for a durable migration driver"
            try:
                self._run(self._systemctl("show-environment"))
                return True, "systemd persistent service supervision is available"
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                return False, str(error)
        if self.platform == "Windows":
            if not shutil.which("schtasks"):
                return False, "Windows Task Scheduler is unavailable"
            try:
                self._run(["schtasks", "/Query", "/FO", "CSV", "/NH"])
                return True, "Windows Task Scheduler is available; native acceptance pending"
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                return False, str(error)
        return False, "This desktop package supports Windows and Linux supervision"

    def command(self, instance_id: str) -> list[str]:
        return self._command(instance_id, "desktop_driver")

    def watchdog_command(self, instance_id: str) -> list[str]:
        return self._command(instance_id, "watchdog_process")

    def _command(self, instance_id: str, module: str) -> list[str]:
        self.state.get(instance_id)
        source = str(Path(__file__).resolve().parents[1])
        code = "import sys; sys.path.insert(0, " + repr(source) + f"); from modport.{module} import main; raise SystemExit(main())"
        return [sys.executable, "-I", "-c", code, "--data-root", str(self.state.root), "--instance", instance_id]

    @staticmethod
    def _unit_argument(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$").replace("\n", "\\n") + '"'

    def _assert_not_cancelled(self, instance_id: str) -> None:
        root = self.state.run_dir(instance_id)
        run_id = self._run_header(instance_id).get("run_id")
        obs = read_driver_observation_readonly(root, run_id if isinstance(run_id, str) else None)
        if obs.get("status") == "cancelled":
            raise RuntimeError("Instance was cancelled; refusing supervised launch")
        ctrl_path = root / "desktop-watchdog-control.json"
        if ctrl_path.is_file() and not ctrl_path.is_symlink():
            ctrl_doc = read_json(ctrl_path, limit=65536)
            if ctrl_doc.get("instance") == instance_id and ctrl_doc.get("suppressed") is True and ctrl_doc.get("reason") == "user_cancelled":
                raise RuntimeError("Independent watchdog is suppressed by cancellation; refusing supervised launch")

    def launch(self, instance_id: str, *, environment: Mapping[str, str] | None = None) -> dict[str, Any]:
        from .desktop_model_settings import provider_environment_key

        header = self._run_header(instance_id)
        if header.get("watchdog_policy", {}).get("enabled") is False:
            raise RuntimeError("Independent watchdog policy is disabled; full supervised launch requires an enabled policy")
        root = self.state.run_dir(instance_id)
        self._assert_not_cancelled(instance_id)
        saved_env = _read_saved_host_environment(self.state, instance_id)
        names = {key.upper(): key for key in HOST_ENV_KEYS}
        names["PATH"] = "PATH"
        merged_env = dict(saved_env)
        for src_env in (os.environ, environment or {}):
            for key, value in src_env.items():
                if key.upper() in names or provider_environment_key(key):
                    merged_env[names.get(key.upper(), key)] = str(value)
        save_host_environment(self.state, instance_id, merged_env)
        atomic_json(root / "desktop-watchdog-control.json", {"instance": instance_id, "suppressed": False, "reason": "launch", "at": time.time()})

        driver_error: BaseException | None = None
        try:
            result = self._launch_driver(instance_id)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            driver_error = error
            result = {**self._component_identity(instance_id, "driver"), "driver_state": "unconfirmed", "error": str(error)[-3000:], "supervision_ready": False}
        try:
            watchdog = self._launch_component(instance_id, "watchdog")
            if header.get("watchdog_policy", {}).get("enabled") is True and watchdog.get("state") == "running":
                self._require_watchdog(instance_id)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            wd_entry = {**self._component_identity(instance_id, "watchdog"), "state": "unconfirmed", "error": str(error)[-3000:]}
            result["watchdog"] = wd_entry
            result["supervision_ready"] = False
            detail = "Independent watchdog launch was not confirmed: " + str(error)[-3000:]
            if driver_error is not None:
                detail = "Driver launch was not confirmed: " + str(driver_error)[-3000:] + "; " + detail
            self.state.update_supervisor_atomic(
                instance_id,
                lambda cur, lc: cur if (lc == "cancelled" or (cur.get("watchdog") or {}).get("state") == "suppressed") else {**cur, **result, "watchdog": wd_entry, "supervision_ready": False},
                error=detail,
            )
            raise RuntimeError(detail) from error
        result["watchdog"] = watchdog
        if driver_error is not None:
            detail = "Driver launch was not confirmed: " + str(driver_error)[-3000:]
            result["supervision_ready"] = False
            self.state.update_supervisor_atomic(
                instance_id,
                lambda cur, lc: cur if (lc == "cancelled" or (cur.get("watchdog") or {}).get("state") == "suppressed") else {**cur, **result, "watchdog": watchdog, "supervision_ready": False},
                error=detail,
            )
            raise RuntimeError(detail) from driver_error
        ready = header.get("watchdog_policy", {}).get("enabled") is True
        result["supervision_ready"] = ready
        self.state.update_supervisor_atomic(
            instance_id,
            lambda cur, lc: cur if (lc == "cancelled" or (cur.get("watchdog") or {}).get("state") == "suppressed") else {**cur, **result, "watchdog": watchdog, "supervision_ready": ready},
            error=None,
        )
        return result

    def launch_driver(self, instance_id: str, *, environment: Mapping[str, str] | None = None) -> dict[str, Any]:
        self._assert_not_cancelled(instance_id)
        header = self._run_header(instance_id)
        enabled = header.get("watchdog_policy", {}).get("enabled") is True
        if enabled:
            self._require_watchdog(instance_id)
        if environment is not None:
            save_host_environment(self.state, instance_id, environment)
        result = self._launch_driver(instance_id)
        if enabled:
            self._require_watchdog(instance_id)
        result["supervision_ready"] = enabled
        self.state.update_supervisor_atomic(
            instance_id,
            lambda cur, lc: cur
            if (lc == "cancelled" or (cur.get("watchdog") or {}).get("state") == "suppressed")
            else {
                **cur,
                **{k: v for k, v in result.items() if k != "watchdog"},
                **({"watchdog": cur["watchdog"]} if cur.get("watchdog") else ({"watchdog": result["watchdog"]} if result.get("watchdog") else {})),
                "supervision_ready": enabled,
            },
            error=None,
        )
        return result

    def _run_header(self, instance_id: str) -> dict[str, Any]:
        path = self.state.run_dir(instance_id) / "run.json"
        return read_json(path) if path.exists() else {}

    def _require_watchdog(self, instance_id: str) -> None:
        root = self.state.run_dir(instance_id)
        control = root / "desktop-watchdog-control.json"
        if control.exists():
            value = read_json(control, limit=65536)
            if value.get("instance") != instance_id or type(value.get("suppressed")) is not bool:
                raise ValueError("Invalid watchdog suppression control")
            if value["suppressed"]:
                raise RuntimeError("Independent watchdog is suppressed: " + str(value.get("reason") or "unknown reason"))
        marker = root / "desktop-watchdog-state.json"
        value = read_json(marker, limit=65536) if marker.exists() else {}
        if (
            value.get("instance") != instance_id
            or value.get("execution_run_id") != self._run_header(instance_id).get("run_id")
            or value.get("state") != "running"
            or not value.get("birth")
            or platform_runtime.process_birth(value.get("pid")) != value["birth"]
        ):
            raise RuntimeError("Independent watchdog readiness was not observed; use a full supervised launch")

    def _launch_driver(self, instance_id: str) -> dict[str, Any]:
        result = self._launch_component(instance_id, "driver")
        result["supervision_ready"] = False
        merged = self.state.update_supervisor_atomic(
            instance_id,
            lambda cur, lc: cur if (lc == "cancelled" or (cur.get("watchdog") or {}).get("state") == "suppressed") else {**cur, **result, **({"watchdog": cur["watchdog"]} if cur.get("watchdog") else {})},
        )
        if merged.get("watchdog"):
            result["watchdog"] = merged["watchdog"]
        return result

    def _receipt(self, instance_id: str) -> dict[str, Any]:
        value = self.state.get(instance_id).get("supervisor")
        return json.loads(value) if value else {}

    def _component_identity(self, instance_id: str, component: str) -> dict[str, Any]:
        suffix = "-watchdog" if component == "watchdog" else ""
        if self.platform == "Linux":
            return {"kind": "systemd", "unit": f"modport-{instance_id}{suffix}.service", "scope": "user" if self.user else "system"}
        if self.platform == "Windows":
            return {"kind": "task_scheduler", "task": f"ModPort-{instance_id}{suffix}"}
        raise RuntimeError("No durable supervisor for this platform")

    def _launch_component(self, instance_id: str, component: str) -> dict[str, Any]:
        argv = self.watchdog_command(instance_id) if component == "watchdog" else self.command(instance_id)
        result = self._component_identity(instance_id, component)
        requested_at = time.time()
        supervision = self.state.root / "supervision"
        supervision.mkdir(exist_ok=True, mode=0o700)
        if self.platform == "Linux":
            unit_name = result["unit"]
            unit = supervision / unit_name
            directory = str(self.state.root)
            if any(ord(ch) < 32 for ch in directory):
                raise ValueError("The desktop data directory contains unsupported control characters")
            log = str(self.state.run_dir(instance_id) / f"desktop-{component}.log").replace("%", "%%")
            content = (
                f"[Unit]\nDescription=ModPort desktop {component}\nStartLimitIntervalSec=15min\nStartLimitBurst=5\n"
                "[Service]\nType=simple\nRestart=on-failure\n"
                + ("RestartPreventExitStatus=78\n" if component == "driver" else "")
                + "RestartSec=30\nKillMode=control-group\nTimeoutStopSec=30\n"
                f"WorkingDirectory={directory.replace('%', '%%')}\n"
                f"ExecStart={' '.join(self._unit_argument(arg) for arg in argv)}\n"
                f"StandardOutput=append:{log}\nStandardError=append:{log}\n"
                "[Install]\nWantedBy=" + ("default.target" if self.user else "multi-user.target") + "\n"
            )
            unit.write_text(content, encoding="utf-8")
            self._run(self._systemctl("link", str(unit)))
            self._run(self._systemctl("daemon-reload"))
            try:
                self._run(self._systemctl("reset-failed", unit_name))
            except RuntimeError:
                pass
            self._run(self._systemctl("enable", "--now", unit_name))
            value = self._wait_entry(instance_id, component, requested_at=requested_at)
            try:
                active = self._run(self._systemctl("is-active", unit_name)).strip()
            except RuntimeError:
                active = "inactive"
            if active != "active" and value["state"] != "terminal":
                raise RuntimeError(f"Persistent {component} did not remain active after launch")
            result["state" if component == "watchdog" else "driver_state"] = value["state"]
        elif self.platform == "Windows":
            task_name = result["task"]
            task = supervision / (task_name + ".xml")
            namespace = "http://schemas.microsoft.com/windows/2004/02/mit/task"
            ET.register_namespace("", namespace)

            def node(parent: Any, name: str, value: str | None = None, **attributes: str) -> Any:
                element = ET.SubElement(parent, "{" + namespace + "}" + name, attributes)
                if value is not None:
                    element.text = value
                return element

            document = ET.Element("{" + namespace + "}Task", {"version": "1.4"})
            registration = node(document, "RegistrationInfo")
            node(registration, "Description", "Resume the same frozen ModPort instance; never create another Run")
            identity = list(csv.reader(self._run(["whoami", "/user", "/fo", "csv", "/nh"]).strip().splitlines()))
            sid = identity[0][1] if identity and len(identity[0]) > 1 else ""
            if not re.fullmatch(r"S-1-[0-9-]+", sid):
                raise RuntimeError("Could not resolve the current Windows user SID")
            triggers = node(document, "Triggers")
            trigger = node(triggers, "LogonTrigger")
            node(trigger, "Enabled", "true")
            node(trigger, "UserId", sid)
            principals = node(document, "Principals")
            principal = node(principals, "Principal", id="Author")
            node(principal, "UserId", sid)
            node(principal, "LogonType", "InteractiveToken")
            node(principal, "RunLevel", "LeastPrivilege")
            settings = node(document, "Settings")
            node(settings, "MultipleInstancesPolicy", "IgnoreNew")
            node(settings, "DisallowStartIfOnBatteries", "false")
            node(settings, "StopIfGoingOnBatteries", "false")
            node(settings, "ExecutionTimeLimit", "PT0S")
            node(settings, "StartWhenAvailable", "true")
            restart = node(settings, "RestartOnFailure")
            node(restart, "Interval", "PT1M")
            node(restart, "Count", "999")
            actions = node(document, "Actions", Context="Author")
            execution = node(actions, "Exec")
            node(execution, "Command", argv[0])
            node(execution, "Arguments", subprocess.list2cmdline(argv[1:]))
            node(execution, "WorkingDirectory", str(self.state.root))
            ET.ElementTree(document).write(task, encoding="utf-16", xml_declaration=True)
            self._run(["schtasks", "/Create", "/TN", task_name, "/XML", str(task), "/F"])
            self._run(["schtasks", "/Run", "/TN", task_name])
            value = self._wait_entry(instance_id, component, requested_at=requested_at)
            result.update({("driver_state" if component == "driver" else "state"): value["state"], "native_acceptance": "pending"})
        else:
            raise RuntimeError("No durable supervisor for this platform")
        return result

    def _wait_entry(self, instance_id: str, component: str, *, requested_at: float) -> dict[str, Any]:
        """Verify independently owned process entry via DriverLease + wf_driver_history (driver) or watchdog state."""
        root = self.state.run_dir(instance_id)
        run_id = self._run_header(instance_id).get("run_id")
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if component == "watchdog":
                marker = root / "desktop-watchdog-state.json"
                if marker.exists():
                    value = read_json(marker, limit=65536)
                    if value.get("instance") == instance_id and value.get("execution_run_id") == run_id:
                        if value.get("state") == "failed" and value.get("at", 0) >= requested_at:
                            raise RuntimeError(f"watchdog startup failed: {str(value.get('error') or 'unknown host failure')[:3000]}")
                        if value.get("state") == "terminal" and value.get("at", 0) >= requested_at and self._terminal_observed(instance_id, value):
                            return value
                        if value.get("state") == "running" and value.get("at", 0) >= requested_at:
                            birth = platform_runtime.process_birth(value.get("pid"))
                            if birth and birth == value.get("birth"):
                                return value
            else:
                obs = read_driver_observation_readonly(root, run_id if isinstance(run_id, str) else None)
                hist = obs.get("driver_history") if isinstance(obs.get("driver_history"), Mapping) else {}
                marker_val = _driver_marker_from_history(instance_id, str(run_id or ""), hist) if hist else None
                if obs.get("lease_held") and marker_val is not None:
                    birth = platform_runtime.process_birth(marker_val["pid"])
                    acq = float(hist["acquired_at"]) if hist.get("acquired_at") is not None else 0.0
                    if birth and birth == marker_val["birth"] and acq >= requested_at - 1.0:
                        return {**marker_val, "state": "running"}
                rel_ts = hist["released_at"] if hist.get("released_at") is not None else (hist["acquired_at"] if hist.get("acquired_at") is not None else 0.0)
                if obs.get("status") in TERMINAL and float(rel_ts) >= requested_at - 1.0:
                    return {"instance": instance_id, "execution_run_id": run_id, "state": "terminal"}
                rec_err = self.state.get(instance_id).get("launch_error")
                if rec_err and not obs.get("lease_held") and obs.get("status") == "failed":
                    raise RuntimeError(f"driver startup failed: {str(rec_err)[:3000]}")
            time.sleep(0.2)
        raise RuntimeError(f"Persistent supervisor accepted launch but {component} entry was not observed")

    def _terminal_observed(self, instance_id: str, marker: Mapping[str, Any]) -> bool:
        root = self.state.run_dir(instance_id)
        run_id = read_json(root / "run.json")["run_id"]
        if marker.get("execution_run_id") != run_id:
            return False
        observed = read_run_availability(root, run_id, sample_limit=0, effect_scan_limit=0)
        return observed.run_state in TERMINAL

    def _stop_component(self, instance_id: str, component: str) -> dict[str, Any]:
        receipt = self._component_identity(instance_id, component)
        registered = self._receipt(instance_id)
        if component == "watchdog":
            registered = registered.get("watchdog") or {}
        if self.platform == "Linux":
            unit = receipt["unit"]
            installed = self.state.root / "supervision" / unit
            if installed.exists() or registered.get("unit") == unit:
                output = self._run(self._systemctl(
                    "show", unit, "--property=LoadState", "--property=ActiveState",
                    "--property=SubState", "--property=MainPID", "--property=ControlPID",
                ))
                facts = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
                unloaded = (
                    facts.get("LoadState") == "not-found"
                    and (facts.get("ActiveState"), facts.get("SubState")) in {("inactive", "dead"), ("failed", "failed")}
                    and facts.get("MainPID") == facts.get("ControlPID") == "0"
                )
                if unloaded:
                    if component == "driver":
                        previous = registered.get("last_stop") or {}
                        cleanup = previous.get("host_cleanup")
                        receipt["host_cleanup"] = (
                            cleanup
                            if all(previous.get(k) == v for k, v in receipt.items()) and isinstance(cleanup, dict)
                            else {"status": "unknown", "reason": "driver_unit_unloaded_containment_unconfirmed"}
                        )
                elif component == "driver":
                    context = self._driver_stop_context(instance_id, unit) or self._crashed_driver_stop_context(instance_id, unit)
                    self._run(self._systemctl("stop", unit))
                    receipt["host_cleanup"] = self._retain_driver_stop(instance_id, unit, context)
                    self._run(self._systemctl("disable", unit))
                else:
                    self._run(self._systemctl("disable", "--now", unit))
        elif self.platform == "Windows":
            task = receipt["task"]
            installed = self.state.root / "supervision" / (task + ".xml")
            if installed.exists() or registered.get("task") == task:
                self._run(["schtasks", "/Change", "/TN", task, "/DISABLE"])
                code = (
                    "$ErrorActionPreference='Stop'; $scheduler=New-Object -ComObject Schedule.Service; "
                    "$scheduler.Connect(); $task=$scheduler.GetFolder('\\').GetTask('" + task + "'); "
                    "if ($task.GetInstances(0).Count -gt 0) { $task.Stop(0) }"
                )
                self._run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", code])
        return {**receipt, "state": "stopped"}

    def _driver_stop_facts(self, unit: str) -> dict[str, str]:
        from .interrupted_execution import HOST_STOP_PROPERTIES

        output = self._run(self._systemctl("show", unit, *["--property=" + name for name in HOST_STOP_PROPERTIES]))
        return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)

    def _driver_stop_context(self, instance_id: str, unit: str) -> dict[str, Any] | None:
        try:
            root = self.state.run_dir(instance_id)
            run_id = self._run_header(instance_id)["run_id"]
            obs_before = read_driver_observation_readonly(root, run_id)
            hist_before = obs_before.get("driver_history") if isinstance(obs_before.get("driver_history"), Mapping) else {}
            marker = _driver_marker_from_history(instance_id, run_id, hist_before)
            if marker is None:
                return None
            observed_before = platform_runtime.process_birth(marker["pid"])
            if not isinstance(marker.get("pid_namespace"), str) or marker["pid_namespace"] != pid_namespace() or observed_before is None or ":" not in str(marker["birth"]) or observed_before != marker["birth"]:
                return None
            facts = self._driver_stop_facts(unit)
            observed_after = platform_runtime.process_birth(marker["pid"])
            obs_after = read_driver_observation_readonly(root, run_id)
            hist_after = obs_after.get("driver_history") if isinstance(obs_after.get("driver_history"), Mapping) else {}
            current_marker = _driver_marker_from_history(instance_id, run_id, hist_after)
            if observed_after != observed_before or current_marker is None or any(
                current_marker.get(k) != marker.get(k) for k in ("instance", "execution_run_id", "pid", "birth", "pid_namespace")
            ):
                return None
            boot, ticks = marker["birth"].rsplit(":", 1)
            registration = {
                "pid": marker["pid"], "namespace": marker["pid_namespace"],
                "birth_identity": {"pid": marker["pid"], "namespace": marker["pid_namespace"], "start_ticks": int(ticks)},
            }
            return {
                "registration": registration, "schema": "modport.host-driver-stop.v1",
                "run_id": run_id, "instance": instance_id, "unit": unit, "boot_id": boot,
                "driver_marker": marker, "before": facts, "observed_birth": observed_after,
                "captured_monotonic_us": time.monotonic_ns() // 1000,
            }
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
            return None

    def _crashed_driver_stop_context(self, instance_id: str, unit: str) -> dict[str, Any] | None:
        try:
            from .interrupted_execution import host_start_receipt_path, host_start_receipt_proof

            root = self.state.run_dir(instance_id)
            run_id = self._run_header(instance_id)["run_id"]
            obs = read_driver_observation_readonly(root, run_id)
            hist = obs.get("driver_history") if isinstance(obs.get("driver_history"), Mapping) else {}
            marker = _driver_marker_from_history(instance_id, run_id, hist)
            if marker is None or marker.get("pid_namespace") != pid_namespace() or platform_runtime.process_birth(marker["pid"]) == marker["birth"]:
                return None
            boot, ticks = marker["birth"].rsplit(":", 1)
            start_path = host_start_receipt_path(root, run_id, boot, marker["pid"], int(ticks))
            if not start_path.is_file() or start_path.is_symlink():
                return None
            start_receipt = read_json(start_path, limit=65536)
            registration = {
                "pid": marker["pid"], "namespace": marker["pid_namespace"],
                "birth_identity": {"pid": marker["pid"], "namespace": marker["pid_namespace"], "start_ticks": int(ticks)},
            }
            if host_start_receipt_proof(root, {"run_id": run_id}, registration, start_receipt) is None or start_receipt.get("schema") != "modport.host-driver-start.v1":
                return None
            return {
                "registration": registration, "schema": "modport.host-driver-stop.v1",
                "run_id": run_id, "instance": instance_id, "unit": unit, "boot_id": boot,
                "driver_marker": start_receipt["driver_marker"], "before": start_receipt["facts"],
                "observed_birth": start_receipt["observed_birth"], "captured_monotonic_us": start_receipt["captured_monotonic_us"],
            }
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            return None

    def disable_terminal_driver_unit(self, instance_id: str) -> None:
        self._disable_terminal_unit(instance_id, "driver")

    def disable_terminal_watchdog_unit(self, instance_id: str) -> None:
        self._disable_terminal_unit(instance_id, "watchdog")

    def _disable_terminal_unit(self, instance_id: str, component: str) -> None:
        registered = self._receipt(instance_id)
        if component == "watchdog":
            registered = registered.get("watchdog") or {}
        suffix = "-watchdog" if component == "watchdog" else ""
        if self.platform == "Linux":
            unit = f"modport-{instance_id}{suffix}.service"
            if (self.state.root / "supervision" / unit).exists() or registered.get("unit") == unit:
                try:
                    self._run(self._systemctl("disable", unit))
                except Exception:
                    pass
        elif self.platform == "Windows":
            task = f"ModPort-{instance_id}{suffix}"
            if (self.state.root / "supervision" / (task + ".xml")).exists() or registered.get("task") == task:
                try:
                    self._run(["schtasks", "/Change", "/TN", task, "/DISABLE"])
                except Exception:
                    pass

    def _retain_driver_stop(self, instance_id: str, unit: str, context: dict[str, Any] | None) -> dict[str, Any]:
        if context is None:
            return {"status": "unknown", "reason": "driver_stop_identity_unavailable"}
        try:
            from .interrupted_execution import host_stop_receipt_path, host_stop_receipt_proof

            root = self.state.run_dir(instance_id)
            record = {**context, "after": self._driver_stop_facts(unit), "captured_at": time.time()}
            proof = host_stop_receipt_proof(root, {"run_id": record["run_id"]}, record["registration"], record)
            if proof is None:
                return {"status": "unknown", "reason": "driver_stop_containment_unconfirmed"}
            path = host_stop_receipt_path(
                root, record["run_id"], record["boot_id"],
                record["registration"]["pid"], record["registration"]["birth_identity"]["start_ticks"],
            )
            if path.resolve() != path.absolute():
                raise ValueError("unsafe host driver stop diagnostic path")
            atomic_json(path, record)
            return {"status": "confirmed", "source": proof["source"], "receipt_path": path.relative_to(root).as_posix(), "sdk_cleanup_status": "unknown"}
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
            return {"status": "unknown", "reason": "driver_stop_capture_error", "error": {"type": type(error).__name__, "detail": str(error)[:3000]}}

    def retain_driver_start(self, instance_id: str) -> dict[str, Any]:
        if self.platform != "Linux":
            return {"status": "unknown", "reason": "host_driver_start_not_systemd"}
        unit = "modport-" + instance_id + ".service"
        context = self._driver_stop_context(instance_id, unit)
        if context is None:
            return {"status": "unknown", "reason": "host_driver_start_identity_unavailable"}
        try:
            from .interrupted_execution import host_start_receipt_path, host_start_receipt_proof

            root = self.state.run_dir(instance_id)
            record = {k: v for k, v in context.items() if k not in {"before", "schema"}}
            record.update(schema="modport.host-driver-start.v1", facts=context["before"], captured_at=time.time())
            if host_start_receipt_proof(root, {"run_id": record["run_id"]}, record["registration"], record) is None:
                return {"status": "unknown", "reason": "host_driver_start_binding_unconfirmed"}
            path = host_start_receipt_path(
                root, record["run_id"], record["boot_id"],
                record["registration"]["pid"], record["registration"]["birth_identity"]["start_ticks"],
            )
            if path.resolve() != path.absolute():
                raise ValueError("unsafe host driver start diagnostic path")
            if path.exists():
                previous = read_json(path, limit=65536)
                if host_start_receipt_proof(root, {"run_id": record["run_id"]}, record["registration"], previous) is None:
                    return {"status": "unknown", "reason": "host_driver_start_record_conflict"}
            else:
                atomic_json(path, record)
            return {"status": "confirmed", "receipt_path": path.relative_to(root).as_posix()}
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
            return {"status": "unknown", "reason": "host_driver_start_capture_error", "error": {"type": type(error).__name__, "detail": str(error)[:3000]}}

    def suppress_watchdog(self, instance_id: str, *, reason: str = "user_stop") -> dict[str, Any]:
        self.state.get(instance_id)
        atomic_json(self.state.run_dir(instance_id) / "desktop-watchdog-control.json", {"instance": instance_id, "suppressed": True, "reason": reason, "at": time.time()})
        try:
            self._stop_component(instance_id, "watchdog")
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            wd_entry = {**self._component_identity(instance_id, "watchdog"), "state": "suppressed", "reason": reason, "stop_error": str(error)[-3000:]}
            self.state.update_supervisor_atomic(
                instance_id,
                lambda cur, _lc: {**cur, "watchdog": wd_entry, "supervision_ready": False},
                error="Watchdog suppression persisted; service stop failed: " + str(error)[-3000:],
            )
            return wd_entry
        wd_entry = {**self._component_identity(instance_id, "watchdog"), "state": "suppressed", "reason": reason}
        self.state.update_supervisor_atomic(instance_id, lambda cur, _lc: {**cur, "watchdog": wd_entry, "supervision_ready": False})
        return wd_entry

    def _release_workspace_if_terminal_stop(self, instance_id: str, *, reason: str | None = None) -> None:
        run_root = self.state.run_dir(instance_id)
        obs = read_driver_observation_readonly(run_root)
        st = str(obs.get("status") or "")
        effective_state = st if st in TERMINAL else ("cancelled" if reason == "user_cancelled" else None)
        if effective_state is not None:
            self.state.release_workspace_if_quiescent(instance_id, run_root, state=effective_state, watchdog_terminal=True)

    def stop_driver(self, instance_id: str) -> dict[str, Any]:
        self.state.get(instance_id)
        result = self._stop_component(instance_id, "driver")
        self.state.update_supervisor_atomic(instance_id, lambda cur, _lc: {**cur, "driver_state": "stopped", "last_stop": result})
        try:
            self._release_workspace_if_terminal_stop(instance_id)
        except Exception:
            pass
        return result

    def stop(self, instance_id: str, *, reason: str = "user_stop") -> dict[str, Any]:
        self.suppress_watchdog(instance_id, reason=reason)
        result = self.stop_driver(instance_id)
        try:
            self._release_workspace_if_terminal_stop(instance_id, reason=reason)
        except Exception:
            pass
        return result


def _scheduler_exit_code(code: int, *, platform_name: str | None = None) -> int:
    return 0 if code == 78 and (platform_name or platform.system()) == "Windows" else code


def _result_marker(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    business_state = snapshot["state"]
    app = snapshot.get("application_state") or {}
    open_waits = {k: w for k, w in snapshot.get("waits", {}).items() if w.get("state") == "open"}
    recovery_waiting = any(
        k.startswith(("recovery:", "startup-recovery")) or w.get("payload", {}).get("kind") == "startup_recovery_required"
        for k, w in open_waits.items()
    )
    has_coord_wait = any(
        not k.startswith(("recovery:", "startup-recovery")) and w.get("payload", {}).get("kind") != "startup_recovery_required"
        for k, w in open_waits.items()
    )
    waiting = recovery_waiting or has_coord_wait
    stop_cleanup_pending = bool(app.get("software_bug_stop")) and business_state not in TERMINAL and recovery_waiting
    code = 0 if business_state == "succeeded" else (78 if business_state in TERMINAL or (waiting and (not recovery_waiting or stop_cleanup_pending)) else 1)
    failures = []
    for task_id, task in snapshot.get("tasks", {}).items():
        attempts = task.get("attempts", [])
        if not attempts:
            continue
        attempt = attempts[-1]
        outcome = (attempt.get("result") or {}).get("value") or {}
        outcome = outcome if isinstance(outcome, dict) else {}
        if outcome.get("status") in {"failed", "blocked"} or attempt.get("state") in {"failed", "rejected", "timed_out"}:
            failures.append({
                "task_id": task_id[:256],
                "error_code": str(outcome["error_code"])[:256] if outcome.get("error_code") else None,
                "detail": str(outcome.get("detail") or attempt.get("error") or "")[:2000],
            })
            if len(failures) == 3:
                break
    return {
        "state": "terminal" if business_state in TERMINAL else ("waiting" if waiting else "failed"),
        "business_state": business_state,
        "sdk_revision": snapshot.get("revision"),
        "terminal_reason": str(app.get("terminal_reason") or app.get("stop_reason"))[:2000] if app.get("terminal_reason") or app.get("stop_reason") else None,
        "failures": failures,
        "acceptance_status": app.get("acceptance_status", "unverified"),
        "exit_code": code,
        "process_exit_code": _scheduler_exit_code(code),
        "exit_classification": (
            "software_bug_stop_cleanup_pending" if stop_cleanup_pending
            else "success" if code == 0
            else "coordination" if code == 78
            else "recovery_required" if recovery_waiting
            else "unexpected_nonterminal_exit"
        ),
    }


def run_instance(data_root: str | Path, instance_id: str, *, operations: Any = None) -> int:
    store = DesktopState(data_root)
    store.get(instance_id)
    from .operations import MigrationOperations
    from .sdk_compat import inspect_runtime, require_compatible_storage

    root = store.run_dir(instance_id)
    header = read_json(root / "run.json")
    if managed_instance_id(header) != instance_id or Path(header["run_dir"]).resolve() != root.resolve():
        raise ValueError("Registered instance does not match the frozen Run")
    execution_run_id = header["run_id"]
    if is_driver_lease_held(root):
        raise DriverLeaseBusyError(f"another driver already owns root {root}")
    atomic_json(root / "desktop-sdk-inspection.json", inspect_runtime(root))
    require_compatible_storage(root)
    try:
        observed = read_run_availability(root, execution_run_id, sample_limit=0, effect_scan_limit=0)
        if observed.run_state in TERMINAL:
            if any(m["state"] in {"queued", "running"} for m in store.messages(instance_id)):
                try:
                    msg_state = read_run_availability(root, execution_run_id, sample_limit=1000, effect_scan_limit=0)
                    task_ids = {s.task_id for s in msg_state.summaries}
                    complete = not msg_state.summaries_truncated and msg_state.missing_executions == 0
                except (OSError, ValueError, RuntimeError, KeyError) as error:
                    note_desktop_error(header, "terminal_messages", error, revision=observed.run_revision)
                    task_ids, complete = set(), False
                store.settle_terminal_messages(instance_id, task_ids=task_ids, task_scan_complete=complete, terminal_state=observed.run_state)
            projection = root / "desktop-status.json"
            value = read_json(projection) if projection.exists() else store.status(instance_id)
            same_segment = value.get("execution_run_id", value.get("id")) == execution_run_id
            if not same_segment:
                value["acceptance_status"] = "unverified"
                value["notice"] = None
                for group in value.get("stages", {}).values():
                    group.update(state="pending", items=[])
            value.update(
                id=instance_id, execution_run_id=execution_run_id, status=observed.run_state,
                sdk_state=observed.run_state, sdk_revision=observed.run_revision, observed_at=time.time(),
            )
            atomic_json(projection, value)
            store.release_workspace_if_quiescent(
                instance_id, root, state=observed.run_state,
                watchdog_terminal=_watchdog_terminal_or_suppressed(root, instance_id, header),
            )
            outcome = _result_marker({"state": observed.run_state, "revision": observed.run_revision})
            if same_segment:
                outcome["acceptance_status"] = value.get("acceptance_status", "unverified")
            if outcome["exit_code"] in {0, 78}:
                PersistentSupervisor(store).disable_terminal_driver_unit(instance_id)
            return outcome["exit_code"]

        restore_host_environment(store, instance_id)
        operations = operations or MigrationOperations()
        result = operations.resume(root, execution_run_id)
        if result.snapshot.get("run_id", execution_run_id) != execution_run_id:
            raise ValueError("SDK result belongs to a different execution Run")
        publish_snapshot_safely(header, result.snapshot, force=True)
        if result.snapshot["state"] in TERMINAL:
            store.release_workspace_if_quiescent(
                instance_id, root, state=result.snapshot["state"],
                watchdog_terminal=_watchdog_terminal_or_suppressed(root, instance_id, header),
            )
        outcome = _result_marker(result.snapshot)
        if outcome["exit_code"] in {0, 78} and result.snapshot["state"] in TERMINAL:
            PersistentSupervisor(store).disable_terminal_driver_unit(instance_id)
        if outcome["exit_code"] == 1:
            error = (
                "Driver returned with unresolved SDK execution recovery"
                if outcome["exit_classification"] == "recovery_required"
                else "Driver returned without a terminal SDK outcome or an open coordination wait"
            )
            store.update_launch(instance_id, error=error)
        return outcome["exit_code"]
    except DriverLeaseBusyError:
        raise
    except BaseException as error:
        if not is_driver_lease_held(root):
            store.update_launch(instance_id, error=str(error)[:6000])
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Drive one registered ModPort desktop instance")
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--instance", required=True)
    args = parser.parse_args(argv)
    return _scheduler_exit_code(run_instance(args.data_root, args.instance))


if __name__ == "__main__":
    raise SystemExit(main())
