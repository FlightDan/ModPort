"""Host-owned single-driver advisory flock lease with at-fork FD barrier.

Run lifecycle and driver identity history live authoritatively in SDK state.sqlite3
(`wf_runs` + `sdk_kv_meta("wf_driver_history")`). This module holds only the kernel
flock preventing dual-driver split-brain on one Run directory.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import errno
try:
    import fcntl as _stdlib_fcntl
except ImportError:  # pragma: no cover - Windows
    _stdlib_fcntl = None  # type: ignore[assignment]
from pathlib import Path
import select
import stat
import struct
import sys
import threading
import time
from types import TracebackType
from typing import Any

from . import platform_files as fcntl
from .platform_files import file_os as os
from .platform_files import safe_open
from .platform_runtime import process_birth

DRIVER_LOCK_NAME = ".modport-driver.lock"
FORK_ACK_TIMEOUT = 5.0
_F_OFD_GETLK = 36
_F_OFD_SETLK = 37


def _try_acquire_ofd_wrlck(descriptor: int) -> None:
    if not sys.platform.startswith("linux") or _stdlib_fcntl is None:
        return
    payload = struct.pack("hhqqihh", _stdlib_fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0, 0, 0)
    _stdlib_fcntl.fcntl(descriptor, _F_OFD_SETLK, payload)


def _release_ofd_lock(descriptor: int) -> None:
    if not sys.platform.startswith("linux") or _stdlib_fcntl is None:
        return
    try:
        payload = struct.pack("hhqqihh", _stdlib_fcntl.F_UNLCK, os.SEEK_SET, 0, 0, 0, 0, 0)
        _stdlib_fcntl.fcntl(descriptor, _F_OFD_SETLK, payload)
    except OSError:
        pass


class DriverLeaseError(RuntimeError):
    """Base error for driver lease operations."""


class DriverLeaseBusyError(DriverLeaseError):
    """Raised when another process already drives the same Run root."""


class DriverHealthError(DriverLeaseError):
    """Retained exception hierarchy member for caller catch compatibility."""


class _ForkCoordinationFailure(DriverLeaseError):
    """The forked child did not confirm inherited lease FD closure in time."""


_lease_fds: set[int] = set()
_lease_owners: dict[int, DriverLease] = {}
_lease_fds_guard = threading.Lock()
_fork_barrier: tuple[int, int] | None = None


def _close_inherited_lease_fds() -> None:
    for descriptor in tuple(_lease_fds):
        try:
            os.close(descriptor)
        except OSError:
            pass
    _lease_fds.clear()
    _lease_owners.clear()


def _wait_for_fork_ack(descriptor: int) -> bool:
    deadline = time.monotonic() + FORK_ACK_TIMEOUT
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            readable, _, _ = select.select([descriptor], [], [], remaining)
        except InterruptedError:
            continue
        if not readable:
            return False
        try:
            return os.read(descriptor, 1) == b"\0"
        except InterruptedError:
            continue


def _mark_fork_coordination_failed() -> None:
    failure = _ForkCoordinationFailure(
        "forked worker did not acknowledge inherited driver lock closure; manual coordination is required"
    )
    for lease in tuple(_lease_owners.values()):
        if lease._fork_error is None:
            lease._fork_error = failure


def _before_fork() -> None:
    global _fork_barrier
    _lease_fds_guard.acquire()
    try:
        _fork_barrier = os.pipe2(os.O_CLOEXEC) if _lease_fds else None
    except BaseException:
        _lease_fds_guard.release()
        raise


def _after_fork_parent() -> None:
    global _fork_barrier
    barrier, _fork_barrier = _fork_barrier, None
    try:
        if barrier is not None:
            read_fd, write_fd = barrier
            acknowledged = False
            try:
                os.close(write_fd)
                acknowledged = _wait_for_fork_ack(read_fd)
            except BaseException:
                acknowledged = False
            finally:
                try:
                    os.close(read_fd)
                except OSError:
                    pass
            if not acknowledged:
                _mark_fork_coordination_failed()
    finally:
        _lease_fds_guard.release()


def _after_fork_child() -> None:
    global _fork_barrier
    barrier, _fork_barrier = _fork_barrier, None
    try:
        _close_inherited_lease_fds()
    finally:
        if barrier is not None:
            read_fd, write_fd = barrier
            try:
                os.close(read_fd)
                try:
                    os.write(write_fd, b"\0")
                except OSError:
                    pass
            finally:
                try:
                    os.close(write_fd)
                except OSError:
                    pass
        _lease_fds_guard.release()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_fork,
        after_in_parent=_after_fork_parent,
        after_in_child=_after_fork_child,
    )


def _absolute_root(root: str | os.PathLike[str]) -> Path:
    path = Path(os.path.abspath(os.fspath(root)))
    if path == Path(path.anchor):
        raise ValueError("driver root must not be a filesystem root")
    return path


def _open_root(root: Path) -> int:
    """Open every root component without following a symlink."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(root.anchor, flags)
    try:
        for component in root.parts[1:]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        os.set_inheritable(descriptor, False)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _validated_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not run_id or len(run_id) > 512:
        raise ValueError("run_id must be a non-empty string of at most 512 characters")
    if any(ord(ch) < 32 for ch in run_id):
        raise ValueError("run_id must not contain control characters")
    return run_id


