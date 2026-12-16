"""Host-owned versioned caches and serialized reusable target environments."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import threading
import time
from typing import Any
from uuid import uuid4

from .atomic_resource import atomic_publish_file, hold_flock, read_bounded_bytes, read_bounded_json
from .platform_files import assert_host_owned, assert_no_reparse, make_private_directory
from .platform_runtime import capture_started_process, process_birth, spawn_trusted, terminate_tree


class SharedEnvironmentOccupied(RuntimeError):
    """A previous command has not proved its descendants stopped."""


class SharedEnvironmentCancelled(RuntimeError):
    pass


def _safe_path(value: Path | str) -> Path:
    path = Path(value).expanduser()
    if ".." in path.parts:
        raise ValueError("shared storage path cannot contain parent traversal")
    path = path.absolute()
    for entry in reversed((path, *path.parents)):
        if entry.exists() or entry.is_symlink():
            assert_no_reparse(entry)
            if entry != path and not entry.is_dir():
                raise ValueError("shared storage ancestor must be a directory")
    return path


def _directory(path: Path) -> Path:
    return make_private_directory(_safe_path(path))


def _shared_directory(root: Path, path: Path) -> Path:
    relative = path.relative_to(root)
    current = _directory(root)
    for component in relative.parts:
        current = _directory(current / component)
    return current


_STORAGE_ROOT_OVERRIDE: ContextVar[str | None] = ContextVar("modport_storage_root", default=None)


def effective_storage_root_env() -> str | None:
    """Return the active thread/context-isolated storage root override or process env."""
    override = _STORAGE_ROOT_OVERRIDE.get()
    if isinstance(override, str) and override:
        return override
    env_val = os.environ.get("MODPORT_STORAGE_ROOT")
    return env_val if env_val else None


def subprocess_storage_env() -> dict[str, str] | None:
    """Build a child subprocess environment dict propagating any ContextVar storage root override."""
    override = effective_storage_root_env()
    if override and os.environ.get("MODPORT_STORAGE_ROOT") != override:
        return {**os.environ, "MODPORT_STORAGE_ROOT": override}
    return None


@contextmanager
def storage_root_context(storage: str | Path | None):
    """Bind `MODPORT_STORAGE_ROOT` to the current execution context without mutating `os.environ`."""
    if not storage:
        yield
        return
    token = _STORAGE_ROOT_OVERRIDE.set(str(storage))
    try:
        yield
    finally:
        _STORAGE_ROOT_OVERRIDE.reset(token)


def storage_root() -> Path:
    """Select the host override, checkout root, or installed application data."""
    override = effective_storage_root_env()
    if override:
        return _safe_path(override)
    checkout = Path(__file__).absolute().parents[2]
    if (checkout / "pyproject.toml").is_file() and (checkout / "src/modport").is_dir():
        return _safe_path(checkout)
    from .user_paths import data_root
    return _safe_path(data_root())


def encoded_component(value: str) -> str:
    """Encode a value reversibly, including case differences on Windows."""
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        raise ValueError("storage component requires a nonempty printable string")
    safe = b"abcdefghijklmnopqrstuvwxyz0123456789._-"
    encoded = "".join(chr(b) if b in safe else f"%{b:02X}" for b in value.encode("utf-8"))
    if encoded in {".", ".."} or encoded.endswith("."):
        encoded = encoded.replace(".", "%2E")
    if encoded.split(".")[0] in {
        "con", "prn", "aux", "nul",
        *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10)),
    }:
        encoded = "%" + f"{ord(encoded[0]):02X}" + encoded[1:]
    return encoded


def _version(value: str) -> str:
    encoded = encoded_component(value)
    if len(encoded) > 180:
        raise ValueError("version storage component is too long")
    return encoded


def _provenance_path(root: Path, value: str) -> Path:
    encoded = encoded_component(value)
    for index in range(0, len(encoded), 160):
        root /= "p-" + encoded[index : index + 160]
    return root / "_value"


def _read_json(path: Path) -> dict[str, Any]:
    return read_bounded_json(_safe_path(path), max_bytes=1024 * 1024, require_object=True)


def parse_wrapper_gradle_version(wrapper_properties: Path) -> str | None:
    """Decode Java .properties continuations/escapes and extract the Gradle version from distributionUrl."""
    raw = read_bounded_bytes(_safe_path(wrapper_properties), max_bytes=65536).decode("latin-1")
    lines: list[str] = []
    pending = ""
    for physical in raw.splitlines():
        line = physical.lstrip(" \t\f")
        pending = (pending + line) if pending else line
        if (len(pending) - len(pending.rstrip("\\"))) % 2:
            pending = pending[:-1]
            continue
        lines.append(pending)
        pending = ""
    if pending:
        lines.append(pending)
    for line in lines:
        stripped = line.lstrip(" \t\f")
        if not stripped or stripped.startswith(("#", "!")):
            continue
        m = re.match(r"distributionUrl(?:\s*[=:]\s*|\s+)(.*)\Z", stripped)
        if not m:
            continue
        val = re.sub(r"\\(.)", r"\1", m.group(1)).strip()
        vm = re.search(r"/gradle-([A-Za-z0-9.+-]+)-(?:bin|all)\.zip\Z", val)
        if vm:
            return vm.group(1)
    return None


@dataclass(frozen=True)
class SharedEnvironmentLayout:
    storage_root: Path
    cache_root: Path
    environment_root: Path | None
    gradle_user_home: Path | None
    gradle_build_cache: Path
    project_cache_root: Path | None
    project_build_root: Path | None
    minecraft_artifacts_root: Path | None
    reset_world: bool = False
    cow_runtime: bool = False

    @property
    def lease_paths(self) -> tuple[Path, ...]:
        return tuple(
            sorted(
                {
                    p
                    for p in (
                        None if self.cow_runtime else self.environment_root,
                        self.gradle_user_home,
                        self.gradle_build_cache,
                        self.project_cache_root,
                        self.project_build_root,
                        self.minecraft_artifacts_root,
                    )
                    if p is not None
                },
                key=str,
            )
        )


def shared_environment_layout(
    run_root: Path | str, *,
    payload: Mapping[str, Any] | None = None,
    options: Mapping[str, Any] | None = None,
    worktree: Path | str | None = None,
) -> SharedEnvironmentLayout:
    """Resolve shared paths from LockedManifest and persisted modport_run_config."""
    payload, options = payload or {}, options or {}
    run_root_p = Path(run_root)
    root = storage_root()
    cache = root / "cache"
    manifest_path = _safe_path(run_root_p / "artifacts/locked-manifest.json")
    manifest = _read_json(manifest_path) if manifest_path.exists() else {}
    request = manifest.get("request", payload.get("request", payload))
    if not isinstance(request, Mapping):
        raise ValueError("source request provenance must be an object")
    prefer_wrapper = options.get("prefer_wrapper", False)
    if type(prefer_wrapper) is not bool:
        raise ValueError("prefer_wrapper must be an explicit boolean")
    gradle = None if prefer_wrapper else manifest.get("gradle_version")
    if not gradle and worktree is not None:
        wrapper = _safe_path(Path(worktree) / "gradle/wrapper/gradle-wrapper.properties")
        if wrapper.is_file():
            gradle = parse_wrapper_gradle_version(wrapper)
    gradle_home = cache / "gradle" / _version(gradle) if gradle else None
    minecraft = manifest.get("minecraft_version")
    loader = manifest.get("loader_version") or manifest.get("neoforge_version")
    target_loader = str(manifest.get("target_loader") or request.get("target_loader") or "neoforge").strip().lower()
    environment = artifacts = project = None
    if minecraft and loader:
        stack_prefix = "neoforge-" if target_loader == "neoforge" else f"{_version(target_loader)}-"
        stack = Path(_version(minecraft)) / (stack_prefix + _version(loader))
        environment = root / "test-environments" / stack
        selection = options.get("target_runtime_selection")
        if selection is None and (run_root_p / ".modport" / "sdk" / "state.sqlite3").is_file():
            from .lifecycle import read_run_config_readonly
            selection = read_run_config_readonly(run_root_p).get("target_runtime_selection")
        if selection is not None:
            from .runtime_selection import validate_runtime_selection
            selection = validate_runtime_selection(selection)
            environment = environment / "isolated" / selection["environment_id"]
        artifacts = cache / "minecraft" / stack / "moddev-artifacts"
        repository = request.get("source_repository")
        if repository:
            project = _provenance_path(cache / "projects", repository)
            subdirectory = request.get("source_subdirectory", request.get("project_subdirectory"))
            if subdirectory:
                project = _provenance_path(project / "subdirectory", subdirectory)
            project /= stack
    reset = options.get("reset_world", request.get("test_world_reset", False))
    if type(reset) is not bool:
        raise ValueError("reset_world must be an explicit boolean")
    result = SharedEnvironmentLayout(
        root, cache, environment, gradle_home,
        cache / "gradle-build-cache", project, project / "build" if project else None,
        artifacts, reset, cow_runtime=not options.get("host_runtime_recovery"),
    )
    for path in result.lease_paths:
        _safe_path(path)
    return result


def static_source_contexts(
    run_root: Path | str, *, payload: Any = None, source_storage_root: Path | str | None = None,
) -> dict[str, dict[str, str]]:
    """Bind original and target source text separately from mutable build caches."""
    manifest_path = _safe_path(Path(run_root) / "artifacts/locked-manifest.json")
    manifest = _read_json(manifest_path) if manifest_path.exists() else {}
    payload = payload or {}
    request = manifest.get("request", payload.get("request", payload))
    if not isinstance(request, Mapping):
        raise ValueError("source request provenance must be an object")
    tgt_loader = str(manifest.get("target_loader") or request.get("target_loader") or "neoforge").strip().lower()
    tgt_version = manifest.get("loader_version") or manifest.get("neoforge_version")
    tgt_dir = "moddev-artifacts" if tgt_loader == "neoforge" else f"{tgt_loader}-artifacts"
    result: dict[str, dict[str, str]] = {}
    for context, minecraft, loader, version, directory in (
        ("original", request.get("source_minecraft"), request.get("source_loader"), request.get("source_loader_version"), "static-sources"),
        ("target", manifest.get("minecraft_version"), tgt_loader, tgt_version, tgt_dir),
    ):
        if not all(isinstance(v, str) and v for v in (minecraft, loader, version)):
            continue
        storage = _safe_path(source_storage_root) if source_storage_root is not None else storage_root()
        path = storage / "cache/minecraft" / _version(minecraft) / (_version(loader) + "-" + _version(version)) / directory
        result[context] = {"root": str(_safe_path(path)), "minecraft": minecraft, "loader": loader, "loader_version": version}
        if context == "target" and isinstance(request.get("source_repository"), str) and request["source_repository"]:
            proj_path = _provenance_path(storage / "cache" / "projects", request["source_repository"])
            subdir = request.get("source_subdirectory", request.get("project_subdirectory"))
            if isinstance(subdir, str) and subdir:
                proj_path = _provenance_path(proj_path / "subdirectory", subdir)
            stack_prefix = "neoforge-" if loader == "neoforge" else f"{_version(loader)}-"
            proj_mc_art = proj_path / _version(minecraft) / (stack_prefix + _version(version)) / "build" / "minecraft-artifacts"
            result[context]["project_artifacts_root"] = str(_safe_path(proj_mc_art))
        java = request.get("source_java") if context == "original" else manifest.get("java_version")
        if java is not None:
            result[context]["java"] = str(java)
        gradle = manifest.get("gradle_version")
        caches = [storage / "cache/gradle" / _version(gradle)] if gradle else sorted((storage / "cache/gradle").glob("*"))
        if loader == "neoforge":
            for cache in caches:
                sources = cache / "caches/modules-2/files-2.1/net.neoforged/neoforge" / _version(version)
                if gradle or sources.is_dir():
                    result[context]["loader_sources_root"] = str(_safe_path(sources))
                    break
        elif loader == "forge":
            coord = version if version.startswith(minecraft + "-") else minecraft + "-" + version
            for cache in caches:
                sources = cache / "caches/modules-2/files-2.1/net.minecraftforge/forge" / _version(coord)
                if gradle or sources.is_dir():
                    result[context]["loader_sources_root"] = str(_safe_path(sources))
                    break
        elif loader == "fabric":
            for cache in caches:
                sources = cache / "caches/modules-2/files-2.1/net.fabricmc/fabric-loader" / _version(version)
                if gradle or sources.is_dir():
                    result[context]["loader_sources_root"] = str(_safe_path(sources))
                    break
    return result


def _check_authority(deadline_epoch: float, is_active: Callable[[], bool]) -> None:
    if not is_active():
        raise SharedEnvironmentCancelled("command cancelled while using shared environment")
    if time.time() >= deadline_epoch:
        raise TimeoutError("original command deadline expired in shared environment")


def _deadline(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("shared command requires its original finite deadline")
    return float(value)


def _lock_path(root: Path, path: Path) -> Path:
    relative = path.relative_to(root)
    if not relative.parts or relative.parts[0] not in {"cache", "test-environments"}:
        raise ValueError("shared lease is outside the designated storage directories")
    return root / ".modport-shared-locks" / relative / "lease.lock"


def active_shared_environment_owner(context_obj: Any = None, *, run_dir: Path | str | None = None) -> dict[str, Any] | None:
    """Copy the active host SDK context identity and single-DB state path."""
    from .execution_budget import current_sdk_context
    from .sdk_compat import sdk_state_db_path

    context = current_sdk_context()
    if context is None:
        return None
    eff_run_dir = run_dir or getattr(context_obj, "run_dir", None)
    if not isinstance(eff_run_dir, (str, Path)):
        return None
    root_path = _safe_path(eff_run_dir)
    cmd = getattr(context, "command", None)
    exec_id = getattr(cmd, "execution_id", None) or getattr(context_obj, "command_id", None)
    if not isinstance(exec_id, str) or not exec_id:
        return None
    run_id = getattr(cmd, "correlation_id", None)
    source_id = getattr(context, "source_id", None)
    binding_path = root_path / "artifacts" / "monitor" / "sdk-observation-binding.json"
    if (not run_id or not source_id) and binding_path.is_file() and not binding_path.is_symlink():
        try:
            binding_doc = json.loads(binding_path.read_text(encoding="utf-8"))
            if isinstance(binding_doc, Mapping):
                run_id = run_id or binding_doc.get("run_id")
                st = binding_doc.get("storage") if isinstance(binding_doc.get("storage"), Mapping) else {}
                source_id = source_id or st.get("source_id")
        except (OSError, ValueError):
            pass
    run_id = str(run_id or getattr(context_obj, "run_id", "") or "")
    source_id = str(source_id or "modport-sdk-0.9")
    task_id = getattr(context, "activity_task_id", None)
    if task_id is None and str(getattr(context_obj, "run_id", "") or "") == run_id:
        task_id = getattr(context_obj, "task_id", None)
    lease = getattr(context, "lease", None)
    attempt = int(getattr(lease, "attempt", getattr(context_obj, "attempt", 1)) or 1)
    fence = int(getattr(lease, "fence", 1) or 1)
    return _owner({
        "run_dir": str(root_path), "run_id": run_id, "task_id": str(task_id) if task_id else None,
        "state_path": str(sdk_state_db_path(root_path)), "source_id": source_id,
        "execution_id": exec_id, "attempt": attempt, "fence": fence,
    })


def _owner(value: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    from .sdk_compat import sdk_state_db_path

    if not isinstance(value, Mapping):
        raise ValueError("shared command owner must be a mapping")
    for key in ("run_dir", "run_id", "source_id", "execution_id"):
        if not isinstance(value.get(key), str) or not value[key]:
            raise ValueError("shared command owner requires its host SDK storage and execution identity")
    raw_state = value.get("state_path") or value.get("kernel_path")
    if not isinstance(raw_state, str) or not raw_state:
        raise ValueError("shared command owner requires single-DB state_path")
    if any(type(value.get(key)) is not int or value[key] < 1 for key in ("attempt", "fence")):
        raise ValueError("shared command owner requires exact SDK attempt and fence")
    root = _safe_path(value["run_dir"])
    state_file = _safe_path(raw_state)
    expected_state = _safe_path(sdk_state_db_path(root))
    if state_file != expected_state:
        raise ValueError("shared command owner DB path is outside its Run storage")
    return {
        "run_dir": str(root), "run_id": value["run_id"], "task_id": value.get("task_id"),
        "state_path": str(expected_state), "source_id": value["source_id"],
        "execution_id": value["execution_id"], "attempt": value["attempt"], "fence": value["fence"],
    }


def _sdk_cleanup_confirmed(
    owner: Mapping[str, Any] | None, deadline_epoch: float, is_active: Callable[[], bool],
) -> bool:
    """Read exact native process cleanup proof read-only from `.modport/sdk/state.sqlite3`."""
    if owner is None:
        return False
    try:
        from .sdk_compat import open_sdk_state_readonly

        _check_authority(deadline_epoch, is_active)
        norm = _owner(owner)
        assert norm is not None
        state_file = _safe_path(norm["state_path"])
        assert_host_owned(state_file)
        if not state_file.is_file() or state_file.is_symlink():
            return False
        conn = open_sdk_state_readonly(state_file)
        try:
            rows = conn.execute(
                "SELECT event_type, payload_json FROM wf_trace WHERE run_id = ? ORDER BY seq DESC LIMIT 200",
                (norm["run_id"],),
            ).fetchall()
            for r in rows:
                if str(r["event_type"]) != "process_cleanup":
                    continue
                payload = json.loads(r["payload_json"]) if r["payload_json"] else {}
                if (
                    isinstance(payload, Mapping)
                    and payload.get("execution_id") == norm["execution_id"]
                    and payload.get("attempt") == norm["attempt"]
                    and payload.get("fence") == norm["fence"]
                ):
                    return payload.get("state") == "confirmed"
        finally:
            conn.close()
    except SharedEnvironmentCancelled:
        raise
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error):
        return False
    return False


def _pid_namespace() -> int | None:
    try:
        return os.stat("/proc/self/ns/pid").st_ino
    except OSError:
        return None


def _local_wrapper_tree_dead(occupied: Mapping[str, Any]) -> bool:
    """True only when the recording wrapper and every process it owned are gone."""
    if not sys.platform.startswith("linux"):
        return False
    namespace = _pid_namespace()
    pid, birth = occupied.get("wrapper_pid"), occupied.get("wrapper_birth")
    if (
        namespace is None
        or occupied.get("pid_ns_ino") != namespace
        or type(pid) is not int
        or not isinstance(birth, str)
        or not birth
    ):
        return False
    lease_tag = occupied.get("lease_tag")
    has_lease_tag = isinstance(lease_tag, str) and bool(lease_tag)
    env_tagged = occupied.get("env_tagged") is True
    if not has_lease_tag and not env_tagged:
        return False
    if process_birth(pid) == birth:
        return False
    needles: list[bytes] = []
    if has_lease_tag:
        needles.append(b"MODPORT_LEASE_TAG=" + str(lease_tag).encode())
    if env_tagged:
        owner = occupied.get("owner")
        execution = owner.get("execution_id") if isinstance(owner, Mapping) else None
        if not isinstance(execution, str) or not execution:
            if not needles:
                return False
        else:
            needles.append(b"MODPORT_EXECUTION_ID=" + execution.encode())
    if not needles:
        return False
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            env_items = (entry / "environ").read_bytes().split(b"\0")
            if any(needle in env_items for needle in needles):
                return False
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            return False
    return True


def _verify_probe_tx_output(
    probe_ver: Mapping[str, Any],
    stdout_text: str,
    *,
    stderr_text: str = "",
) -> list[str]:
    from .client_harness import CLIENT_STAGES, collect_client_diagnostics
    from .neoforge_probe import parse_probe_report, scan_log_resource_errors
    from .probe_contract import validate_probe_report_against_contract

    side = str(probe_ver.get("side") or "server")
    execution_id = str(probe_ver.get("execution_id") or "")
    nonce = str(probe_ver.get("nonce") or "")
    expected_mods = [str(m) for m in (probe_ver.get("expected_mods") or ()) if str(m)]
    target_loader = str(probe_ver.get("target_loader") or "neoforge")
    target_mc = str(probe_ver.get("target_minecraft") or "").strip() or None
    fatal_only = bool(probe_ver.get("fatal_only_log_scan"))
    reasons: list[str] = []
    try:
        parsed = parse_probe_report(stdout_text, side=side, execution_id=execution_id, nonce=nonce)
    except ValueError as exc:
        return [f"probe report invalid: {exc}"]
    contract_errs = validate_probe_report_against_contract(
        parsed,
        side=side,
        expected_mods=expected_mods,
        target_loader=target_loader,
        target_minecraft=target_mc,
        expect_pass=True,
    )
    if contract_errs:
        reasons.append(f"probe contract errors ({len(contract_errs)}): {contract_errs[0]}")
    loaded_set = {str(m).strip() for m in (parsed.get("loaded_mods") or ()) if str(m).strip()}
    reported_missing = [str(m).strip() for m in (parsed.get("missing_mods") or ()) if str(m).strip()]
    unreported_missing = [m for m in expected_mods if m not in loaded_set and m not in reported_missing]
    if reported_missing or unreported_missing:
        reasons.append(f"probe missing expected mods: {[*reported_missing, *unreported_missing]}")
    if parsed.get("errors"):
        reasons.append("probe reported runtime errors")
    if parsed.get("status") != "passed":
        reasons.append(f"probe status {parsed.get('status')!r}")
    if side == "client":
        if not parsed.get("reached_title"):
            reasons.append("client probe did not reach TitleScreen")
        client_diag = collect_client_diagnostics(stdout_text, execution_id=execution_id)
        seen_stages: list[str] = []
        for rec in client_diag.get("records") or ():
            if isinstance(rec, Mapping) and rec.get("stage") in CLIENT_STAGES and rec["stage"] not in seen_stages:
                seen_stages.append(str(rec["stage"]))
        if (
            client_diag.get("status") != "finished"
            or int(client_diag.get("error_count") or 0) > 0
            or "title" not in seen_stages
            or "finished" not in seen_stages
        ):
            reasons.append(f"client lifecycle diagnostics incomplete (status={client_diag.get('status')!r})")
    combined_text = f"{stdout_text}\n{stderr_text}" if stderr_text else stdout_text
    res_errors = scan_log_resource_errors(combined_text, expected_mods, fatal_only=fatal_only)
    if res_errors:
        reasons.append(f"probe log resource errors ({len(res_errors)})")
    return reasons


@contextmanager
def shared_environment_lease(
    root: Path | str, paths: Sequence[Path | str], *, deadline_epoch: float,
    is_active: Callable[[], bool] = lambda: True, shared_paths: Sequence[Path | str] = (),
):
    """Acquire stable host locks in deterministic order via atomic_resource.hold_flock."""
    deadline_epoch = _deadline(deadline_epoch)
    root_p = _safe_path(root)
    exclusive_set = {_lock_path(root_p, _safe_path(path)) for path in paths}
    shared_set = {_lock_path(root_p, _safe_path(path)) for path in shared_paths} - exclusive_set
    all_locks = sorted(exclusive_set | shared_set, key=str)
    exclusive_locks = sorted(exclusive_set, key=str)
    with ExitStack() as stack:
        for path in all_locks:
            _shared_directory(root_p, path.parent)
            is_shared = path in shared_set
            while True:
                _check_authority(deadline_epoch, is_active)
                cm = hold_flock(path, shared=is_shared, blocking=False)
                acquired = cm.__enter__()
                if not acquired:
                    cm.__exit__(None, None, None)
                    time.sleep(min(0.05, max(0.0, deadline_epoch - time.time())))
                    continue
                stack.callback(cm.__exit__, None, None, None)
                break
            assert_host_owned(path)
            if not is_shared:
                marker = path.with_name("occupied.json")
                if marker.exists() or marker.is_symlink():
                    occupied = _read_json(marker)
                    confirmed = (
                        _sdk_cleanup_confirmed(occupied.get("owner"), deadline_epoch, is_active)
                        or _local_wrapper_tree_dead(occupied)
                    )
                    _check_authority(deadline_epoch, is_active)
                    if confirmed:
                        marker.unlink()
                    else:
                        raise SharedEnvironmentOccupied(f"previous shared command cleanup is unconfirmed: {marker}")
        _check_authority(deadline_epoch, is_active)
        for path in paths:
            _shared_directory(root_p, Path(path))
        yield tuple(exclusive_locks)


def prepare_leased_command(
    argv: Sequence[str], *, layout: SharedEnvironmentLayout, cwd: Path | str,
    spec_path: Path | str, deadline_epoch: float, owner: Mapping[str, Any] | None = None,
    recovery_operation: Mapping[str, Any] | None = None, runtime_tx: Mapping[str, Any] | None = None,
) -> list[str]:
    """Publish a host-only command specification and return its wrapper argv."""
    deadline_epoch = _deadline(deadline_epoch)
    if not argv or any(not isinstance(item, str) or "\x00" in item for item in argv):
        raise ValueError("shared command requires valid executable arguments")
    path = _safe_path(spec_path)
    norm_owner = _owner(owner)
    if norm_owner is not None and _safe_path(norm_owner["run_dir"]) not in path.parents:
        raise ValueError("shared command specification differs from active SDK Run storage")
    _directory(path.parent)
    atomic_publish_file(
        path,
        json.dumps(
            {
                "argv": list(argv),
                "cwd": str(_safe_path(cwd)),
                "storage_root": str(layout.storage_root),
                "lease_paths": [str(p) for p in layout.lease_paths],
                "shared_lease_paths": (
                    [str(layout.environment_root)]
                    if (layout.cow_runtime and layout.environment_root is not None)
                    else []
                ),
                "deadline_epoch": deadline_epoch,
                "owner": norm_owner,
                "recovery_operation": recovery_operation,
                "runtime_tx": dict(runtime_tx) if runtime_tx is not None else None,
                "env_tagged": bool(layout.cow_runtime),
            },
            ensure_ascii=False,
        ).encode("utf-8"),
    )
    source = str(Path(__file__).absolute().parent.parent)
    bootstrap = f"import sys; sys.path.insert(0, {source!r}); from modport.shared_environment import main; raise SystemExit(main())"
    return [sys.executable, "-I", "-c", bootstrap, "run", "--spec", str(path)]


def _enable_subreaper() -> None:
    if sys.platform.startswith("linux"):
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "cannot establish shared command descendant containment")
    elif os.name != "nt" and sys.platform != "darwin":
        raise RuntimeError("shared command descendant containment is unavailable on this platform")


def _cleanup_descendants() -> bool:
    """Reap a dedicated POSIX wrapper's adopted children after group cleanup via psutil."""
    if os.name == "nt":
        return True
    import psutil

    until = time.monotonic() + 5.0
    empty = 0
    while time.monotonic() < until:
        try:
            children = psutil.Process(os.getpid()).children(recursive=True)
        except (psutil.Error, OSError):
            return False
        for child in children:
            try:
                child.kill()
            except (psutil.NoSuchProcess, psutil.Error, OSError):
                pass
            try:
                os.waitpid(child.pid, os.WNOHANG)
            except ChildProcessError:
                pass
        empty = empty + 1 if not children else 0
        if empty >= 2:
            return True
        time.sleep(0.05)
    return False


