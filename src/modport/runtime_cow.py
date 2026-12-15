"""Transactional runtime worlds for target execution backed by atomic_resource primitives."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
from typing import Any

from .atomic_resource import atomic_publish_file, fsync_path, hold_flock, open_held_flock, remove_staging_path
from .platform_files import LOCK_UN, flock

_FICLONE = 0x40049409
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")
_CLONE_ERRORS = {
    getattr(__import__("errno"), name, None)
    for name in ("EOPNOTSUPP", "ENOSYS", "EXDEV", "EINVAL", "ENOTTY", "EPERM")
} - {None}
_JOURNAL_NAMES = ("session-summary.json",)
KEEP_BASELINES = 3


@dataclass(frozen=True)
class RuntimeTransaction:
    scope_root: Path
    base_seq: int
    mount_source: Path
    execution_id: str
    nonce: str
    readonly: bool = False
    tx_dir: Path | None = None
    baseline: dict[str, Any] = field(default_factory=dict)


def _sanitize_scope_segment(value: str) -> str:
    cleaned = _SAFE.sub("_", value.strip())
    if not cleaned or cleaned in {".", ".."} or all(ch == "." for ch in cleaned):
        raise ValueError(f"invalid runtime scope identifier: {value!r}")
    return cleaned


def runtime_scope(*, isolated_environment: str | None = None, regression_scope: str | None = None) -> str:
    if isolated_environment:
        return "isolated/" + _sanitize_scope_segment(isolated_environment)
    if regression_scope:
        return "scopes/" + _sanitize_scope_segment(regression_scope)
    return "default"


def _cow_lock_path(scope_root: Path) -> Path:
    return scope_root / ".cow" / "cow.lock"


def _baseline_lock_path(scope_root: Path, seq: int) -> Path:
    return scope_root / ".cow" / f"baseline-{int(seq)}.lock"


def _reader_pin_path(scope_root: Path, nonce: str) -> Path:
    safe_nonce = _SAFE.sub("_", str(nonce or "pin"))[:64] or "pin"
    return scope_root / ".cow" / "readers" / f"{safe_nonce}.json"


def release_readonly_pin(scope_root: Path | str, nonce: str | None) -> None:
    if not nonce:
        return
    try:
        _reader_pin_path(Path(scope_root), str(nonce)).unlink(missing_ok=True)
    except OSError:
        pass


def _active_tx_meta_path(scope_root: Path, tx_name: str) -> Path:
    return scope_root / ".cow" / "active-tx" / f"{tx_name}.json"


def _active_tx_lock_path(scope_root: Path, tx_name: str) -> Path:
    return scope_root / ".cow" / f"tx-{tx_name}.lock"


def discard_unlaunched_tx(spec: dict[str, Any]) -> None:
    tx_raw = spec.get("tx_dir")
    scope_raw = spec.get("scope_root")
    if not tx_raw or not scope_raw:
        return
    tx_dir = Path(str(tx_raw))
    scope_root = Path(str(scope_raw))
    with hold_flock(_cow_lock_path(scope_root), blocking=True):
        if tx_dir.exists() or tx_dir.is_symlink():
            remove_staging_path(tx_dir)
        _active_tx_meta_path(scope_root, tx_dir.name).unlink(missing_ok=True)
        _active_tx_lock_path(scope_root, tx_dir.name).unlink(missing_ok=True)


@contextmanager
def hold_baseline_read_lock(scope_root: Path, seq: int):
    """Hold a shared read lock (LOCK_SH) on committed/<seq> with inode verification against concurrent prune."""
    lock_path = _baseline_lock_path(scope_root, seq)
    fd: int | None = None
    try:
        while True:
            fd = open_held_flock(lock_path, shared=True, blocking=True)
            assert fd is not None
            if os.name == "nt":
                break
            try:
                st_fd = os.fstat(fd)
                st_path = os.stat(lock_path)
            except FileNotFoundError:
                flock(fd, LOCK_UN)
                os.close(fd)
                fd = None
                continue
            if (st_fd.st_dev, st_fd.st_ino) == (st_path.st_dev, st_path.st_ino):
                break
            flock(fd, LOCK_UN)
            os.close(fd)
            fd = None
        yield
    finally:
        if fd is not None:
            try:
                flock(fd, LOCK_UN)
            finally:
                os.close(fd)


def _publish_json(dest: Path, payload: dict[str, Any]) -> None:
    atomic_publish_file(dest, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def _reflink_or_copy(source: Path, target: Path) -> None:
    if fcntl is not None and hasattr(fcntl, "ioctl"):
        with open(source, "rb") as reader, open(target, "wb") as writer:
            try:
                fcntl.ioctl(writer.fileno(), _FICLONE, reader.fileno())
                shutil.copystat(source, target, follow_symlinks=False)
                return
            except OSError as error:
                if error.errno not in _CLONE_ERRORS:
                    raise
    target.unlink(missing_ok=True)
    shutil.copy2(source, target, follow_symlinks=False)


def _clone_tree(source: Path, target: Path) -> None:
    target.mkdir(parents=True)
    for entry in sorted(os.scandir(source), key=lambda item: item.name):
        path, destination = Path(entry.path), target / entry.name
        mode = os.lstat(path).st_mode
        if stat.S_ISDIR(mode):
            _clone_tree(path, destination)
        elif stat.S_ISREG(mode):
            _reflink_or_copy(path, destination)
        elif stat.S_ISLNK(mode):
            os.symlink(os.readlink(path), destination)
        else:
            raise ValueError(f"unsupported runtime entry type: {path}")


def _current(scope_root: Path) -> int:
    path = scope_root / "current.json"
    if not path.is_file():
        return -1
    value = json.loads(path.read_text(encoding="utf-8"))
    if type(value.get("seq")) is not int or value["seq"] < 0:
        raise ValueError("invalid runtime baseline pointer")
    return value["seq"]


def _adopt_or_create(scope_root: Path, legacy: Path | None) -> int:
    seq = _current(scope_root)
    if seq >= 0:
        return seq
    baseline = scope_root / "committed" / "0"
    baseline.mkdir(parents=True, exist_ok=True)
    if legacy is not None:
        for name in ("games", "sessions"):
            source = legacy / name
            if source.is_dir() and not (baseline / name).exists():
                os.replace(source, baseline / name)
    _publish_json(scope_root / "current.json", {"schema_version": 1, "seq": 0, "updated_by": "adoption"})
    return 0


def _inventory(root: Path) -> dict[str, tuple[int, int]]:
    inventory: dict[str, tuple[int, int]] = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if path.is_file() and (
            path.suffix == ".jsonl" or path.name in _JOURNAL_NAMES or "/crash-reports/" in "/" + relative
        ):
            info = path.lstat()
            inventory[relative] = (info.st_size, info.st_mtime_ns)
    return inventory


def begin_runtime_tx(
    environment_root: Path, scope: str, *, execution_id: str, nonce: str,
    readonly: bool = False, reset_world: bool = False,
    pin_reader: bool = False, deadline_epoch: float | None = None,
    run_root: Path | None = None,
) -> RuntimeTransaction:
    """Open a transaction on the latest confirmed baseline for one scope."""
    environment_root = Path(environment_root)
    scope_root = environment_root / scope
    legacy = environment_root if scope == "default" else None
    scope_root.mkdir(parents=True, exist_ok=True)
    with hold_flock(_cow_lock_path(scope_root), blocking=True):
        seq = _adopt_or_create(scope_root, legacy)
        baseline = scope_root / "committed" / str(seq)
        if readonly:
            if pin_reader and nonce:
                pin_p = _reader_pin_path(scope_root, nonce)
                pin_p.parent.mkdir(parents=True, exist_ok=True)
                _publish_json(pin_p, {
                    "base_seq": seq,
                    "execution_id": execution_id,
                    "deadline_epoch": float(deadline_epoch if deadline_epoch is not None else (time.time() + 600.0)),
                    "created_at": time.time(),
                })
            return RuntimeTransaction(scope_root, seq, baseline, execution_id, nonce, readonly=True)
        tx_dir = scope_root / "tx" / f"{_SAFE.sub('_', execution_id)[:80]}-{nonce[:8]}"
        if tx_dir.exists():
            raise ValueError("runtime transaction already exists for this execution")
        if reset_world:
            tx_dir.mkdir(parents=True)
        else:
            _clone_tree(baseline, tx_dir)
        meta_p = _active_tx_meta_path(scope_root, tx_dir.name)
        meta_p.parent.mkdir(parents=True, exist_ok=True)
        _publish_json(meta_p, {
            "execution_id": execution_id,
            "nonce": nonce,
            "base_seq": seq,
            "run_root": str(run_root) if run_root is not None else None,
            "created_at": time.time(),
        })
        return RuntimeTransaction(
            scope_root, seq, tx_dir, execution_id, nonce, tx_dir=tx_dir, baseline=_inventory(tx_dir)
        )


def journal_problems(tx: RuntimeTransaction) -> list[str]:
    """Incomplete or failed journals written by this transaction."""
    if tx.tx_dir is None:
        return []
    problems: list[str] = []
    for relative, cur_meta in sorted(_inventory(tx.tx_dir).items()):
        if tx.baseline.get(relative) == cur_meta:
            continue
        path = tx.tx_dir / relative
        if "/crash-reports/" in "/" + relative:
            problems.append("new crash report: " + relative)
        elif path.name == "session-summary.json":
            try:
                summary = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                problems.append("unreadable session summary: " + relative)
                continue
            lifecycle = summary.get("restart_lifecycle") or []
            if (
                summary.get("status") != "passed"
                or summary.get("launch_failures")
                or summary.get("missing_sessions")
                or summary.get("missing_cases")
                or any(
                    row.get("server_exit") != 0
                    or row.get("client_exit") != 0
                    or row.get("phase_marker") is not True
                    or row.get("client_stop_observed") is not True
                    or row.get("client_exit_timed_out")
                    for row in lifecycle
                )
                or any(case.get("missing_session_completion") for case in summary.get("cases") or [])
            ):
                problems.append("session did not complete cleanly: " + relative)
        elif path.name == "restart-mutations.jsonl":
            if not (path.parent / "restart-persisted-readback.json").is_file():
                problems.append("restart mutation journal lacks its persisted readback: " + relative)
        elif path.suffix == ".jsonl":
            try:
                nonempty_lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if not nonempty_lines:
                    raise ValueError("empty jsonl journal")
                parsed_rows = [json.loads(ln) for ln in nonempty_lines]
            except (OSError, ValueError):
                problems.append("unreadable journal: " + relative)
                continue
            if any(not isinstance(row, dict) for row in parsed_rows):
                problems.append("unreadable journal: " + relative)
                continue
            if any(row.get("status") == "prepared" for row in parsed_rows):
                problems.append("journal was prepared but never retired: " + relative)
    return problems


def _active_pinned_seqs(scope_root: Path) -> set[int]:
    readers_dir = scope_root / ".cow" / "readers"
    if not readers_dir.is_dir():
        return set()
    now = time.time()
    pinned: set[int] = set()
    for pin_file in list(readers_dir.glob("*.json")):
        try:
            doc = json.loads(pin_file.read_text(encoding="utf-8"))
            dl = float(doc.get("deadline_epoch") or 0.0)
            seq = doc.get("base_seq")
            if dl >= now and type(seq) is int:
                pinned.add(seq)
            elif dl < now:
                pin_file.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError):
            continue
    return pinned


def _prune_baselines(scope_root: Path, current: int) -> None:
    """Keep the newest confirmed baselines; probe LOCK_EX and active reader pins so readers stay safe."""
    pinned_seqs = _active_pinned_seqs(scope_root)
    committed = scope_root / "committed"
    for entry in committed.iterdir() if committed.is_dir() else ():
        if entry.name.isdigit() and int(entry.name) <= current - KEEP_BASELINES:
            seq_num = int(entry.name)
            if seq_num in pinned_seqs:
                continue
            lock_path = _baseline_lock_path(scope_root, seq_num)
            with hold_flock(lock_path, blocking=False) as free:
                if not free:
                    continue
                remove_staging_path(entry)
                if os.name != "nt":
                    lock_path.unlink(missing_ok=True)
            if os.name == "nt" and not entry.exists():
                lock_path.unlink(missing_ok=True)


def tx_to_spec(tx: RuntimeTransaction, run_root: Path) -> dict[str, Any]:
    if tx.tx_dir is not None:
        meta_p = _active_tx_meta_path(tx.scope_root, tx.tx_dir.name)
        meta_p.parent.mkdir(parents=True, exist_ok=True)
        _publish_json(meta_p, {
            "execution_id": tx.execution_id,
            "nonce": tx.nonce,
            "base_seq": tx.base_seq,
            "run_root": str(run_root),
            "prepared_until": time.time() + 120.0,
        })
    return {
        "run_root": str(run_root), "scope_root": str(tx.scope_root), "base_seq": tx.base_seq,
        "mount_source": str(tx.mount_source), "execution_id": tx.execution_id, "nonce": tx.nonce,
        "readonly": bool(tx.readonly), "tx_dir": str(tx.tx_dir) if tx.tx_dir is not None else None,
        "baseline": {k: list(v) for k, v in tx.baseline.items()},
    }


def settle_spec(spec: dict[str, Any], **outcome: Any) -> dict[str, Any]:
    if spec.get("readonly") is True or spec.get("tx_dir") is None:
        release_readonly_pin(spec["scope_root"], spec.get("nonce"))
        return {"outcome": "readonly", "base_seq": spec["base_seq"]}
    if spec.get("discard_tx") is True:
        discard_unlaunched_tx(spec)
        return {"outcome": "discarded", "base_seq": spec["base_seq"]}
    tx = RuntimeTransaction(
        Path(spec["scope_root"]), spec["base_seq"], Path(spec["mount_source"]),
        spec["execution_id"], spec["nonce"], tx_dir=Path(spec["tx_dir"]),
        baseline={k: tuple(v) for k, v in spec["baseline"].items()},
    )
    if tx.tx_dir is None or not tx.tx_dir.is_dir():
        return {"outcome": "missing", "base_seq": tx.base_seq}
    return settle_runtime_tx(Path(spec["run_root"]), tx, **outcome)


def _quarantine_one_tx(
    run_root: Path,
    scope_root: Path,
    tx_dir: Path,
    *,
    execution_id: str,
    nonce: str,
    base_seq: int,
    reasons: list[str],
) -> Path:
    safe_exec = _SAFE.sub("_", execution_id)
    nonce_tag = (nonce[:8] if nonce else tx_dir.name[-8:]) or "crashed"
    destination = Path(run_root) / "artifacts" / "quarantined-runtime" / safe_exec / nonce_tag
    if destination.exists():
        remove_staging_path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(tx_dir), destination)
    _publish_json(destination.parent / f"{nonce_tag}-quarantine-receipt.json", {
        "schema_version": 1, "execution_id": execution_id, "base_seq": base_seq,
        "reasons": reasons, "quarantined": str(destination.relative_to(run_root)),
    })
    _publish_json(scope_root / "retained-quarantine.json", {
        "schema_version": 1, "execution_id": execution_id, "nonce": nonce_tag,
        "path": str(destination), "base_seq": base_seq,
    })
    _active_tx_meta_path(scope_root, tx_dir.name).unlink(missing_ok=True)
    _active_tx_lock_path(scope_root, tx_dir.name).unlink(missing_ok=True)
    return destination


def _sweep_crashed_tx_dirs(
    scope_root: Path,
    fallback_run_root: Path,
    *,
    exclude_tx_name: str,
    current_execution_id: str,
) -> None:
    tx_parent = scope_root / "tx"
    if not tx_parent.is_dir():
        return
    now = time.time()
    for entry in sorted(tx_parent.iterdir(), key=lambda p: p.name):
        if entry.name == exclude_tx_name or not entry.is_dir():
            continue
        meta_p = _active_tx_meta_path(scope_root, entry.name)
        meta: dict[str, Any] = {}
        if meta_p.is_file():
            try:
                loaded = json.loads(meta_p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, ValueError):
                meta = {}
        other_exec = str(meta.get("execution_id") or entry.name.rsplit("-", 1)[0] or "unknown")
        prepared_until = float(meta.get("prepared_until") or 0.0)
        if other_exec != current_execution_id and prepared_until > now:
            continue
        tx_lock = _active_tx_lock_path(scope_root, entry.name)
        with hold_flock(tx_lock, blocking=False) as free:
            if not free:
                continue
            target_run_root = Path(meta["run_root"]) if isinstance(meta.get("run_root"), str) and meta["run_root"] else fallback_run_root
            if not target_run_root.is_dir():
                target_run_root = fallback_run_root
            other_nonce = str(meta.get("nonce") or (entry.name.rsplit("-", 1)[-1] if "-" in entry.name else entry.name))
            other_seq = int(meta["base_seq"]) if type(meta.get("base_seq")) is int else 0
            _quarantine_one_tx(
                target_run_root,
                scope_root,
                entry,
                execution_id=other_exec,
                nonce=other_nonce,
                base_seq=other_seq,
                reasons=["unsettled transaction recovered after crash"],
            )


def settle_runtime_tx(
    run_root: Path, tx: RuntimeTransaction, *, exit_code: int | None,
    timed_out: bool = False, cancelled: bool = False, cleanup_confirmed: bool = True,
    extra_reasons: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Promote a clean transaction atomically, otherwise quarantine it as evidence."""
    if tx.readonly or tx.tx_dir is None:
        return {"outcome": "readonly", "base_seq": tx.base_seq}
    tx_name = tx.tx_dir.name
    reasons: list[str] = []
    if exit_code != 0:
        reasons.append(f"exit code {exit_code}")
    if timed_out:
        reasons.append("timed out")
    if cancelled:
        reasons.append("cancelled")
    if cleanup_confirmed is not True:
        reasons.append("process cleanup unconfirmed")
    for extra in extra_reasons:
        if extra:
            reasons.append(str(extra))
    if not reasons:
        reasons.extend(journal_problems(tx))
    if not reasons:
        with hold_flock(_cow_lock_path(tx.scope_root), blocking=True):
            seq = _current(tx.scope_root)
            if seq != tx.base_seq:
                reasons.append(f"baseline advanced from {tx.base_seq} to {seq}")
            else:
                target = tx.scope_root / "committed" / str(seq + 1)
                if target.exists() or target.is_symlink():
                    remove_staging_path(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tx.tx_dir, target)
                fsync_path(target.parent)
                _active_tx_meta_path(tx.scope_root, tx_name).unlink(missing_ok=True)
                _publish_json(tx.scope_root / "current.json", {"schema_version": 1, "seq": seq + 1, "updated_by": tx.execution_id})
                _prune_baselines(tx.scope_root, seq + 1)
                _sweep_crashed_tx_dirs(
                    tx.scope_root,
                    Path(run_root),
                    exclude_tx_name=tx_name,
                    current_execution_id=tx.execution_id,
                )
                return {"outcome": "committed", "base_seq": tx.base_seq, "committed_seq": seq + 1}
    with hold_flock(_cow_lock_path(tx.scope_root), blocking=True):
        destination = _quarantine_one_tx(
            Path(run_root),
            tx.scope_root,
            tx.tx_dir,
            execution_id=tx.execution_id,
            nonce=tx.nonce,
            base_seq=tx.base_seq,
            reasons=reasons,
        )
        _sweep_crashed_tx_dirs(
            tx.scope_root,
            Path(run_root),
            exclude_tx_name=tx_name,
            current_execution_id=tx.execution_id,
        )
    return {"outcome": "quarantined", "base_seq": tx.base_seq, "reasons": reasons, "path": str(destination)}