class DriverLease:
    """Exclusive root-level driver flock lease with fork FD inheritance protection."""

    def __init__(self, root: str | os.PathLike[str], run_id: str, heartbeat_interval: float = 10) -> None:
        if isinstance(heartbeat_interval, bool) or not isinstance(heartbeat_interval, (int, float)) or heartbeat_interval <= 0:
            raise ValueError("heartbeat_interval must be a positive number")
        self.root = _absolute_root(root)
        self.run_id = _validated_run_id(run_id)
        self.heartbeat_interval = float(heartbeat_interval)
        self.pid = os.getpid()
        self.birth: str | None = None
        self._descriptor: int | None = None
        self._fork_error: BaseException | None = None

    @property
    def lock_path(self) -> Path:
        return self.root / DRIVER_LOCK_NAME

    def check_health(self) -> None:
        """Raise promptly if this lease is inactive or encountered a fork coordination fault."""
        if self._descriptor is None:
            raise DriverLeaseError("driver lease is not active")
        if self._fork_error is not None:
            raise DriverLeaseError(
                "driver fork coordination failed; manual coordination is required"
            ) from self._fork_error

    def _acquire(self) -> None:
        root_descriptor = _open_root(self.root)
        try:
            if os.name == "nt":
                descriptor = safe_open(self.root, DRIVER_LOCK_NAME, os.O_CREAT | os.O_RDWR)
            else:
                descriptor = os.open(
                    DRIVER_LOCK_NAME,
                    os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                    dir_fd=root_descriptor,
                )
        finally:
            os.close(root_descriptor)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise DriverLeaseError("driver lock path must be a regular file")
            os.set_inheritable(descriptor, False)
            with _lease_fds_guard:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        _try_acquire_ofd_wrlck(descriptor)
                    except BaseException:
                        try:
                            fcntl.flock(descriptor, fcntl.LOCK_UN)
                        except OSError:
                            pass
                        raise
                except OSError as error:
                    if error.errno in {errno.EACCES, errno.EAGAIN}:
                        raise DriverLeaseBusyError(f"another driver already owns root {self.root}") from error
                    raise
                _lease_fds.add(descriptor)
                _lease_owners[descriptor] = self
            self._descriptor = descriptor
        except BaseException:
            os.close(descriptor)
            raise

    def _release(self) -> None:
        descriptor, self._descriptor = self._descriptor, None
        if descriptor is None:
            return
        with _lease_fds_guard:
            try:
                _release_ofd_lock(descriptor)
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                try:
                    os.close(descriptor)
                finally:
                    _lease_fds.discard(descriptor)
                    _lease_owners.pop(descriptor, None)

    def __enter__(self) -> DriverLease:
        if self._descriptor is not None:
            raise DriverLeaseError("driver lease cannot be entered twice")
        self.pid = os.getpid()
        birth = process_birth(self.pid)
        if not birth:
            raise DriverLeaseError("cannot determine current driver process birth")
        self.birth = birth
        self._fork_error = None
        self._acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        fork_error = self._fork_error
        self._release()
        if exc_type is None and fork_error is not None:
            raise DriverLeaseError(
                "driver fork coordination failed; manual coordination is required"
            ) from fork_error
        return False


def is_driver_lease_held(run_dir: str | Path) -> bool:
    """Return True if any live DriverLease currently owns ``run_dir``."""
    root = Path(run_dir).resolve()
    lock_path = root / DRIVER_LOCK_NAME
    if not lock_path.exists() or lock_path.is_symlink():
        return False
    try:
        root_descriptor = _open_root(root)
    except OSError:
        return False
    try:
        if os.name == "nt":
            descriptor = safe_open(root, DRIVER_LOCK_NAME, os.O_RDWR)
        elif sys.platform.startswith("linux"):
            descriptor = os.open(
                DRIVER_LOCK_NAME,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=root_descriptor,
            )
        else:
            descriptor = os.open(
                DRIVER_LOCK_NAME,
                os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=root_descriptor,
            )
    except OSError:
        return False
    finally:
        os.close(root_descriptor)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return False
        if sys.platform.startswith("linux") and _stdlib_fcntl is not None:
            query = struct.pack("hhqqihh", _stdlib_fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0, 0, 0)
            res = _stdlib_fcntl.fcntl(descriptor, _F_OFD_GETLK, query)
            l_type = struct.unpack("hhqqihh", res)[0]
            return l_type != _stdlib_fcntl.F_UNLCK
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            return error.errno in {errno.EACCES, errno.EAGAIN}
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(descriptor)


@contextmanager
def hold_driver_lock_nonblocking(run_dir: str | Path) -> Iterator[None]:
    """Acquire the DriverLease file lock non-blockingly."""
    root = Path(run_dir).resolve()
    root_descriptor = _open_root(root)
    try:
        if os.name == "nt":
            descriptor = safe_open(root, DRIVER_LOCK_NAME, os.O_CREAT | os.O_RDWR)
        else:
            descriptor = os.open(
                DRIVER_LOCK_NAME,
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=root_descriptor,
            )
    finally:
        os.close(root_descriptor)
    acquired = False
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise DriverLeaseError("driver lock path must be a regular file")
        os.set_inheritable(descriptor, False)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                _try_acquire_ofd_wrlck(descriptor)
            except BaseException:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except OSError:
                    pass
                raise
            acquired = True
        except OSError as error:
            if error.errno in {errno.EACCES, errno.EAGAIN}:
                raise DriverLeaseBusyError(f"another driver already owns root {root}") from error
            raise
        yield
    finally:
        try:
            if acquired:
                _release_ofd_lock(descriptor)
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)