def run_leased_command(spec: Mapping[str, Any]) -> int:
    """Execute one sandbox command while the host owns its directory leases."""
    _enable_subreaper()
    cancelled = threading.Event()
    process = None
    previous: dict[int, Any] = {}

    def cancel(*_: Any) -> None:
        cancelled.set()

    for number in (signal.SIGTERM, signal.SIGINT):
        previous[number] = signal.signal(number, cancel)
    try:
        root = _safe_path(spec["storage_root"])
        paths = [_safe_path(path) for path in spec["lease_paths"]]
        shared_paths = [_safe_path(path) for path in (spec.get("shared_lease_paths") or ())]
        deadline = _deadline(spec["deadline_epoch"])
        runtime_tx_spec = spec.get("runtime_tx")
        lease_tag = uuid4().hex
        try:
            with ExitStack() as run_stack:
                locks = run_stack.enter_context(
                    shared_environment_lease(
                        root, paths, deadline_epoch=deadline,
                        is_active=lambda: not cancelled.is_set(), shared_paths=shared_paths,
                    )
                )
                if isinstance(runtime_tx_spec, Mapping) and runtime_tx_spec.get("readonly") is True:
                    from .runtime_cow import hold_baseline_read_lock, release_readonly_pin
                    run_stack.enter_context(
                        hold_baseline_read_lock(Path(runtime_tx_spec["scope_root"]), int(runtime_tx_spec["base_seq"]))
                    )
                    release_readonly_pin(runtime_tx_spec["scope_root"], runtime_tx_spec.get("nonce"))
                elif isinstance(runtime_tx_spec, Mapping) and runtime_tx_spec.get("tx_dir"):
                    from .runtime_cow import _active_tx_lock_path
                    run_stack.enter_context(
                        hold_flock(
                            _active_tx_lock_path(Path(runtime_tx_spec["scope_root"]), Path(str(runtime_tx_spec["tx_dir"])).name),
                            blocking=False,
                        )
                    )
                markers = [path.with_name("occupied.json") for path in locks]
                for marker in markers:
                    atomic_publish_file(
                        marker,
                        json.dumps({
                            "wrapper_pid": os.getpid(), "wrapper_birth": process_birth(os.getpid()),
                            "pid_ns_ino": _pid_namespace(), "env_tagged": spec.get("env_tagged") is True,
                            "lease_tag": lease_tag,
                            "cleanup_confirmed": False, "owner": _owner(spec.get("owner")),
                        }).encode("utf-8"),
                    )
                confirmed = False
                exit_code, timed_out = None, False
                capture = None
                capture_started = capture_completed = False
                monitor_stop = threading.Event()
                watcher = None
                probe_ver = runtime_tx_spec.get("probe_verification") if isinstance(runtime_tx_spec, Mapping) else None
                max_capture_bytes = 16 * 1024 * 1024 if isinstance(probe_ver, Mapping) else 0
                try:
                    _check_authority(deadline, lambda: not cancelled.is_set())
                    child_env = {**os.environ, "MODPORT_LEASE_TAG": lease_tag}
                    process = spawn_trusted(spec["argv"], cwd=_safe_path(spec["cwd"]), environment=child_env)

                    def watch_cancel() -> None:
                        while not monitor_stop.wait(0.05):
                            if cancelled.is_set():
                                terminate_tree(process)
                                return

                    watcher = threading.Thread(target=watch_cancel, daemon=True)
                    watcher.start()

                    def stream(name: str, data: bytes) -> None:
                        target = sys.stdout.buffer if name == "stdout" else sys.stderr.buffer
                        target.write(data)
                        target.flush()

                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise TimeoutError("original command deadline expired before launch capture")
                    capture_started = True
                    capture = capture_started_process(process, timeout=remaining, max_output_bytes=max_capture_bytes, on_chunk=stream)
                    capture_completed = True
                    exit_code, timed_out = capture.returncode, bool(capture.timed_out)
                    if cancelled.is_set():
                        raise SharedEnvironmentCancelled("shared environment command cancelled")
                    if capture.timed_out:
                        raise TimeoutError("original command deadline expired during execution")
                    return capture.returncode if capture.returncode is not None else 1
                finally:
                    monitor_stop.set()
                    if watcher is not None:
                        watcher.join(timeout=5.0)
                    if process is not None and not capture_started:
                        terminate_tree(process)
                        if os.name == "nt":
                            process.close()
                    confirmed = _cleanup_descendants() if os.name != "nt" else (capture_completed or not capture_started)
                    if spec.get("runtime_tx") is not None:
                        try:
                            from .runtime_cow import settle_spec
                            extra_reasons: list[str] = []
                            if (
                                isinstance(probe_ver, Mapping)
                                and exit_code == 0
                                and not timed_out
                                and not cancelled.is_set()
                                and confirmed
                            ):
                                stdout_text = capture.stdout.decode("utf-8", errors="replace") if capture is not None else ""
                                stderr_text = capture.stderr.decode("utf-8", errors="replace") if capture is not None else ""
                                extra_reasons = _verify_probe_tx_output(probe_ver, stdout_text, stderr_text=stderr_text)
                            settle_spec(
                                spec["runtime_tx"], exit_code=exit_code, timed_out=timed_out,
                                cancelled=cancelled.is_set(), cleanup_confirmed=confirmed,
                                extra_reasons=extra_reasons,
                            )
                        except Exception as error:
                            print(f"runtime transaction settlement failed: {error}", file=sys.stderr, flush=True)
                    if confirmed:
                        for marker in markers:
                            marker.unlink()
                    else:
                        raise SharedEnvironmentOccupied("shared command descendant cleanup is unconfirmed; occupied markers retained")
        finally:
            if isinstance(runtime_tx_spec, Mapping) and runtime_tx_spec.get("readonly") is True:
                from .runtime_cow import release_readonly_pin
                release_readonly_pin(runtime_tx_spec["scope_root"], runtime_tx_spec.get("nonce"))
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run",))
    parser.add_argument("--spec", required=True)
    args = parser.parse_args(argv)
    try:
        return run_leased_command(_read_json(Path(args.spec)))
    except (OSError, ValueError, TimeoutError, SharedEnvironmentOccupied, SharedEnvironmentCancelled) as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
