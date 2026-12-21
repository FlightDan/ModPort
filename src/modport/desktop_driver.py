"""Unified persistent host supervision and lightweight watchdog for a registered desktop migration Run."""

from __future__ import annotations

from collections.abc import Mapping
import csv
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import Any
from xml.etree import ElementTree as ET

import click

from . import platform_runtime
from .desktop_state import (
    TERMINAL,
    DesktopState,
    _watchdog_terminal_or_suppressed,
    managed_instance_id,
    note_desktop_error,
    publish_snapshot_safely,
    read_json,
    read_sdk_token_budget_readonly,
)
from .evidence import atomic_json
from .lifecycle import (
    breaker_open, decode_crash_tracker, read_business_progress_key_readonly,
    read_driver_observation_readonly,
    read_run_availability,
    read_sql_run_config_readonly,
)
from .platform_runtime import driver_namespace_match, pid_namespace, process_identity_state
from .runner import DriverLeaseBusyError, is_driver_lease_held
from .sdk_compat import sdk_state_db_path
from .user_paths import configured_path

HOST_ENV_KEYS = frozenset({
    "PATH", "Path", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE",
    "TERM", "TMPDIR", "TMP", "TEMP", "NO_COLOR", "XDG_DATA_HOME", "MODPORT_OPENCODE_BIN",
    "MODPORT_DATA_ROOT", "MODPORT_OUTPUT_ROOT", "MODPORT_SKILL_STORE",
    "MODPORT_STORAGE_ROOT", "MODPORT_SDK_STORAGE_LIMIT_MIB", "MODPORT_SDK_STORAGE_SAFETY_MIB",
    "MODPORT_RUN_STORAGE_LIMIT_MIB", "MODPORT_STORAGE_MIN_FREE_MIB", "MODPORT_ENV_FILE",
    "OPENCODE_BIN", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_ORGANIZATION",
    "OPENAI_PROJECT_ID", "OPENAI_PROJECT", "BAILIAN_BASE_URL", "BAILIAN_API_KEY",
    "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY",
    "SystemRoot", "WINDIR", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "JAVA_HOME",
})
_HOST_PATH_OVERRIDES = frozenset({
    "MODPORT_DATA_ROOT", "MODPORT_OUTPUT_ROOT", "MODPORT_STORAGE_ROOT",
    "MODPORT_SKILL_STORE",
})


def save_host_environment(store: DesktopState, instance_id: str, environment: Mapping[str, str] | None = None) -> Path:
    from .desktop_model_settings import provider_environment_key
    from .git_installer import ensure_git_on_path
    from .platform_files import assert_host_owned, atomic_write, make_private_directory

    store.get(instance_id)
    private = make_private_directory(store.root / "host-runtime")
    source = dict(os.environ)
    if environment is not None:
        source.update(environment)
    has_path = any(key.upper() == "PATH" for key in source)
    if has_path:
        ensure_git_on_path(store.root, environ=source)
    else:
        ensure_git_on_path(store.root, environ=source, which_fn=lambda _: None, include_system_dirs=False)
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


_MANAGED_PROVIDER_CREDENTIAL_KEYS = frozenset({
    "OPENAI_API_KEY",
    "BAILIAN_API_KEY",
    "ANTHROPIC_API_KEY",
})


def refresh_saved_host_environment(
    store: DesktopState,
    instance_id: str,
    environment: Mapping[str, str] | None = None,
) -> Path:
    """Merge ``environment`` onto the saved instance snapshot, pruning removed desktop provider keys."""
    from .desktop_model_settings import PROVIDER_CONFIG_ENV, provider_environment_key

    saved_env = _read_saved_host_environment(store, instance_id)
    names = {key.upper(): key for key in HOST_ENV_KEYS}
    names["PATH"] = "PATH"
    refreshing_providers = bool(environment is not None and PROVIDER_CONFIG_ENV in environment)
    merged_env = {
        key: value
        for key, value in saved_env.items()
        if not (
            refreshing_providers
            and (provider_environment_key(key) or key in _MANAGED_PROVIDER_CREDENTIAL_KEYS)
        )
    }
    for src_env in (os.environ, environment or {}):
        for key, value in src_env.items():
            if key.upper() in names or provider_environment_key(key):
                merged_env[names.get(key.upper(), key)] = str(value)
    return save_host_environment(store, instance_id, merged_env)


def restore_host_environment(store: DesktopState, instance_id: str) -> dict[str, str]:
    from .desktop_model_settings import provider_environment_key

    store.get(instance_id)
    private = store.root / "host-runtime"
    values = _load_validated_host_environment(private, private / (instance_id + ".json"))
    for key in list(os.environ):
        if key in HOST_ENV_KEYS or provider_environment_key(key):
            os.environ.pop(key, None)
    os.environ.update(values)
    from .git_installer import ensure_git_on_path

    if any(key.upper() == "PATH" for key in values):
        ensure_git_on_path(store.root, environ=os.environ)
    else:
        ensure_git_on_path(store.root, environ=os.environ, which_fn=lambda _: None, include_system_dirs=False)
    from .opencode_provider import ENV_FILE_ENV, load_provider_env_file

    if values.get(ENV_FILE_ENV):
        load_provider_env_file(values[ENV_FILE_ENV], override=False)
    elif ENV_FILE_ENV in values and not values[ENV_FILE_ENV].strip():
        pass
    elif not any(k in values for k in ("OPENAI_API_KEY", "BAILIAN_API_KEY", "ANTHROPIC_API_KEY", "MODPORT_DESKTOP_PROVIDER_CONFIG")):
        load_provider_env_file(override=False)
    return values


