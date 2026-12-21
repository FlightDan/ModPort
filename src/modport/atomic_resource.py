"""Single host-local atomic resource primitive for cross-Run shared caches and leases."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import shutil
import stat
import time
from typing import Any
from uuid import uuid4

from . import platform_files as _pf
from .platform_files import assert_host_owned, assert_no_reparse, make_private_directory, metadata_is_host_owned
from .platform_files import file_os as _fos


def safe_host_path(path: Path | str) -> Path:
    """Return an absolute path after rejecting parent traversal and symlink/non-dir ancestors."""
    raw = _pf.strip_win_long_path(Path(path).expanduser())
    if ".." in raw.parts:
        raise ValueError("parent traversal is forbidden")
    absolute = _pf.strip_win_long_path(os.path.abspath(raw))
    for entry in reversed((absolute, *absolute.parents)):
        try:
            mode = _pf.win_long_path(entry).lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            raise ValueError(f"symlinks are forbidden: {entry}")
        if entry != absolute and not stat.S_ISDIR(mode):
            raise ValueError(f"non-directory ancestor: {entry}")
        if os.name == "nt":
            assert_no_reparse(entry)
    return absolute


def assert_host_entry(path: Path) -> None:
    """Assert that ``path`` is host-owned, not a symlink, and not group/world writable."""
    if os.name == "nt":
        assert_host_owned(path.absolute())
        return
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not metadata_is_host_owned(info):
        raise ValueError(f"cache entry is not owned by this host user: {path.name}")
    if info.st_mode & 0o022:
        raise ValueError(f"cache entry is group/world writable: {path.name}")


def ensure_host_dir(path: Path | str, *, mode: int = 0o700) -> Path:
    """Create or verify a host-owned private directory without symlink traversal."""
    resolved = safe_host_path(path)
    if os.name == "nt":
        return make_private_directory(resolved)
    resolved.mkdir(parents=True, exist_ok=True, mode=mode)
    if not stat.S_ISDIR(resolved.lstat().st_mode):
        raise ValueError(f"cache path is not a directory: {resolved.name}")
    assert_host_entry(resolved)
    return resolved


def assert_host_chain(root: Path, path: Path) -> None:
    """Verify ``path`` is contained in ``root`` and every component up to ``root`` is host-owned."""
    root_p, path_p = safe_host_path(root), safe_host_path(path)
    if path_p != root_p and root_p not in path_p.parents:
        raise ValueError("cache entry escapes its host-owned root")
    current = path_p
    while current != root_p.parent:
        assert_host_entry(current)
        if current == root_p:
            break
        current = current.parent


def read_bounded_bytes(path: Path | str, *, max_bytes: int, require_host_owned: bool = False) -> bytes:
    """Read a regular file without following symlinks while enforcing a strict byte ceiling."""
    target = safe_host_path(path)
    fd = _fos.open(target, _fos.O_RDONLY | _fos.O_NOFOLLOW | _fos.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = _fos.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            raise ValueError(f"not a bounded regular file: {target}")
        if require_host_owned and not metadata_is_host_owned(info):
            raise ValueError(f"file is not owned by this host user: {target.name}")
        data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"file exceeds size limit: {target.name}")
        return data


def read_bounded_json(path: Path | str, *, max_bytes: int = 1024 * 1024, require_object: bool = True) -> Any:
    """Read and parse a bounded JSON file without following symlinks."""
    raw = read_bounded_bytes(path, max_bytes=max_bytes)
    value = json.loads(raw.decode("utf-8"))
    if require_object and not isinstance(value, dict):
        raise ValueError("JSON metadata must be an object")
    return value


def snapshot_tree_stat(root: Path) -> dict[str, tuple[int, int, int, int, int]]:
    """Collect stat tuples for filesystem TOCTOU race detection without hashing file contents."""
    base = _pf.win_long_path(safe_host_path(root))
    if not base.is_dir() or base.is_symlink():
        raise ValueError("tree root is not a regular directory")
    entries: dict[str, tuple[int, int, int, int, int]] = {}
    for current, dirs, files in os.walk(base, followlinks=False):
        parent = Path(current)
        dirs.sort()
        for name in sorted([*dirs, *files]):
            item = parent / name
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise ValueError(f"symlink or special entry in cache tree: {item.name}")
            rel = item.relative_to(base).as_posix()
            entries[rel] = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)
    return entries


def freeze_readonly_tree(root: Path) -> None:
    """Freeze a staged directory tree read-only (0o555 dirs/executables, 0o444 regular files)."""
    root_lp = _pf.win_long_path(root)
    for current, dirs, files in os.walk(root_lp, topdown=False, followlinks=False):
        parent = Path(current)
        for name in files:
            path = parent / name
            mode = path.lstat().st_mode
            if not stat.S_ISREG(mode):
                raise ValueError("non-regular entry in published cache tree")
            os.chmod(path, 0o555 if mode & 0o111 else 0o444)
        for name in dirs:
            path = parent / name
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise ValueError("unsafe directory in published cache tree")
            os.chmod(path, 0o555)
    os.chmod(root_lp, 0o555)


def remove_staging_path(target: Path) -> None:
    """Remove a temporary staging file or directory tree, handling read-only permissions."""
    _pf.win_rmtree(target, ignore_errors=True)


def fsync_path(path: Path) -> None:
    """Flush a regular file or POSIX directory entry to stable storage."""
    path_lp = _pf.win_long_path(path)
    if not path_lp.exists():
        return
    info = path_lp.lstat()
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
    if os.name == "nt":
        try:
            fd = _fos.open(_pf.strip_win_long_path(path), _fos.O_RDWR | _fos.O_NOFOLLOW)
        except PermissionError:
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
    for cur_root, _dirs, files in os.walk(_pf.win_long_path(root), topdown=False, followlinks=False):
        cur_p = Path(cur_root)
        for fname in files:
            if not (fp := cur_p / fname).is_symlink():
                fsync_path(fp)
        fsync_path(cur_p)


def open_held_flock(
    lock_path: Path,
    *,
    shared: bool = False,
    blocking: bool = True,
    timeout: float | None = None,
    deadline: float | None = None,
) -> int | None:
    """Open ``lock_path`` securely and acquire an advisory flock, returning the open FD."""
    lock_p = safe_host_path(lock_path)
    if os.name == "nt":
        make_private_directory(lock_p.parent)
    else:
        lock_p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = _fos.open(lock_p, _fos.O_CREAT | _fos.O_RDWR | _fos.O_NOFOLLOW | _fos.O_NONBLOCK, 0o600)
    acquired = False
    try:
        st = _fos.fstat(fd)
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
    lock_path: Path,
    *,
    shared: bool = False,
    blocking: bool = True,
    timeout: float | None = None,
    deadline: float | None = None,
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
    dest: Path,
    writer: Callable[[Path], None] | bytes | str,
    *,
    validator: Callable[[Path], None] | None = None,
    mode: int = 0o600,
    fsync: bool = True,
    overwrite: bool = True,
) -> Path:
    """Write a temporary sibling file, run structural validation, fsync, and atomically publish ``dest``."""
    dest_p = safe_host_path(dest)
    dest_lp = _pf.win_long_path(dest_p)
    dest_lp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_p = dest_p.parent / f".tmp-{dest_p.name[:48]}-{uuid4().hex}"
    tmp_lp = _pf.win_long_path(tmp_p)
    linked = False
    try:
        os.close(_fos.open(tmp_p, _fos.O_CREAT | _fos.O_EXCL | _fos.O_WRONLY | _fos.O_NOFOLLOW, 0o600))
        if callable(writer):
            writer(tmp_lp)
        elif isinstance(writer, bytes):
            tmp_lp.write_bytes(writer)
        else:
            tmp_lp.write_text(str(writer), encoding="utf-8")
        if validator is not None:
            validator(tmp_lp)
        if fsync and os.name == "nt":
            fsync_path(tmp_p)
            os.chmod(tmp_lp, mode)
        elif fsync:
            sync_fd = _fos.open(tmp_p, _fos.O_RDONLY | _fos.O_NOFOLLOW)
            try:
                os.chmod(tmp_lp, mode)
                os.fsync(sync_fd)
            finally:
                os.close(sync_fd)
        else:
            os.chmod(tmp_lp, mode)
        if overwrite:
            if os.name == "nt" and dest_lp.is_file() and not dest_lp.is_symlink():
                orig_dest_mode = dest_lp.lstat().st_mode & 0o777
                try:
                    os.chmod(dest_lp, 0o600)
                except OSError:
                    pass
                try:
                    os.replace(tmp_lp, dest_lp)
                except BaseException:
                    try:
                        os.chmod(dest_lp, orig_dest_mode)
                    except OSError:
                        pass
                    raise
            else:
                os.replace(tmp_lp, dest_lp)
        else:
            if dest_lp.exists() or dest_lp.is_symlink():
                raise FileExistsError(f"destination already exists: {dest_p.name}")
            if os.name == "nt":
                os.rename(tmp_lp, dest_lp)
            else:
                os.link(tmp_p, dest_p, follow_symlinks=False)
                linked = True
                tmp_p.unlink(missing_ok=True)
        if fsync:
            fsync_path(dest_p.parent)
        return dest_p
    except BaseException:
        if linked:
            try:
                dest_lp.unlink()
            except FileNotFoundError:
                pass
        remove_staging_path(tmp_p)
        raise


def atomic_publish_dir(
    dest: Path,
    builder: Callable[[Path], None],
    *,
    validator: Callable[[Path], None] | None = None,
    lock_path: Path | None = None,
    ready_check: Callable[[Path], bool] | None = None,
    timeout: float | None = 60.0,
    deadline: float | None = None,
    freeze_readonly: bool = False,
    fail_on_invalid_existing: bool = False,
) -> Path:
    """Build a directory in ``.staging-<uuid>`` under flock, validate, fsync, and atomically publish."""
    dest_p = safe_host_path(dest)
    dest_p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    eff_lock = safe_host_path(lock_path) if lock_path is not None else (dest_p.parent / f".{dest_p.name}.lock")
    with hold_flock(eff_lock, blocking=True, timeout=timeout, deadline=deadline):
        if dest_p.exists() or dest_p.is_symlink():
            if dest_p.is_dir() and not dest_p.is_symlink() and (ready_check is None or ready_check(dest_p)):
                return dest_p
            if fail_on_invalid_existing:
                raise ValueError(f"existing destination is invalid: {dest_p.name}")
            remove_staging_path(dest_p)
        staging = dest_p.parent / f".staging-{dest_p.name}-{uuid4().hex}"
        staging.mkdir(parents=False, exist_ok=False, mode=0o700)
        try:
            builder(staging)
            if validator is not None:
                validator(staging)
            fsync_tree(staging)
            if os.name == "nt":
                os.rename(staging, dest_p)
                if freeze_readonly:
                    freeze_readonly_tree(dest_p)
            else:
                if freeze_readonly:
                    freeze_readonly_tree(staging)
                os.replace(staging, dest_p)
            fsync_path(dest_p.parent)
            return dest_p
        except BaseException:
            remove_staging_path(staging)
            raise


def sweep_stale_stagings(
    parent: Path,
    *,
    active_lock_dir: Path | None = None,
    grace_seconds: float = 30.0,
    prefixes: tuple[str, ...] = (".staging-", ".tmp-"),
) -> list[Path]:
    """Reclaim abandoned staging entries after proving via non-blocking flock that no builder is active."""
    parent_p = safe_host_path(parent)
    if not parent_p.is_dir():
        return []
    lock_dir = safe_host_path(active_lock_dir) if active_lock_dir is not None else parent_p
    cutoff = time.time() - max(0.0, float(grace_seconds))
    all_locks = (
        [p for p in lock_dir.iterdir() if p.name.endswith(".lock") and p.is_file() and not p.is_symlink()]
        if lock_dir.is_dir()
        else []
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
        stem = entry.name[len(matched_pfx) :]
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
