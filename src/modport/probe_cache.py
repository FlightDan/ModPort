"""Cross-run verified probe cache keyed by (target_loader, minecraft_version, loader_version).

Caches only host-validated probe source trees under storage_root()/cache/probes/
using atomic publication and FileLock coordination (no unsolicited hash verification).
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any

from .platform_files import FileLock, atomic_write
from .platform_matrix import normalize_loader
from .probe_contract import (
    PROBE_CONTRACT_VERSION,
    expected_probe_files,
    validate_probe_source_tree,
)
from .shared_environment import storage_root


PROBE_CACHE_SCHEMA_VERSION = 1
_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_segment(value: str, label: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        raise ValueError(f"probe cache key requires non-empty {label}")
    sanitized = _SAFE_KEY_RE.sub("_", cleaned).strip("._-")
    if not sanitized or sanitized in {".", ".."}:
        raise ValueError(f"invalid probe cache {label}: {value!r}")
    return sanitized[:120]


def probe_cache_location(
    target_loader: str,
    minecraft_version: str,
    loader_version: str,
    *,
    cache_root: Path | None = None,
) -> Path:
    """Return the canonical cache directory for (target_loader, minecraft_version, loader_version)."""
    base = (Path(cache_root).resolve() if cache_root is not None else (storage_root() / "cache" / "probes").resolve())
    loader = _safe_segment(normalize_loader(target_loader), "target_loader")
    mc = _safe_segment(minecraft_version, "minecraft_version")
    lv = _safe_segment(loader_version, "loader_version")
    target = (base / loader / mc / lv).resolve()
    if not target.is_relative_to(base):
        raise ValueError("probe cache location escapes cache root")
    return target


def _lock_path_for(cache_dir: Path) -> Path:
    return cache_dir.parent / f".{cache_dir.name}.lock"


def read_cached_probe(
    target_loader: str,
    minecraft_version: str,
    loader_version: str,
    *,
    cache_root: Path | None = None,
) -> dict[str, Any] | None:
    """Return validated cached probe files and metadata, or None on miss/invalid entry."""
    try:
        cache_dir = probe_cache_location(
            target_loader, minecraft_version, loader_version, cache_root=cache_root
        )
    except ValueError:
        return None
    if not cache_dir.is_dir() or cache_dir.is_symlink():
        return None
    lock_file = _lock_path_for(cache_dir)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(lock_file):
        meta_path = cache_dir / "metadata.json"
        probe_dir = cache_dir / "probe"
        if not meta_path.is_file() or meta_path.is_symlink() or not probe_dir.is_dir() or probe_dir.is_symlink():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(meta, Mapping):
            return None
        if (
            meta.get("schema_version") != PROBE_CACHE_SCHEMA_VERSION
            or meta.get("contract_version") != PROBE_CONTRACT_VERSION
            or normalize_loader(str(meta.get("target_loader") or "")) != normalize_loader(target_loader)
            or str(meta.get("minecraft_version") or "") != str(minecraft_version)
            or str(meta.get("loader_version") or "") != str(loader_version)
        ):
            return None
        if validate_probe_source_tree(probe_dir, target_loader=target_loader, target_minecraft=minecraft_version):
            return None
        files: dict[str, str] = {}
        for rel in expected_probe_files(target_loader, minecraft_version):
            fp = probe_dir / rel
            try:
                files[rel] = fp.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None
        return {
            "cache_dir": str(cache_dir),
            "files": files,
            "metadata": dict(meta),
        }


def publish_cached_probe(
    target_loader: str,
    minecraft_version: str,
    loader_version: str,
    files: Mapping[str, str],
    *,
    validation_report: Mapping[str, Any],
    source: str = "validated",
    cache_root: Path | None = None,
) -> Path:
    """Atomically publish a host-validated probe bundle into the cross-run cache."""
    cache_dir = probe_cache_location(
        target_loader, minecraft_version, loader_version, cache_root=cache_root
    )
    cache_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_file = _lock_path_for(cache_dir)
    with FileLock(lock_file):
        staging = Path(tempfile.mkdtemp(prefix=f".{cache_dir.name}.tmp-", dir=cache_dir.parent))
        try:
            probe_dir = staging / "probe"
            for rel in expected_probe_files(target_loader, minecraft_version):
                if rel not in files:
                    raise ValueError(f"cannot cache probe missing required file {rel}")
                dest = probe_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(dest, str(files[rel]).encode("utf-8"))
            errs = validate_probe_source_tree(probe_dir, target_loader=target_loader, target_minecraft=minecraft_version)
            if errs:
                raise ValueError(f"refusing to cache invalid probe: {'; '.join(errs)}")
            metadata = {
                "schema_version": PROBE_CACHE_SCHEMA_VERSION,
                "contract_version": PROBE_CONTRACT_VERSION,
                "target_loader": normalize_loader(target_loader),
                "minecraft_version": str(minecraft_version),
                "loader_version": str(loader_version),
                "source": str(source),
                "published_at": time.time(),
                "validation_report": dict(validation_report),
            }
            atomic_write(
                staging / "metadata.json",
                (json.dumps(metadata, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"),
            )
            backup: Path | None = None
            if cache_dir.exists():
                backup = Path(tempfile.mkdtemp(prefix=f".{cache_dir.name}.old-", dir=cache_dir.parent))
                backup.rmdir()
                os.replace(cache_dir, backup)
            try:
                os.replace(staging, cache_dir)
            except BaseException:
                if backup is not None and backup.exists() and not cache_dir.exists():
                    os.replace(backup, cache_dir)
                raise
            finally:
                if backup is not None and backup.exists():
                    shutil.rmtree(backup, ignore_errors=True)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
    return cache_dir