def _driver_marker_from_history(instance_id: str, run_id: str, hist: Mapping[str, Any]) -> dict[str, Any] | None:
    pid = hist.get("pid")
    ticks = hist.get("start_ticks")
    boot = hist.get("boot_id")
    ns = hist.get("pid_namespace")
    birth = hist.get("birth") or (f"{boot}:{ticks}" if boot and ticks is not None else (str(ticks) if ticks is not None else None))
    if isinstance(birth, str) and birth.isdecimal() and (os.name == "nt" or ns == "windows-native"):
        birth = f"windows:{birth}"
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
    """Single-service persistent OS supervision (`modport-<instance>.service` / `ModPort-<instance>`)."""

    def __init__(self, state: DesktopState, *, platform_name: str | None = None, execute: Any = subprocess.run):
        self.state = state
        self.platform = platform_name or platform.system()
        self.execute = execute
        self.user = self.platform == "Linux" and hasattr(os, "geteuid") and os.geteuid() != 0

    def _systemctl(self, *args: str) -> list[str]:
        return ["systemctl", *(["--user"] if self.user else []), *args]

    def _run(self, argv: list[str]) -> str:
        extra = (
            {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
            if os.name == "nt" and self.execute is subprocess.run
            else {}
        )
        result = self.execute(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False, **extra)
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or f"{argv[0]} failed")[-3000:].strip())
        return result.stdout

    @staticmethod
    def _launchd_label(instance_id: str) -> str:
        return f"io.github.flightdan.modport.{instance_id}"

    @staticmethod
    def _launchd_domain() -> str:
        uid = os.getuid() if hasattr(os, "getuid") else 0
        return f"gui/{uid}"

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
        if self.platform == "Darwin":
            if not shutil.which("launchctl"):
                return False, "macOS launchctl is unavailable"
            try:
                self._run(["launchctl", "print", self._launchd_domain()])
                return True, "macOS launchd supervision is available; native acceptance pending"
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                return False, str(error)
        return False, "This desktop package supports Linux, Windows, and macOS supervision"

    @staticmethod
    def _console_python_executable(executable: str | None = None) -> str:
        raw = executable or sys.executable
        cand = Path(raw)
        if cand.name.lower() == "pythonw.exe":
            sibling = cand.with_name("python.exe")
            if sibling.is_file():
                return str(sibling)
        return str(raw)

    @staticmethod
    def _windowless_python_executable(executable: str | None = None) -> str:
        raw = executable or sys.executable
        cand = Path(raw)
        if cand.name.lower() in {"python.exe", "python"}:
            sibling = cand.with_name("pythonw.exe")
            if sibling.is_file():
                return str(sibling)
        return str(raw)

    def command(self, instance_id: str) -> list[str]:
        self.state.get(instance_id)
        source = str(Path(__file__).resolve().parents[1])
        code = "import sys; sys.path.insert(0, " + repr(source) + "); from modport.desktop_driver import main; raise SystemExit(main())"
        return [self._console_python_executable(), "-I", "-c", code, "--data-root", str(self.state.root), "--instance", instance_id]

    def worker_command(self, instance_id: str) -> list[str]:
        return [*self.command(instance_id), "--worker"]

    @staticmethod
    def _unit_argument(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$").replace("\n", "\\n") + '"'

    def _run_header(self, instance_id: str) -> dict[str, Any]:
        path = self.state.run_dir(instance_id) / "run.json"
        return read_json(path) if path.exists() else {}

    def _receipt(self, instance_id: str) -> dict[str, Any]:
        value = self.state.get(instance_id).get("supervisor")
        return json.loads(value) if value else {}

    def _service_identity(self, instance_id: str) -> dict[str, Any]:
        if self.platform == "Linux":
            return {"kind": "systemd", "unit": f"modport-{instance_id}.service", "scope": "user" if self.user else "system"}
        if self.platform == "Windows":
            return {"kind": "task_scheduler", "task": f"ModPort-{instance_id}"}
        if self.platform == "Darwin":
            return {"kind": "launchd", "label": self._launchd_label(instance_id), "domain": self._launchd_domain()}
        raise RuntimeError("No durable supervisor for this platform")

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

    def _check_not_suppressed(self, instance_id: str) -> None:
        control = self.state.run_dir(instance_id) / "desktop-watchdog-control.json"
        if control.exists():
            value = read_json(control, limit=65536)
            if value.get("instance") != instance_id or type(value.get("suppressed")) is not bool:
                raise ValueError("Invalid watchdog suppression control")
            if value["suppressed"]:
                raise RuntimeError("Independent watchdog is suppressed: " + str(value.get("reason") or "unknown reason"))

    def launch(self, instance_id: str, *, environment: Mapping[str, str] | None = None) -> dict[str, Any]:
        header = self._run_header(instance_id)
        if header.get("watchdog_policy", {}).get("enabled") is False:
            raise RuntimeError("Independent watchdog policy is disabled; full supervised launch requires an enabled policy")
        root = self.state.run_dir(instance_id)
        self._assert_not_cancelled(instance_id)
        refresh_saved_host_environment(self.state, instance_id, environment)
        atomic_json(root / "desktop-watchdog-control.json", {"instance": instance_id, "suppressed": False, "reason": "launch", "at": time.time()})

        try:
            result = self._launch_service(instance_id, supervised=True)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            detail = "Supervised driver launch was not confirmed: " + str(error)[-3000:]
            failed_receipt = {
                **self._service_identity(instance_id),
                "driver_state": "unconfirmed",
                "error": str(error)[-3000:],
                "watchdog": {**self._service_identity(instance_id), "state": "unconfirmed", "error": str(error)[-3000:]},
                "supervision_ready": False,
            }
            self.state.update_supervisor_atomic(
                instance_id,
                lambda cur, lc: cur if (lc == "cancelled" or (cur.get("watchdog") or {}).get("state") == "suppressed") else {**cur, **failed_receipt},
                error=detail,
            )
            raise RuntimeError(detail) from error

        wd_entry = {**self._service_identity(instance_id), "state": result["driver_state"]}
        if "native_acceptance" in result:
            wd_entry["native_acceptance"] = result["native_acceptance"]
        result["watchdog"] = wd_entry
        result["supervision_ready"] = True
        self.state.update_supervisor_atomic(
            instance_id,
            lambda cur, lc: cur if (lc == "cancelled" or (cur.get("watchdog") or {}).get("state") == "suppressed") else {**cur, **result},
            error=None,
        )
        return result

    def launch_driver(self, instance_id: str, *, environment: Mapping[str, str] | None = None) -> dict[str, Any]:
        self._assert_not_cancelled(instance_id)
        header = self._run_header(instance_id)
        enabled = header.get("watchdog_policy", {}).get("enabled") is True
        if enabled:
            self._check_not_suppressed(instance_id)
        if environment is not None:
            refresh_saved_host_environment(self.state, instance_id, environment)
        result = self._launch_service(instance_id, supervised=enabled)
        result["supervision_ready"] = enabled
        self.state.update_supervisor_atomic(
            instance_id,
            lambda cur, lc: cur
            if (lc == "cancelled" or (cur.get("watchdog") or {}).get("state") == "suppressed")
            else {
                **cur,
                **result,
                **({"watchdog": cur["watchdog"]} if cur.get("watchdog") else {}),
                "supervision_ready": enabled,
            },
            error=None,
        )
        return result

    def _launch_service(self, instance_id: str, *, supervised: bool = True) -> dict[str, Any]:
        argv = self.command(instance_id) if supervised else self.worker_command(instance_id)
        result = self._service_identity(instance_id)
        requested_at = time.time()
        supervision = self.state.root / "supervision"
        supervision.mkdir(exist_ok=True, mode=0o700)
        if self.platform == "Linux":
            unit_name = result["unit"]
            unit = supervision / unit_name
            directory = str(self.state.root)
            if any(ord(ch) < 32 for ch in directory):
                raise ValueError("The desktop data directory contains unsupported control characters")
            log = str(self.state.run_dir(instance_id) / "desktop-driver.log").replace("%", "%%")
            content = (
                "[Unit]\nDescription=ModPort desktop supervisor\nStartLimitIntervalSec=15min\nStartLimitBurst=5\n"
                "[Service]\nType=simple\nRestart=on-failure\n"
                + ("" if supervised else "RestartPreventExitStatus=78\n")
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
            value = self._wait_entry(instance_id, requested_at=requested_at)
            try:
                active = self._run(self._systemctl("is-active", unit_name)).strip()
            except RuntimeError:
                active = "inactive"
            if active != "active" and value["state"] != "terminal":
                raise RuntimeError("Persistent supervisor did not remain active after launch")
            result["driver_state"] = value["state"]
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
            node(settings, "Hidden", "true")
            restart = node(settings, "RestartOnFailure")
            node(restart, "Interval", "PT1M")
            node(restart, "Count", "999")
            actions = node(document, "Actions", Context="Author")
            execution = node(actions, "Exec")
            node(execution, "Command", self._windowless_python_executable(argv[0]))
            node(execution, "Arguments", subprocess.list2cmdline(argv[1:]))
            node(execution, "WorkingDirectory", str(self.state.root))
            ET.ElementTree(document).write(task, encoding="utf-16", xml_declaration=True)
            self._run(["schtasks", "/Create", "/TN", task_name, "/XML", str(task), "/F"])
            self._run(["schtasks", "/Run", "/TN", task_name])
            value = self._wait_entry(instance_id, requested_at=requested_at)
            result.update({"driver_state": value["state"], "native_acceptance": "pending"})
        elif self.platform == "Darwin":
            from .platform_files import atomic_write

            label = result["label"]
            domain = result["domain"]
            plist_path = supervision / f"{label}.plist"
            log_path = str(self.state.run_dir(instance_id) / "desktop-driver.log")
            plist_doc = {
                "Label": label,
                "ProgramArguments": list(argv),
                "WorkingDirectory": str(self.state.root),
                "RunAtLoad": True,
                "StandardOutPath": log_path,
                "StandardErrorPath": log_path,
                "ProcessType": "Background",
                "ThrottleInterval": 30,
                "KeepAlive": {"SuccessfulExit": False},
                "EnvironmentVariables": {
                    "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                    "LANG": "en_US.UTF-8",
                },
            }
            atomic_write(plist_path, plistlib.dumps(plist_doc, fmt=plistlib.FMT_XML))
            try:
                self._run(["launchctl", "bootout", f"{domain}/{label}"])
            except RuntimeError:
                pass
            self._run(["launchctl", "bootstrap", domain, str(plist_path)])
            value = self._wait_entry(instance_id, requested_at=requested_at)
            result.update({"driver_state": value["state"], "native_acceptance": "pending"})
        else:
            raise RuntimeError("No durable supervisor for this platform")
        return result

    def _wait_entry(self, instance_id: str, *, requested_at: float) -> dict[str, Any]:
        """Verify independently owned process entry via watchdog state marker or DriverLease + wf_driver_history."""
        root = self.state.run_dir(instance_id)
        run_id = self._run_header(instance_id).get("run_id")
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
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
        raise RuntimeError("Persistent supervisor accepted launch but service entry was not observed")

    def _terminal_observed(self, instance_id: str, marker: Mapping[str, Any]) -> bool:
        root = self.state.run_dir(instance_id)
        run_id = read_json(root / "run.json")["run_id"]
        if marker.get("execution_run_id") != run_id:
            return False
        observed = read_run_availability(root, run_id, sample_limit=0, effect_scan_limit=0)
        return observed.run_state in TERMINAL

    def _stop_service(self, instance_id: str) -> dict[str, Any]:
        receipt = self._service_identity(instance_id)
        registered = self._receipt(instance_id)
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
                    previous = registered.get("last_stop") or {}
                    cleanup = previous.get("host_cleanup")
                    receipt["host_cleanup"] = (
                        cleanup
                        if all(previous.get(k) == v for k, v in receipt.items()) and isinstance(cleanup, dict)
                        else {"status": "unknown", "reason": "driver_unit_unloaded_containment_unconfirmed"}
                    )
                else:
                    context = self._driver_stop_context(instance_id, unit) or self._crashed_driver_stop_context(instance_id, unit)
                    self._run(self._systemctl("stop", unit))
                    receipt["host_cleanup"] = self._retain_driver_stop(instance_id, unit, context)
                    self._run(self._systemctl("disable", unit))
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
        elif self.platform == "Darwin":
            label = receipt["label"]
            domain = receipt["domain"]
            plist_path = self.state.root / "supervision" / f"{label}.plist"
            if plist_path.exists() or registered.get("label") == label:
                loaded = True
                try:
                    self._run(["launchctl", "print", f"{domain}/{label}"])
                except RuntimeError:
                    loaded = False
                if loaded:
                    try:
                        self._run(["launchctl", "bootout", f"{domain}/{label}"])
                    except RuntimeError as exc:
                        msg = str(exc).lower()
                        if "could not find service" not in msg and "no such process" not in msg:
                            raise
        return {**receipt, "state": "stopped"}

    def _driver_stop_facts(self, unit: str) -> dict[str, str]:
        from .interrupted_execution import HOST_STOP_PROPERTIES

        output = self._run(self._systemctl("show", unit, *["--property=" + name for name in HOST_STOP_PROPERTIES]))
        return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)

    def _active_service_marker(self, root: Path, instance_id: str, run_id: str) -> dict[str, Any] | None:
        obs = read_driver_observation_readonly(root, run_id)
        hist = obs.get("driver_history") if isinstance(obs.get("driver_history"), Mapping) else {}
        marker = _driver_marker_from_history(instance_id, run_id, hist)
        if marker is not None:
            return marker
        wd_file = root / "desktop-watchdog-state.json"
        if wd_file.is_file() and not wd_file.is_symlink():
            wd = read_json(wd_file, limit=65536)
            if wd.get("instance") == instance_id and wd.get("execution_run_id") == run_id:
                return _driver_marker_from_history(instance_id, run_id, wd)
        return None

    def _driver_stop_context(self, instance_id: str, unit: str) -> dict[str, Any] | None:
        try:
            root = self.state.run_dir(instance_id)
            run_id = self._run_header(instance_id)["run_id"]
            marker = self._active_service_marker(root, instance_id, run_id)
            if marker is None:
                return None
            observed_before = platform_runtime.process_birth(marker["pid"])
            if (
                not isinstance(marker.get("pid_namespace"), str)
                or marker["pid_namespace"] != pid_namespace()
                or observed_before is None
                or ":" not in str(marker["birth"])
                or observed_before != marker["birth"]
            ):
                return None
            facts = self._driver_stop_facts(unit)
            observed_after = platform_runtime.process_birth(marker["pid"])
            current_marker = self._active_service_marker(root, instance_id, run_id)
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
            marker = self._active_service_marker(root, instance_id, run_id)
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
        registered = self._receipt(instance_id)
        if self.platform == "Linux":
            unit = f"modport-{instance_id}.service"
            if (self.state.root / "supervision" / unit).exists() or registered.get("unit") == unit:
                try:
                    self._run(self._systemctl("disable", unit))
                except Exception:
                    pass
        elif self.platform == "Windows":
            task = f"ModPort-{instance_id}"
            if (self.state.root / "supervision" / (task + ".xml")).exists() or registered.get("task") == task:
                try:
                    self._run(["schtasks", "/Change", "/TN", task, "/DISABLE"])
                except Exception:
                    pass
        elif self.platform == "Darwin":
            label = self._launchd_label(instance_id)
            domain = self._launchd_domain()
            if (self.state.root / "supervision" / f"{label}.plist").exists() or registered.get("label") == label:
                try:
                    self._run(["launchctl", "bootout", f"{domain}/{label}"])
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
        atomic_json(
            self.state.run_dir(instance_id) / "desktop-watchdog-control.json",
            {"instance": instance_id, "suppressed": True, "reason": reason, "at": time.time()},
        )
        wd_entry = {**self._service_identity(instance_id), "state": "suppressed", "reason": reason}
        self.state.update_supervisor_atomic(instance_id, lambda cur, _lc: {**cur, "watchdog": wd_entry, "supervision_ready": False})
        return wd_entry

    def _release_workspace_if_terminal_stop(self, instance_id: str, *, reason: str | None = None) -> None:
        run_root = self.state.run_dir(instance_id)
        obs = read_driver_observation_readonly(run_root)
        st = str(obs.get("status") or "")
        effective_state = st if st in TERMINAL else ("cancelled" if reason == "user_cancelled" else None)
        if effective_state is not None:
            self.state.release_workspace_if_quiescent(instance_id, run_root, state=effective_state, watchdog_terminal=True, expected_epoch=obs.get("reopen_epoch"))

    def stop_driver(self, instance_id: str) -> dict[str, Any]:
        self.state.get(instance_id)
        result = self._stop_service(instance_id)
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


def business_progress_key(root: Path, run_id: str, summary: Mapping[str, Any] | None = None) -> list[list[Any]]:
    """Return sorted settled `[ticket_id, settled_rev]` pairs for Watchdog zero-progress crash tracking."""
    if isinstance(summary, Mapping) and isinstance(summary.get("business_progress"), (list, tuple)):
        return [
            [str(item[0]), int(item[1])]
            for item in summary["business_progress"]
            if isinstance(item, (list, tuple)) and len(item) == 2 and int(item[1] or 0) > 0
        ]
    return [[tid, rev] for tid, rev in read_business_progress_key_readonly(root, run_id)]


class DesktopWatchdog:
    """Lightweight read-only SQLite watchdog with 4-strike zero-progress crash circuit breaker."""

    def __init__(
        self,
        store: DesktopState,
        instance_id: str,
        sdk: Any = None,
        *,
        operations: Any = None,
        supervisor: Any = None,
        accept_notification: Any = None,
        clock: Any = time.time,
        respawn_driver: Any = None,
    ):
        del accept_notification
        store.get(instance_id)
        self.store = store
        self.instance_id = instance_id
        self.root = store.run_dir(instance_id)
        self.header = read_json(self.root / "run.json")
        self.run_id = str(self.header["run_id"])
        self.sdk = sdk
        self._operations = operations
        self.supervisor = supervisor or PersistentSupervisor(store)
        self.clock = clock
        self.respawn_driver = respawn_driver

        state_file = self.root / "desktop-watchdog-state.json"
        saved = read_json(state_file, limit=65536) if state_file.is_file() and not state_file.is_symlink() else {}
        same_run = saved.get("instance") == instance_id and saved.get("execution_run_id") == self.run_id
        self.last_restart: dict[str, Any] | None = saved.get("last_driver_restart") if same_run and isinstance(saved.get("last_driver_restart"), dict) else None
        self.driver_restart_retry: dict[str, Any] | None = (
            saved.get("driver_restart_retry") if same_run and isinstance(saved.get("driver_restart_retry"), dict) else None
        )
        self.crash_tracker = decode_crash_tracker(saved if same_run else {})
        self.budget_settlement_driver: str | None = saved.get("budget_settlement_driver") if same_run and isinstance(saved.get("budget_settlement_driver"), str) else None
        saved_rec = saved.get("recovery") if same_run and isinstance(saved.get("recovery"), dict) else None
        self.last_recovery_block: dict[str, Any] | None = saved_rec if (saved_rec or {}).get("status") == "blocked" else None
        if same_run and isinstance(saved.get("reopen_epoch"), int):
            self.observed_reopen_epoch = int(saved["reopen_epoch"])
        else:
            init_obs = read_driver_observation_readonly(self.root, self.run_id)
            self.observed_reopen_epoch = int(init_obs.get("reopen_epoch", 0) or 0)

    def _get_operations(self) -> Any:
        if self._operations is None:
            from .operations import MigrationOperations

            self._operations = MigrationOperations()
        return self._operations

    def _is_suppressed(self) -> bool:
        ctrl_path = self.root / "desktop-watchdog-control.json"
        if not ctrl_path.is_file() or ctrl_path.is_symlink():
            return False
        ctrl = read_json(ctrl_path, limit=65536)
        return bool(ctrl.get("instance") == self.instance_id and ctrl.get("suppressed") is True)

    def _driver_identity(self, obs: Mapping[str, Any], *, now: float | None = None) -> tuple[str, dict[str, Any] | None]:
        hist = obs.get("driver_history") if isinstance(obs.get("driver_history"), Mapping) else {}
        marker = _driver_marker_from_history(self.instance_id, self.run_id, hist) if hist else None
        if obs.get("lease_held") or is_driver_lease_held(self.root):
            return "alive", marker
        if hist:
            pid = hist.get("pid")
            key = f"{hist.get('driver_epoch')}:{hist.get('acquired_at')}"
            if hist.get("released_at") is not None or obs.get("driver_owner", True) is None:
                return "dead", marker or {
                    "pid": pid if type(pid) is int else 0, "birth": f"released:{key}",
                }
            if hist.get("host") and hist["host"] != socket.gethostname():
                return "unknown", marker
            if hist.get("pid_namespace") and driver_namespace_match(hist) is not True:
                return "unknown", marker
            if marker is None and type(pid) is int and pid > 0 and (
                hist.get("pid_namespace") or hist.get("host") == socket.gethostname()
            ):
                if platform_runtime.process_birth(pid) is None:
                    return "dead", {"pid": pid, "birth": f"legacy:{key}"}
                return "unknown", None
        if not hist or marker is None:
            started_at = self.header.get("started_at")
            if (
                now is not None
                and not obs.get("driver_epoch")
                and isinstance(started_at, (int, float))
                and not isinstance(started_at, bool)
                and (now - float(started_at)) >= 30.0
            ):
                try:
                    desired_state = self.store.get(self.instance_id).get("desired_state")
                except KeyError:
                    desired_state = "running"
                if desired_state != "stopped":
                    return "dead", {"pid": 0, "birth": "unstarted:0"}
            return "unknown", None
        ns = hist.get("pid_namespace")
        if isinstance(ns, str) and ns and driver_namespace_match(hist) is False:
            return "unknown", marker
        ident = process_identity_state(marker["pid"], marker["birth"])
        if ident is True:
            return "alive", marker
        if ident is False:
            return "dead", marker
        return "unknown", marker

    def _publish(
        self,
        *,
        state: str,
        reason: str,
        now: float,
        business_state: str,
        driver_identity: str = "unknown",
        recovery: Mapping[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "instance": self.instance_id,
            "execution_run_id": self.run_id,
            "pid": os.getpid(),
            "birth": platform_runtime.process_birth(os.getpid()),
            "pid_namespace": pid_namespace(),
            "state": state,
            "reason": reason,
            "business_state": business_state,
            "driver_identity": driver_identity,
            "zero_progress_crashes": int(self.crash_tracker.get("crashes", 0)),
            "crash_tracker": dict(self.crash_tracker),
            "last_driver_restart": self.last_restart,
            "driver_restart_retry": self.driver_restart_retry,
            "budget_settlement_driver": self.budget_settlement_driver,
            "reopen_epoch": self.observed_reopen_epoch,
            "at": now,
        }
        if recovery is not None:
            payload["recovery"] = dict(recovery)
        if extra:
            payload.update(extra)
        atomic_json(self.root / "desktop-watchdog-state.json", payload)
        return payload

    def _launch_or_respawn(self) -> Any:
        if callable(self.respawn_driver):
            return self.respawn_driver(self.instance_id)
        return self.supervisor.launch_driver(self.instance_id)

    def step(self) -> dict[str, Any]:
        now = float(self.clock())
        obs = read_driver_observation_readonly(self.root, self.run_id)
        if self.sdk is not None:
            summary = dict(self.sdk.get_run_summary(self.run_id)) if callable(getattr(self.sdk, "get_run_summary", None)) else {}
            run_state = str(summary.get("state") or obs.get("status") or "unknown")
            workflow_status = str(summary.get("sdk_workflow_status") or obs.get("status") or run_state)
            generation = int(summary.get("generation", obs.get("reopen_epoch", 0)) or 0)
            revision = int(summary.get("revision", obs.get("revision", 0)) or 0)
        else:
            if not sdk_state_db_path(self.root).is_file():
                raise ValueError("Watchdog requires an existing SDK store: .modport/sdk/state.sqlite3")
            summary = None
            raw_status = str(obs.get("status") or "unknown")
            run_state = "waiting" if raw_status in {"waiting", "parked_action_required"} else raw_status
            workflow_status = raw_status
            generation = int(obs.get("reopen_epoch", 0) or 0)
            revision = int(obs.get("revision", 0) or 0)

        obs_reopen_epoch = int(obs.get("reopen_epoch", 0) or 0)
        sql_cfg = read_sql_run_config_readonly(self.root, self.run_id)
        if obs_reopen_epoch > self.observed_reopen_epoch:
            header_path = self.root / "run.json"
            if header_path.is_file() and not header_path.is_symlink():
                try:
                    fresh_hdr = read_json(header_path, limit=262144)
                    if isinstance(fresh_hdr, dict) and fresh_hdr.get("run_id") == self.run_id:
                        self.header = fresh_hdr
                except Exception:
                    pass
            state_file = self.root / "desktop-watchdog-state.json"
            saved_wd = read_json(state_file, limit=65536) if state_file.is_file() and not state_file.is_symlink() else {}
            auth_cont = sql_cfg.get("continuation") if isinstance(sql_cfg.get("continuation"), Mapping) else {}
            auth_reset = bool(auth_cont.get("reset_watchdog"))
            file_reset = (
                isinstance(saved_wd, Mapping)
                and saved_wd.get("execution_run_id") == self.run_id
                and saved_wd.get("state") == "reopened"
                and int(saved_wd.get("reopen_epoch", 0) or 0) > self.observed_reopen_epoch
            )
            if auth_reset or file_reset:
                file_epoch = int(saved_wd.get("reopen_epoch", 0) or 0) if isinstance(saved_wd, Mapping) else 0
                self.observed_reopen_epoch = max(obs_reopen_epoch, file_epoch) if file_reset else obs_reopen_epoch
                self.header = read_json(self.root / "run.json")
                self.crash_tracker = {}
                self.last_restart = None
                self.driver_restart_retry = None
                self.last_recovery_block = None
                self.budget_settlement_driver = None
            else:
                self.observed_reopen_epoch = obs_reopen_epoch

        if self._is_suppressed():
            out = self._publish(state="terminal", reason="user_suppressed", now=now, business_state=run_state)
            from .lifecycle import is_hard_stop_error

            if run_state in {"succeeded", "cancelled"} or (run_state == "failed" and is_hard_stop_error(obs.get("error"))):
                self.store.release_workspace_if_quiescent(
                    self.instance_id,
                    self.root,
                    state=run_state,
                    watchdog_terminal=True,
                    expected_epoch=obs.get("reopen_epoch"),
                )
            return out

        if run_state in {"succeeded", "cancelled"}:
            out = self._publish(state="terminal", reason=f"sdk_{run_state}", now=now, business_state=run_state)
            self.store.release_workspace_if_quiescent(self.instance_id, self.root, state=run_state, watchdog_terminal=True, expected_epoch=obs.get("reopen_epoch"))
            return out

        if run_state == "waiting" or workflow_status in {"waiting", "parked_action_required"} or bool(obs.get("open_waits")):
            return self._publish(state="running", reason="open_coordination_wait", now=now, business_state=run_state)

        prog_key = business_progress_key(self.root, self.run_id, summary)
        if self.crash_tracker.get("progress_key") != prog_key:
            self.crash_tracker = {
                "progress_key": prog_key,
                "crashes": 0,
                "restarts": 0,
                "seen_dead": [],
                "backoff_until": 0.0,
                "cooldown_until": 0.0,
            }

        if breaker_open(self.crash_tracker, prog_key):
            if run_state not in TERMINAL and not obs.get("lease_held") and not is_driver_lease_held(self.root):
                from .lifecycle import settle_watchdog_terminal_run

                settled = settle_watchdog_terminal_run(
                    self.root,
                    self.run_id,
                    error={
                        "type": "ZeroProgressCrashCircuitBreaker",
                        "message": "watchdog zero-progress crash circuit breaker tripped",
                    },
                )
                if settled.get("settled"):
                    run_state = str(settled.get("status") or "failed")
            out = self._publish(state="terminal", reason="zero_progress_crash_circuit_breaker", now=now,
                                business_state=run_state, driver_identity="dead")
            self.store.release_workspace_if_quiescent(self.instance_id, self.root, state=run_state, watchdog_terminal=True, expected_epoch=obs.get("reopen_epoch"))
            return out
        driver_state, driver_marker = self._driver_identity(obs, now=now)
        if driver_state in {"alive", "unknown"} or driver_marker is None:
            return self._publish(
                state="running",
                reason=f"driver_{driver_state}",
                now=now,
                business_state=run_state,
                driver_identity=driver_state,
            )

        dead_id = f"{driver_marker['pid']}:{driver_marker['birth']}"
        from .lifecycle import compute_time_budget_state

        tstate = compute_time_budget_state(self.root, self.run_id, self.header, obs=obs, now=now)
        deadline_exhausted = bool(tstate["exhausted"])
        token_exhausted = bool(read_sdk_token_budget_readonly(self.root, self.run_id).get("exhausted"))
        if deadline_exhausted or token_exhausted:
            settlement_timed_out = (
                self.budget_settlement_driver == dead_id
                and isinstance(self.last_restart, dict)
                and (now - float(self.last_restart.get("at", 0.0) or 0.0)) >= 15.0
            )
            if (
                run_state == "failed"
                or (self.budget_settlement_driver is not None and self.budget_settlement_driver != dead_id)
                or settlement_timed_out
            ):
                if run_state not in TERMINAL:
                    from .lifecycle import settle_watchdog_terminal_run

                    budget_code = "budget_seconds_exhausted" if deadline_exhausted else "budget_tokens_exhausted"
                    settled = settle_watchdog_terminal_run(
                        self.root,
                        self.run_id,
                        error={
                            "type": "BudgetError",
                            "code": budget_code,
                            "message": "original execution budget exhausted",
                        },
                    )
                    if not settled.get("settled"):
                        return self._publish(
                            state="running",
                            reason="budget_settlement_lock_busy",
                            now=now,
                            business_state=run_state,
                            driver_identity="dead",
                        )
                    run_state = str(settled.get("status") or "failed")
                out = self._publish(
                    state="terminal",
                    reason="original_budget_exhausted",
                    now=now,
                    business_state=run_state,
                    driver_identity="dead",
                )
                if run_state in TERMINAL:
                    self.store.release_workspace_if_quiescent(self.instance_id, self.root, state=run_state, watchdog_terminal=True, expected_epoch=obs.get("reopen_epoch"))
                return out
            if self.budget_settlement_driver == dead_id:
                return self._publish(
                    state="running",
                    reason="driver_restart_already_requested",
                    now=now,
                    business_state=run_state,
                    driver_identity="dead",
                )
            self.budget_settlement_driver = dead_id
            self._launch_or_respawn()
            self.last_restart = {"pid": driver_marker["pid"], "birth": driver_marker["birth"], "generation": generation, "at": now}
            return self._publish(
                state="running",
                reason="original_budget_settlement_requested",
                now=now,
                business_state=run_state,
                driver_identity="dead",
            )

        local_ws = (self.header.get("request") or {}).get("local_workspace")
        if isinstance(local_ws, Mapping) and local_ws.get("mode") == "direct" and local_ws.get("path"):
            try:
                self.store.ensure_workspace_reserved(self.instance_id, str(local_ws["path"]))
            except (ValueError, OSError):
                return self._publish(
                    state="terminal",
                    reason="workspace_reservation_conflict",
                    now=now,
                    business_state=run_state,
                    driver_identity="dead",
                )

        same_retry = (
            isinstance(self.driver_restart_retry, dict)
            and self.driver_restart_retry.get("status") == "deferred"
            and self.driver_restart_retry.get("driver") == {"pid": driver_marker["pid"], "birth": driver_marker["birth"]}
        )
        if same_retry and now < float(self.driver_restart_retry.get("retry_after", 0.0)):  # type: ignore[union-attr]
            return self._publish(
                state="running",
                reason="driver_restart_deferred",
                now=now,
                business_state=run_state,
                driver_identity="dead",
            )

        same_last_restart = (
            not same_retry
            and isinstance(self.last_restart, dict)
            and self.last_restart.get("pid") == driver_marker["pid"]
            and self.last_restart.get("birth") == driver_marker["birth"]
        )
        if same_last_restart:
            last_at = float(self.last_restart.get("at", 0.0) or 0.0)  # type: ignore[union-attr]
            elapsed_since_restart = now - last_at
            if elapsed_since_restart < 15.0:
                return self._publish(
                    state="running",
                    reason="driver_restart_already_requested",
                    now=now,
                    business_state=run_state,
                    driver_identity="dead",
                )
            prelease_retries = int(self.crash_tracker.get("prelease_retries", 0) or 0)
            required_wait = 15.0 if prelease_retries == 0 else min(1800.0, 30.0 * (2 ** (prelease_retries - 1)))
            if elapsed_since_restart < required_wait:
                return self._publish(
                    state="running",
                    reason="driver_restart_deferred",
                    now=now,
                    business_state=run_state,
                    driver_identity="dead",
                    extra={"backoff_until": last_at + required_wait},
                )
            prelease_retries += 1
            self.crash_tracker["prelease_retries"] = prelease_retries
            if prelease_retries >= 6:
                self.crash_tracker["crashes"] = max(4, int(self.crash_tracker.get("crashes", 0) or 0))
                if run_state not in TERMINAL:
                    from .lifecycle import settle_watchdog_terminal_run

                    settled = settle_watchdog_terminal_run(
                        self.root,
                        self.run_id,
                        error={
                            "type": "ZeroProgressCrashCircuitBreaker",
                            "message": "watchdog pre-lease respawn retries exhausted",
                        },
                    )
                    if not settled.get("settled"):
                        return self._publish(
                            state="running",
                            reason="terminal_settlement_lock_busy",
                            now=now,
                            business_state=run_state,
                            driver_identity="dead",
                        )
                    run_state = str(settled.get("status") or "failed")
                out = self._publish(
                    state="terminal",
                    reason="zero_progress_crash_circuit_breaker",
                    now=now,
                    business_state=run_state,
                    driver_identity="dead",
                )
                self.store.release_workspace_if_quiescent(
                    self.instance_id, self.root, state=run_state, watchdog_terminal=True, expected_epoch=obs.get("reopen_epoch")
                )
                return out

        seen_dead = list(self.crash_tracker.get("seen_dead") or [])
        restarts = int(self.crash_tracker.get("restarts", 0))
        crashes = int(self.crash_tracker.get("crashes", 0))
        if dead_id not in seen_dead:
            self.crash_tracker["prelease_retries"] = 0
            seen_dead.append(dead_id)
            self.crash_tracker["seen_dead"] = seen_dead[-16:]
            if restarts > 0:
                crashes += 1
                self.crash_tracker["crashes"] = crashes
                if crashes >= 4:
                    if run_state not in TERMINAL:
                        from .lifecycle import settle_watchdog_terminal_run

                        settled = settle_watchdog_terminal_run(
                            self.root,
                            self.run_id,
                            error={
                                "type": "ZeroProgressCrashCircuitBreaker",
                                "message": "watchdog zero-progress crash circuit breaker tripped",
                            },
                        )
                        if not settled.get("settled"):
                            return self._publish(
                                state="running",
                                reason="terminal_settlement_lock_busy",
                                now=now,
                                business_state=run_state,
                                driver_identity="dead",
                            )
                        run_state = str(settled.get("status") or "failed")
                    out = self._publish(
                        state="terminal",
                        reason="zero_progress_crash_circuit_breaker",
                        now=now,
                        business_state=run_state,
                        driver_identity="dead",
                    )
                    self.store.release_workspace_if_quiescent(self.instance_id, self.root, state=run_state, watchdog_terminal=True, expected_epoch=obs.get("reopen_epoch"))
                    return out
                if crashes == 3:
                    cooldown_until = now + 1800.0
                    self.crash_tracker["cooldown_until"] = cooldown_until
                    return self._publish(
                        state="running",
                        reason="zero_progress_crash_cooldown",
                        now=now,
                        business_state=run_state,
                        driver_identity="dead",
                        extra={"cooldown_until": cooldown_until},
                    )
                backoff_until = now + 30.0 * (2 ** (crashes - 1))
                self.crash_tracker["backoff_until"] = backoff_until
                return self._publish(
                    state="running",
                    reason="driver_restart_deferred",
                    now=now,
                    business_state=run_state,
                    driver_identity="dead",
                    extra={"backoff_until": backoff_until},
                )

        cooldown_until = float(self.crash_tracker.get("cooldown_until", 0.0) or 0.0)
        if now < cooldown_until:
            return self._publish(
                state="running",
                reason="zero_progress_crash_cooldown",
                now=now,
                business_state=run_state,
                driver_identity="dead",
                extra={"cooldown_until": cooldown_until},
            )
        backoff_until = float(self.crash_tracker.get("backoff_until", 0.0) or 0.0)
        if now < backoff_until:
            return self._publish(
                state="running",
                reason="driver_restart_deferred",
                now=now,
                business_state=run_state,
                driver_identity="dead",
                extra={"backoff_until": backoff_until},
            )

        recovery_info: dict[str, Any] | None = None
        if run_state == "failed":
            if (
                isinstance(self.last_recovery_block, dict)
                and self.last_recovery_block.get("generation") == generation
                and self.last_recovery_block.get("revision") == revision
                and now < float(self.last_recovery_block.get("recheck_after", 0.0))
            ):
                return self._publish(
                    state="running",
                    reason="recovery_blocked",
                    now=now,
                    business_state=run_state,
                    driver_identity="dead",
                    recovery=self.last_recovery_block,
                )
            try:
                rec = dict(self._get_operations().watchdog_recover(self.root, self.run_id))
            except (BlockingIOError, DriverLeaseBusyError):
                rec = {"status": "blocked", "reason": "recovery_lock_busy", "run_id": self.run_id}
            recovery_info = rec
            if self._is_suppressed():
                return self._publish(state="terminal", reason="user_suppressed", now=now, business_state=run_state)
            if rec.get("status") == "terminal":
                out = self._publish(
                    state="terminal",
                    reason=str(rec.get("reason") or "recovery_terminal"),
                    now=now,
                    business_state=run_state,
                    driver_identity="dead",
                    recovery=rec,
                )
                self.store.release_workspace_if_quiescent(self.instance_id, self.root, state=run_state, watchdog_terminal=True, expected_epoch=obs.get("reopen_epoch"))
                return out
            if rec.get("status") == "blocked":
                block = {**rec, "generation": generation, "revision": revision, "recheck_after": now + 60.0}
                self.last_recovery_block = block
                return self._publish(
                    state="running",
                    reason="recovery_blocked",
                    now=now,
                    business_state=run_state,
                    driver_identity="dead",
                    recovery=block,
                )
            self.last_recovery_block = None
            if self.sdk is not None and callable(getattr(self.sdk, "get_run_summary", None)):
                generation = int(self.sdk.get_run_summary(self.run_id).get("generation", rec.get("generation", generation)) or 0)
            else:
                generation = int(rec.get("generation", read_driver_observation_readonly(self.root, self.run_id).get("reopen_epoch", generation)) or 0)

        try:
            self._launch_or_respawn()
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            self.driver_restart_retry = {
                "status": "deferred",
                "error": str(error)[:3000],
                "driver": {"pid": driver_marker["pid"], "birth": driver_marker["birth"]},
                "failed_at": now,
                "retry_after": now + 30.0,
            }
            return self._publish(
                state="running",
                reason="driver_restart_deferred",
                now=now,
                business_state=run_state,
                driver_identity="dead",
                recovery=recovery_info,
            )

        if same_retry and isinstance(self.driver_restart_retry, dict):
            self.driver_restart_retry = {**self.driver_restart_retry, "status": "resolved", "resolved_at": now}
        self.crash_tracker["restarts"] = int(self.crash_tracker.get("restarts", 0)) + 1
        self.last_restart = {"pid": driver_marker["pid"], "birth": driver_marker["birth"], "generation": generation, "at": now}
        return self._publish(
            state="running",
            reason="dead_driver_restarted",
            now=now,
            business_state=run_state,
            driver_identity="dead",
            recovery=recovery_info,
        )


def _terminate_child(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    except OSError:
        pass


def supervise_instance(data_root: str | Path, instance_id: str, *, poll_seconds: float = 2.0) -> int:
    """Run unified single-service supervision: lightweight watchdog loop + child `--worker` subprocess."""
    from .sdk_compat import require_compatible_storage

    store = DesktopState(data_root)
    store.get(instance_id)
    root = store.run_dir(instance_id)
    header = read_json(root / "run.json")
    execution_run_id = str(header["run_id"])
    try:
        if managed_instance_id(header) != instance_id or Path(header["run_dir"]).resolve() != root.resolve():
            raise ValueError("Registered instance does not match the frozen Run")
        if not sdk_state_db_path(root).is_file():
            raise ValueError("Watchdog requires an existing SDK store: .modport/sdk/state.sqlite3")
        require_compatible_storage(root)
    except BaseException as error:
        atomic_json(
            root / "desktop-watchdog-state.json",
            {
                "instance": instance_id,
                "execution_run_id": execution_run_id,
                "pid": os.getpid(),
                "birth": platform_runtime.process_birth(os.getpid()),
                "state": "failed",
                "error": str(error)[:3000],
                "at": time.time(),
            },
        )
        store.update_launch(instance_id, error=str(error)[:6000])
        raise

    supervisor = PersistentSupervisor(store)
    worker_proc: subprocess.Popen[Any] | None = None
    stop_requested = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    prev_term = signal.signal(signal.SIGTERM, _on_signal)
    prev_int = signal.signal(signal.SIGINT, _on_signal)
    try:
        def _spawn_worker(_iid: str) -> dict[str, Any]:
            nonlocal worker_proc
            if worker_proc is None or worker_proc.poll() is not None:
                if os.name == "nt":
                    from .platform_files import file_os as _fos

                    log_path = root / "desktop-driver.log"
                    fd = _fos.open(log_path, _fos.O_CREAT | _fos.O_WRONLY | _fos.O_APPEND | _fos.O_NOFOLLOW, 0o600)
                    with os.fdopen(fd, "ab") as log_stream:
                        worker_proc = subprocess.Popen(
                            supervisor.worker_command(instance_id),
                            stdin=subprocess.DEVNULL,
                            stdout=log_stream,
                            stderr=log_stream,
                            close_fds=True,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                else:
                    worker_proc = subprocess.Popen(
                        supervisor.worker_command(instance_id),
                        stdin=subprocess.DEVNULL,
                    )
            return {"kind": "worker_subprocess", "pid": worker_proc.pid}

        watchdog = DesktopWatchdog(store, instance_id, supervisor=supervisor, respawn_driver=_spawn_worker)
        status = watchdog.step()
        if status.get("state") == "terminal":
            if status.get("reason") != "user_suppressed":
                supervisor.disable_terminal_driver_unit(instance_id)
            return 0

        obs = read_driver_observation_readonly(root, execution_run_id)
        if (
            obs.get("status") not in TERMINAL
            and obs.get("status") not in {"waiting", "parked_action_required"}
            and not obs.get("open_waits")
            and not obs.get("lease_held")
            and not is_driver_lease_held(root)
        ):
            _spawn_worker(instance_id)

        interval = max(0.02, float(poll_seconds))
        while not stop_requested:
            time.sleep(interval)
            if worker_proc is not None and worker_proc.poll() is not None:
                worker_proc = None
            status = watchdog.step()
            if status.get("state") == "terminal":
                _terminate_child(worker_proc)
                if status.get("reason") != "user_suppressed":
                    supervisor.disable_terminal_driver_unit(instance_id)
                return 0
        _terminate_child(worker_proc)
        return 0
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)


def _scheduler_exit_code(code: int, *, platform_name: str | None = None) -> int:
    return 0 if code == 78 and (platform_name or platform.system()) in {"Windows", "Darwin"} else code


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


def _publish_worker_terminal(store, header, snapshot):
    from .evidence import workspace_lock
    from .native_projection import read_run_snapshot_readonly
    from .desktop_state import publish_snapshot

    root = Path(header["run_dir"])
    instance = root.name
    outcome = _result_marker(snapshot)
    with workspace_lock(root / ".locks" / "continuation"):
        current = read_run_snapshot_readonly(root, header["run_id"])
        keys = ("run_id", "generation", "revision", "state")
        if any(current.get(key) != snapshot.get(key) for key in keys):
            return outcome["exit_code"]
        published = publish_snapshot(header, current, force=True)
        if published and outcome["exit_code"] in {0, 78}:
            PersistentSupervisor(store).disable_terminal_driver_unit(instance)
    store.release_workspace_if_quiescent(instance, root, state=current["state"],
        watchdog_terminal=_watchdog_terminal_or_suppressed(root, instance, header), expected_epoch=current.get("sdk_reopen_epoch"))
    return outcome["exit_code"]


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
            from .native_projection import read_run_snapshot_readonly
            snap = read_run_snapshot_readonly(root, execution_run_id)
            if snap["state"] in TERMINAL:
                return _publish_worker_terminal(store, header, snap)

        restore_host_environment(store, instance_id)
        operations = operations or MigrationOperations()
        result = operations.resume(root, execution_run_id)
        if result.snapshot.get("run_id", execution_run_id) != execution_run_id:
            raise ValueError("SDK result belongs to a different execution Run")
        if result.snapshot["state"] in TERMINAL:
            return _publish_worker_terminal(store, header, result.snapshot)
        publish_snapshot_safely(header, result.snapshot, force=True)
        outcome = _result_marker(result.snapshot)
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


def _ensure_driver_stdio(data_root: str, instance: str) -> Any:
    """Attach desktop-driver.log when running under windowless pythonw.exe on Windows."""
    if sys.stdout is not None and sys.stderr is not None:
        return None
    try:
        from .platform_files import file_os as _fos

        store = DesktopState(data_root)
        log_path = store.run_dir(instance) / "desktop-driver.log"
        fd = _fos.open(log_path, _fos.O_CREAT | _fos.O_WRONLY | _fos.O_APPEND | _fos.O_NOFOLLOW, 0o600)
        stream = os.fdopen(fd, "a", encoding="utf-8", errors="replace", buffering=1)
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream
        return stream
    except Exception:
        return None


@click.command(
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Supervise or drive one registered ModPort desktop instance",
)
@click.option("--data-root", required=True)
@click.option("--instance", required=True)
@click.option("--worker", is_flag=True, help="Run the SDK workflow driver worker directly")
@click.option("--poll-seconds", type=float, default=2.0)
def _cli(data_root: str, instance: str, worker: bool, poll_seconds: float) -> int:
    log_handle = _ensure_driver_stdio(data_root, instance)
    try:
        if worker:
            return _scheduler_exit_code(run_instance(data_root, instance))
        store = DesktopState(data_root)
        header_path = store.run_dir(instance) / "run.json"
        header = read_json(header_path) if header_path.is_file() else {}
        if header.get("watchdog_policy", {}).get("enabled") is False:
            return _scheduler_exit_code(run_instance(data_root, instance))
        return supervise_instance(data_root, instance, poll_seconds=poll_seconds)
    finally:
        if log_handle is not None:
            try:
                log_handle.flush()
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        result = _cli.main(args=args, prog_name="modport-desktop-driver", standalone_mode=False)
    except click.exceptions.Exit as exc:
        return int(exc.exit_code)
    except click.ClickException as exc:
        exc.show()
        return int(exc.exit_code)
    return 0 if result is None else int(result)


if __name__ == "__main__":
    raise SystemExit(main())
