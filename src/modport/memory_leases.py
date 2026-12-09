"""Shared memory reservations held while a production worker executes.

Advisory locks, rather than PID numbers, identify live reservations across PID namespaces.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import math
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import Any
import uuid

from . import platform_files as fcntl
from .atomic_resource import fsync_path
from .memory_admission import MemoryPolicy, host_memory_snapshot
from .platform_files import file_os as os
from .platform_files import host_user_key, make_private_directory, metadata_is_host_owned

_LEASE_NAME = re.compile(r"[a-f0-9]{32}\.lease")
_STALE_NAME = re.compile(r"([a-f0-9]{32})\.stale-([0-9]+)")
_TMP_LEASE_NAME = re.compile(r"\.tmp-[a-f0-9]{32}(?:\.lease)?")
_STALE_LEASE_GRACE_SECONDS = 3.0


class MemoryLeaseError(RuntimeError):
    pass


def _open_directory(directory: Path | str) -> int:
    path = Path(directory).absolute()
    if os.name == "nt":
        make_private_directory(path)
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or path.resolve() != path
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o077
    ):
        raise MemoryLeaseError("memory reservation directory must be private and owned by this user")
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)


def _open_file(directory: int, name: str, flags: int, mode: int = 0o600) -> int:
    descriptor = os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=directory)
    metadata = os.fstat(descriptor)
    if not stat.S_ISREG(metadata.st_mode) or not metadata_is_host_owned(metadata, private_mask=0o077):
        os.close(descriptor)
        raise MemoryLeaseError("unsafe memory reservation file")
    return descriptor


def _reservation(descriptor: int) -> tuple[int, int]:
    os.lseek(descriptor, 0, os.SEEK_SET)
    data = os.read(descriptor, 4097)
    if len(data) > 4096:
        raise MemoryLeaseError("oversized memory reservation")
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError) as error:
        raise MemoryLeaseError("invalid memory reservation") from error
    if (
        not isinstance(value, dict)
        or value.get("version") != 1
        or type(value.get("bytes")) is not int
        or value["bytes"] <= 0
        or type(value.get("guard")) is not int
        or value["guard"] < 0
    ):
        raise MemoryLeaseError("invalid memory reservation")
    return value["bytes"], value["guard"]


def _reservations(directory: int, *, stale_grace_seconds: float, now: Any) -> tuple[int, int]:
    total, guard = 0, 0
    for name in os.listdir(directory):
        if _TMP_LEASE_NAME.fullmatch(name):
            try:
                tmp_fd = _open_file(directory, name, os.O_RDWR)
            except (FileNotFoundError, MemoryLeaseError, OSError):
                continue
            try:
                try:
                    fcntl.flock(tmp_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    try:
                        os.unlink(name, dir_fd=directory)
                        os.fsync(directory)
                    except OSError:
                        pass
            finally:
                os.close(tmp_fd)
            continue
        live = _LEASE_NAME.fullmatch(name)
        stale = _STALE_NAME.fullmatch(name)
        if live is None and stale is None:
            continue
        try:
            descriptor = _open_file(directory, name, os.O_RDWR)
        except FileNotFoundError:
            continue
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                reserved, r_guard = _reservation(descriptor)
                total += reserved
                guard = max(guard, r_guard)
            else:
                reserved, r_guard = _reservation(descriptor)
                if live is not None:
                    expires_ns = int((now() + stale_grace_seconds) * 1_000_000_000)
                    stale_name = live.group(0)[: -len(".lease")] + f".stale-{expires_ns}"
                    os.rename(name, stale_name, src_dir_fd=directory, dst_dir_fd=directory)
                    os.fsync(directory)
                    total += reserved
                    guard = max(guard, r_guard)
                elif stale is not None and int(stale.group(2)) > int(now() * 1_000_000_000):
                    total += reserved
                    guard = max(guard, r_guard)
                else:
                    os.unlink(name, dir_fd=directory)
                    os.fsync(directory)
        finally:
            os.close(descriptor)
    return total, guard


def _extract_stage_and_deadline(context: Any, deadline_epoch: float | None) -> tuple[str, float | None]:
    stage = "worker"
    dl = deadline_epoch
    if isinstance(context, str):
        stage = context
    elif isinstance(context, dict):
        stage = str(context.get("stage_id") or context.get("step_name") or stage)
        if dl is None:
            opts = context.get("options") if isinstance(context.get("options"), dict) else context
            dl = opts.get("deadline_epoch")
    elif context is not None:
        stage = str(getattr(context, "stage_id", None) or getattr(context, "step_name", None) or stage)
        if dl is None:
            opts = getattr(context, "options", None)
            if isinstance(opts, dict):
                dl = opts.get("deadline_epoch")
    return stage, (float(dl) if isinstance(dl, (int, float)) and not isinstance(dl, bool) else None)


def _sleep_interval(wait_seconds: float, deadline: float | None, wait_deadline: float | None) -> None:
    delay = wait_seconds
    if deadline is not None:
        delay = min(delay, max(0.0, deadline - time.time()))
    if wait_deadline is not None:
        delay = min(delay, max(0.0, wait_deadline - time.monotonic()))
    if delay > 0:
        time.sleep(delay)


@contextmanager
def memory_permit(
    context: Any = None, *, deadline_epoch: float | None = None, probe: Any = host_memory_snapshot,
    policy: MemoryPolicy | None = None, is_active: Any = lambda: True, wait_seconds: float = 1.0,
    directory: Path | str | None = None, stale_grace_seconds: float = _STALE_LEASE_GRACE_SECONDS,
    max_wait_seconds: float | None = None, observer: Any = None,
):
    """Wait for a shared memory reservation before entering a heavy build/probe body."""
    if isinstance(wait_seconds, bool) or not isinstance(wait_seconds, (int, float)) or not math.isfinite(wait_seconds) or wait_seconds <= 0:
        raise ValueError("memory admission polling interval must be positive")
    if isinstance(stale_grace_seconds, bool) or not isinstance(stale_grace_seconds, (int, float)) or not math.isfinite(stale_grace_seconds) or stale_grace_seconds < 0:
        raise ValueError("stale lease grace must be nonnegative")
    if max_wait_seconds is not None and (isinstance(max_wait_seconds, bool) or not isinstance(max_wait_seconds, (int, float)) or not math.isfinite(max_wait_seconds) or max_wait_seconds < 0):
        raise ValueError("memory admission maximum wait must be nonnegative")
    stage_name, deadline = _extract_stage_and_deadline(context, deadline_epoch)
    policy = policy or MemoryPolicy.from_env()
    dir_path = Path(directory or (Path(tempfile.gettempdir()) / f"modport-memory-{host_user_key()}"))
    root = _open_directory(dir_path)
    manager = lease = name = demand = None
    wait_deadline = None if max_wait_seconds is None else time.monotonic() + max_wait_seconds
    attempted, wait_started = False, time.monotonic()

    def observe(reason: str, *, required: int | None = None, reserved: int | None = None, snapshot: Any = None) -> None:
        if observer is not None:
            try:
                observer({"stage": stage_name, "reason": reason, "required_bytes": required, "reserved_bytes": reserved,
                          "available_bytes": getattr(snapshot, "available_bytes", None),
                          "ceiling_bytes": getattr(snapshot, "ceiling_bytes", None),
                          "source": getattr(snapshot, "source", "unknown"), "sampled_at": time.time(),
                          "waited_seconds": max(0.0, time.monotonic() - wait_started),
                          "dynamic_memory": None if demand is None else demand.diagnostic})
            except Exception:
                pass

    try:
        if probe is host_memory_snapshot:
            from .dynamic_memory import DynamicMemoryDemand
            demand = DynamicMemoryDemand()
        manager = _open_file(root, "manager.lock", os.O_CREAT | os.O_RDWR)
        while lease is None:
            if not is_active():
                raise MemoryLeaseError("execution authority expired while waiting for memory")
            if deadline is not None and time.time() >= deadline:
                raise MemoryLeaseError("execution deadline expired while waiting for memory")
            if attempted and wait_deadline is not None and time.monotonic() >= wait_deadline:
                raise MemoryLeaseError("memory admission maximum wait expired")
            try:
                fcntl.flock(manager, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                attempted = True
                observe("reservation_lock_busy")
                _sleep_interval(wait_seconds, deadline, wait_deadline)
                continue
            try:
                reserved, guard = _reservations(root, stale_grace_seconds=stale_grace_seconds, now=time.time)
                obs = probe()
                eff_guard = max(guard, policy.host_guard_bytes)
                required = reserved + policy.heavy_slot_bytes + eff_guard
                enough = (type(obs.available_bytes) is int and type(obs.ceiling_bytes) is int
                          and obs.ceiling_bytes >= required and obs.available_bytes >= policy.heavy_slot_bytes + eff_guard
                          and not (deadline is not None and time.time() >= deadline)
                          and (not attempted or not (wait_deadline is not None and time.monotonic() >= wait_deadline)))
                if demand is not None:
                    demand.update(required, obs)
                if enough:
                    if not is_active():
                        raise MemoryLeaseError("execution authority expired before memory admission")
                    lid = uuid.uuid4().hex
                    tmp_name, final_name = f".tmp-{lid}.lease", f"{lid}.lease"
                    tmp_fd = _open_file(root, tmp_name, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                    try:
                        fcntl.flock(tmp_fd, fcntl.LOCK_EX)
                        os.write(tmp_fd, json.dumps({"version": 1, "bytes": policy.heavy_slot_bytes, "guard": policy.host_guard_bytes}).encode())
                        os.fsync(tmp_fd)
                        os.rename(tmp_name, final_name, src_dir_fd=root, dst_dir_fd=root)
                        fsync_path(dir_path)
                    except BaseException:
                        try:
                            os.unlink(tmp_name, dir_fd=root)
                        except OSError:
                            pass
                        os.close(tmp_fd)
                        raise
                    lease, name = tmp_fd, final_name
                    if demand is not None:
                        demand.close()
                        demand = None
                else:
                    observe("memory_metrics_unavailable" if type(obs.available_bytes) is not int or type(obs.ceiling_bytes) is not int else "memory_pressure",
                            required=required, reserved=reserved, snapshot=obs)
            finally:
                fcntl.flock(manager, fcntl.LOCK_UN)
            if lease is None:
                attempted = True
                if deadline is not None and time.time() >= deadline:
                    observe("execution_deadline_expired")
                    raise MemoryLeaseError("execution deadline expired while waiting for memory")
                if wait_deadline is not None and time.monotonic() >= wait_deadline:
                    observe("memory_wait_timeout")
                    raise MemoryLeaseError("memory admission maximum wait expired (memory_wait_timeout)")
                _sleep_interval(wait_seconds, deadline, wait_deadline)
        if not is_active():
            raise MemoryLeaseError("execution authority expired before memory admission")
        yield
    finally:
        try:
            if lease is not None:
                acquired, rel_dl = False, time.monotonic() + wait_seconds
                try:
                    while not acquired and time.monotonic() < rel_dl:
                        try:
                            fcntl.flock(manager, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            acquired = True
                        except BlockingIOError:
                            time.sleep(min(0.05, max(0.0, rel_dl - time.monotonic())))
                    if acquired and name is not None:
                        try:
                            os.unlink(name, dir_fd=root)
                        except FileNotFoundError:
                            pass
                        fsync_path(dir_path)
                finally:
                    os.close(lease)
                    if acquired:
                        fcntl.flock(manager, fcntl.LOCK_UN)
        finally:
            if demand is not None:
                demand.close()
            if manager is not None:
                os.close(manager)
            os.close(root)
