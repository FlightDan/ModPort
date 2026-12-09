"""Single host-local atomic resource primitive for cross-Run shared caches and leases."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import shutil
import stat
import time
from uuid import uuid4

from . import platform_files as _pf
from .platform_files import file_os as _fos
from .platform_files import metadata_is_host_owned


def remove_staging_path(target: Path) -> None:
    """Remove a temporary staging file or directory tree, handling read-only permissions."""
    try:
        info = target.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        target.unlink(missing_ok=True)
        return

    def _onexc(func: Callable[..., object], path_str: str, _exc: BaseException) -> None:
        try:
            os.chmod(path_str, 0o700)
            func(path_str)
        except OSError:
            pass

    try:
        os.chmod(target, stat.S_IMODE(info.st_mode) | 0o700)
    except OSError:
        pass
    shutil.rmtree(target, onexc=_onexc)


def fsync_path(path: Path) -> None:
    """Flush a regular file or POSIX directory entry to stable storage."""
    if not path.exists():
        return
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        return
    if stat.S_ISDIR(info.st_mode):
        if os.name == "nt":
            return
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.EPERM, errno.EACCES, errno.EBADF):
                raise
        finally:
            os.close(fd)
        return
    fd = _fos.open(path, _fos.O_RDONLY | _fos.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_tree(root: Path) -> None:
    """Recursively fsync regular files and directories inside ``root``."""
    for cur_root, _dirs, files in os.walk(root, topdown=False, followlinks=False):
        cur_p = Path(cur_root)
        for fname in files:
            if not (fp := cur_p / fname).is_symlink():
                fsync_path(fp)
        fsync_path(cur_p)


def open_held_flock(
    lock_path: Path, *, shared: bool = False, blocking: bool = True,
    timeout: float | None = None, deadline: float | None = None,
) -> int | None:
    """Open ``lock_path`` securely and acquire an advisory flock, returning the open FD."""
    lock_p = Path(os.path.abspath(lock_path))
    lock_p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = _fos.open(lock_p, _fos.O_CREAT | _fos.O_RDWR | _fos.O_NOFOLLOW | _fos.O_NONBLOCK, 0o600)
    acquired = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not metadata_is_host_owned(st):
            raise ValueError(f"lock file must be a private regular file: {lock_p.name}")
        mode_flag = _pf.LOCK_SH if shared else _pf.LOCK_EX
        eff_deadline = deadline
        if timeout is not None:
            cand = time.monotonic() + float(timeout)
            eff_deadline = cand if eff_deadline is None else min(eff_deadline, cand)
        if blocking and eff_deadline is None:
            _pf.flock(fd, mode_flag)
            acquired = True
            return fd
        while True:
            try:
                _pf.flock(fd, mode_flag | _pf.LOCK_NB)
                acquired = True
                return fd
            except BlockingIOError:
                if not blocking:
                    return None
                if eff_deadline is not None and time.monotonic() >= eff_deadline:
                    raise TimeoutError(f"timed out acquiring resource lock {lock_p.name}") from None
                time.sleep(0.02)
    finally:
        if not acquired:
            os.close(fd)


@contextmanager
def hold_flock(
    lock_path: Path, *, shared: bool = False, blocking: bool = True,
    timeout: float | None = None, deadline: float | None = None,
) -> Iterator[bool]:
    """Context manager holding an advisory flock on ``lock_path``."""
    fd = open_held_flock(lock_path, shared=shared, blocking=blocking, timeout=timeout, deadline=deadline)
    if fd is None:
        yield False
        return
    try:
        yield True
    finally:
        try:
            _pf.flock(fd, _pf.LOCK_UN)
        finally:
            os.close(fd)


def atomic_publish_file(
    dest: Path, writer: Callable[[Path], None] | bytes | str, *,
    validator: Callable[[Path], None] | None = None, mode: int = 0o600, fsync: bool = True,
) -> Path:
    """Write a temporary sibling file, run structural validation, fsync, and atomically replace ``dest``."""
    dest_p = Path(os.path.abspath(dest))
    dest_p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_p = dest_p.parent / f".tmp-{dest_p.name}-{uuid4().hex}"
    try:
        os.close(_fos.open(tmp_p, _fos.O_CREAT | _fos.O_EXCL | _fos.O_WRONLY | _fos.O_NOFOLLOW, mode))
        if callable(writer):
            writer(tmp_p)
        elif isinstance(writer, bytes):
            tmp_p.write_bytes(writer)
        else:
            tmp_p.write_text(str(writer), encoding="utf-8")
        if validator is not None:
            validator(tmp_p)
        os.chmod(tmp_p, mode)
        if fsync:
            fsync_path(tmp_p)
        os.replace(tmp_p, dest_p)
        if fsync:
            fsync_path(dest_p.parent)
        return dest_p
    except BaseException:
        remove_staging_path(tmp_p)
        raise


def atomic_publish_dir(
    dest: Path, builder: Callable[[Path], None], *,
    validator: Callable[[Path], None] | None = None, lock_path: Path | None = None,
    ready_check: Callable[[Path], bool] | None = None, timeout: float | None = 60.0,
    deadline: float | None = None,
) -> Path:
    """Build a directory in ``.staging-<uuid>`` under flock, validate, fsync, and atomically publish."""
    dest_p = Path(os.path.abspath(dest))
    dest_p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    eff_lock = Path(os.path.abspath(lock_path)) if lock_path is not None else (dest_p.parent / f".{dest_p.name}.lock")
    with hold_flock(eff_lock, blocking=True, timeout=timeout, deadline=deadline):
        if dest_p.exists():
            if dest_p.is_dir() and not dest_p.is_symlink() and (ready_check is None or ready_check(dest_p)):
                return dest_p
            remove_staging_path(dest_p)
        staging = dest_p.parent / f".staging-{dest_p.name}-{uuid4().hex}"
        staging.mkdir(parents=False, exist_ok=False, mode=0o700)
        try:
            builder(staging)
            if validator is not None:
                validator(staging)
            fsync_tree(staging)
            os.replace(staging, dest_p)
            fsync_path(dest_p.parent)
            return dest_p
        except BaseException:
            remove_staging_path(staging)
            raise


def sweep_stale_stagings(
    parent: Path, *, active_lock_dir: Path | None = None, grace_seconds: float = 30.0,
    prefixes: tuple[str, ...] = (".staging-", ".tmp-"),
) -> list[Path]:
    """Reclaim abandoned staging entries after proving via non-blocking flock that no builder is active."""
    parent_p = Path(os.path.abspath(parent))
    if not parent_p.is_dir():
        return []
    lock_dir = Path(os.path.abspath(active_lock_dir)) if active_lock_dir is not None else parent_p
    cutoff = time.time() - max(0.0, float(grace_seconds))
    all_locks = (
        [p for p in lock_dir.iterdir() if p.name.endswith(".lock") and p.is_file() and not p.is_symlink()]
        if lock_dir.is_dir() else []
    )
    reclaimed: list[Path] = []
    for entry in sorted(parent_p.iterdir()):
        matched_pfx = next((pfx for pfx in prefixes if entry.name.startswith(pfx)), None)
        if matched_pfx is None:
            continue
        try:
            if entry.lstat().st_mtime > cutoff:
                continue
        except FileNotFoundError:
            continue
        stem = entry.name[len(matched_pfx):]
        res_name = stem.rsplit("-", 1)[0] if "-" in stem else stem
        specific = [p for p in all_locks if p.name in (f".{res_name}.lock", f"{res_name}.lock", f"{entry.name}.lock")]
        locks_to_probe = specific if specific else all_locks
        busy = False
        for lk in locks_to_probe:
            with hold_flock(lk, blocking=False) as free:
                if not free:
                    busy = True
                    break
        if not busy:
            remove_staging_path(entry)
            if not entry.exists():
                reclaimed.append(entry)
    if reclaimed:
        fsync_path(parent_p)
    return reclaimed
