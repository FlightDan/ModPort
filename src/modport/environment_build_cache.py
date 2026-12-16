"""Host-owned immutable seeds for MDK Git bundles and NeoForge metadata backed by atomic_resource."""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
import hashlib
import json
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
from typing import Any
import urllib.parse

from .atomic_resource import (
    assert_host_chain,
    assert_host_entry,
    atomic_publish_dir,
    atomic_publish_file,
    ensure_host_dir,
    fsync_path,
    hold_flock,
    read_bounded_bytes,
    remove_staging_path,
    safe_host_path,
)
from .manifest import canonical_json
from .models import NeoForgeVersionCandidate
from .platform_files import file_os as os

LOCK_TIMEOUT_SECONDS = 60
MANIFEST = "manifest.json"
_COMMIT_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_MAX_MANIFEST_BYTES = 64 * 1024 * 1024
_COPY_CHUNK = 1024 * 1024

MAVEN_METADATA = "https://maven.neoforged.net/releases/net/neoforged/neoforge/maven-metadata.xml"
MAVEN_METADATA_MIRROR = "https://mirrors4.qlu.edu.cn/bmclapi/net/neoforged/neoforge/maven-metadata.xml"
MAX_NEOFORGE_METADATA_BYTES = 4 * 1024 * 1024
NEOFORGE_METADATA_CACHE_SCHEMA = "modport.neoforge-metadata-cache.v1"
NEOFORGE_UNPINNED_METADATA_CACHE_SCHEMA = "modport.neoforge-unpinned-metadata-cache.v1"
NEOFORGE_UNPINNED_METADATA_TTL_SECONDS = 24 * 60 * 60


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"expected a regular file: {path.name}")
        while block := stream.read(_COPY_CHUNK):
            size += len(block)
            digest.update(block)
        after = os.fstat(stream.fileno())
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise ValueError(f"file changed while hashing: {path.name}")
    return digest.hexdigest(), size


def _git(cwd: Path | None, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
        }
    )
    command = ["git", "-c", "core.longpaths=true", *(["-C", str(cwd)] if cwd is not None else []), *args]
    run_extra = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
    result = subprocess.run(
        command,
        env=env,
        stdin=subprocess.DEVNULL,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
        check=False,
        **run_extra,
    )
    if result.returncode:
        raise ValueError(f"git operation failed: {args[0]}")
    return result.stdout.strip()


def _repository_url(value: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(ord(char) <= 32 for char in value)
    ):
        raise ValueError("MDK repository must be credential-free HTTPS")
    return value


def _commit(value: str) -> str:
    if not isinstance(value, str) or not _COMMIT_RE.fullmatch(value.lower()):
        raise ValueError("MDK revision must be a full Git commit ID")
    return value.lower()


def _mdk_key(repository: str, commit: str) -> str:
    return hashlib.sha256(_json_bytes({"kind": "mdk-git-bundle-v1", "repository": repository, "commit": commit})).hexdigest()


def _validate_bundle_directory(
    directory: Path, repository: str, commit: str, store_root: Path | None = None
) -> dict[str, Any]:
    directory = safe_host_path(directory)
    if not directory.is_dir() or directory.is_symlink():
        raise ValueError("MDK bundle seed is not a directory")
    assert_host_entry(directory)
    if store_root is not None:
        assert_host_chain(store_root, directory)
    manifest_path, bundle_path = directory / MANIFEST, directory / "mdk.bundle"
    manifest = json.loads(read_bounded_bytes(manifest_path, max_bytes=_MAX_MANIFEST_BYTES))
    expected_keys = {"schema_version", "kind", "repository", "commit", "bundle_sha256", "bundle_size"}
    if (
        not isinstance(manifest, dict)
        or set(manifest) != expected_keys
        or manifest["schema_version"] != 1
        or manifest["kind"] != "mdk-git-bundle-v1"
        or manifest["repository"] != repository
        or manifest["commit"] != commit
    ):
        raise ValueError("MDK bundle manifest identity mismatch")
    if sorted(item.name for item in directory.iterdir()) != [MANIFEST, "mdk.bundle"]:
        raise ValueError("MDK bundle seed contains unmanifested files")
    digest, size = _sha256_file(bundle_path)
    if digest != manifest["bundle_sha256"] or size != manifest["bundle_size"]:
        raise ValueError("MDK bundle SHA-256 or size mismatch")
    assert_host_entry(bundle_path)
    assert_host_entry(manifest_path)
    heads = _git(None, "bundle", "list-heads", str(bundle_path)).splitlines()
    if not any(line.split(maxsplit=1)[0].lower() == commit for line in heads if line.strip()):
        raise ValueError("MDK bundle does not advertise the requested commit")
    return manifest


def _has_shared_object_inode(left: Path, right: Path) -> bool:
    def inodes(root: Path) -> set[tuple[int, int]]:
        found: set[tuple[int, int]] = set()
        if not root.exists():
            return found
        for current, _dirs, names in os.walk(root, followlinks=False):
            parent = Path(current)
            for name in names:
                path = parent / name
                if not stat.S_ISREG(path.lstat().st_mode):
                    raise ValueError("unexpected Git object entry")
                info = path.stat()
                found.add((info.st_dev, info.st_ino))
        return found

    return bool(inodes(left) & inodes(right))


class EnvironmentBuildCache:
    """Host-owned content-addressed cache for exact MDK Git bundles."""

    def __init__(self, root: Path):
        self.root = safe_host_path(Path(root))

    def publish_mdk_bundle(self, checkout: Path, repository: str, commit: str) -> dict[str, Any]:
        """Bundle a clean checkout only when origin and HEAD match the lock."""
        repository, commit = _repository_url(repository), _commit(commit)
        checkout = safe_host_path(Path(checkout))
        if not checkout.is_dir():
            raise ValueError("MDK source checkout is missing")
        if _git(checkout, "remote", "get-url", "origin") != repository:
            raise ValueError("MDK origin does not match the exact repository URL")
        if _git(checkout, "rev-parse", "HEAD^{commit}").lower() != commit:
            raise ValueError("MDK checkout does not match the exact Git commit")
        if _git(checkout, "status", "--porcelain", "--untracked-files=all"):
            raise ValueError("MDK checkout is not clean")

        key = _mdk_key(repository, commit)
        ensure_host_dir(self.root, mode=0o755)
        ensure_host_dir(self.root / "mdk-bundles", mode=0o755)
        destination = self.root / "mdk-bundles" / key
        lock_path = self.root / ".environment-build-cache.lock"

        def _build(staging: Path) -> None:
            bundle = staging / "mdk.bundle"
            _git(checkout, "bundle", "create", str(bundle), "HEAD")
            digest, size = _sha256_file(bundle)
            heads = _git(None, "bundle", "list-heads", str(bundle)).splitlines()
            if not any(line.split(maxsplit=1)[0].lower() == commit for line in heads if line.strip()):
                raise ValueError("MDK checkout changed before its bundle was created")
            manifest = {
                "schema_version": 1,
                "kind": "mdk-git-bundle-v1",
                "repository": repository,
                "commit": commit,
                "bundle_sha256": digest,
                "bundle_size": size,
            }
            atomic_publish_file(staging / MANIFEST, _json_bytes(manifest), mode=0o444)

        atomic_publish_dir(
            destination,
            _build,
            validator=lambda d: _validate_bundle_directory(d, repository, commit, self.root),
            ready_check=lambda d: bool(_validate_bundle_directory(d, repository, commit, self.root)),
            lock_path=lock_path,
            timeout=LOCK_TIMEOUT_SECONDS,
            freeze_readonly=True,
            fail_on_invalid_existing=True,
        )
        manifest = _validate_bundle_directory(destination, repository, commit, self.root)
        return {**manifest, "cache_key": key}

    def materialize_mdk(self, repository: str, commit: str, destination: Path) -> dict[str, Any]:
        """Create a detached, independent checkout from the verified local bundle."""
        repository, commit = _repository_url(repository), _commit(commit)
        key = _mdk_key(repository, commit)
        seed = self.root / "mdk-bundles" / key
        destination = safe_host_path(Path(destination))
        if destination.exists() or destination.is_symlink():
            if self._verify_mdk_checkout(destination, repository, commit):
                manifest = _validate_bundle_directory(seed, repository, commit, self.root)
                return {**manifest, "cache_key": key, "materialized_path": str(destination)}
            raise ValueError("existing MDK destination does not match the requested immutable source")
        manifest = _validate_bundle_directory(seed, repository, commit, self.root)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary_root = Path(tempfile.mkdtemp(prefix=".mdk-materialize-", dir=destination.parent))
        try:
            checkout = temporary_root / "checkout"
            _git(None, "clone", "--depth=1", "--no-hardlinks", "--no-local", str(seed / "mdk.bundle"), str(checkout))
            if _git(checkout, "rev-parse", "HEAD^{commit}").lower() != commit:
                raise ValueError("materialized Git bundle resolved to a different commit")
            _git(checkout, "remote", "set-url", "origin", repository)
            if not self._verify_mdk_checkout(checkout, repository, commit):
                raise ValueError("materialized MDK checkout failed source or commit verification")
            if (checkout / ".git" / "objects" / "info" / "alternates").exists():
                raise ValueError("materialized MDK checkout unexpectedly uses Git alternates")
            if _has_shared_object_inode(seed, checkout / ".git" / "objects"):
                raise ValueError("materialized MDK checkout shares cache object hardlinks")
            os.replace(checkout, destination)
            fsync_path(destination.parent)
        finally:
            if temporary_root.exists():
                remove_staging_path(temporary_root)
        return {**manifest, "cache_key": key, "materialized_path": str(destination)}

    def try_materialize_mdk(self, repository: str, commit: str, destination: Path) -> dict[str, Any] | None:
        repository, commit = _repository_url(repository), _commit(commit)
        seed = safe_host_path(self.root / "mdk-bundles" / _mdk_key(repository, commit))
        if not seed.exists() and not seed.is_symlink():
            return None
        return self.materialize_mdk(repository, commit, destination)

    @staticmethod
    def _verify_mdk_checkout(path: Path, repository: str, commit: str) -> bool:
        try:
            path = safe_host_path(path)
            if not path.is_dir() or path.is_symlink():
                return False
            return (
                _git(path, "remote", "get-url", "origin") == repository
                and _git(path, "rev-parse", "HEAD^{commit}").lower() == commit
                and not _git(path, "status", "--porcelain", "--untracked-files=all")
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return False


def neoforge_metadata_cache_location(request: Mapping[str, Any]):
    dep_store = request.get("dependency_cache")
    if dep_store is None:
        return None
    dep_path = Path(str(dep_store))
    if not dep_path.is_absolute() or ".." in dep_path.parts:
        raise ValueError("dependency_cache must be absolute and contained")
    pinned = bool(request.get("target_loader_version"))
    identity = {
        "schema": NEOFORGE_METADATA_CACHE_SCHEMA if pinned else NEOFORGE_UNPINNED_METADATA_CACHE_SCHEMA,
        "target_loader": str(request.get("target_loader", "")),
        "target_minecraft": str(request.get("target_minecraft", "")),
        "target_loader_version": str(request.get("target_loader_version") or ""),
    }
    if identity["target_loader"] != "neoforge" or not identity["target_minecraft"]:
        return None
    key = hashlib.sha256(canonical_json(identity).encode("utf-8")).hexdigest()
    cache_root = Path(os.path.abspath(dep_path)).parent / "environment-cache"
    directory = "neoforge-metadata-v1" if pinned else "neoforge-unpinned-metadata-v1"
    return cache_root, cache_root / directory / f"{key}.json", key, identity


def _validate_metadata_cache_dir(path: Path) -> None:
    safe_host_path(path)
    if path.exists():
        assert_host_entry(path)


def _validate_metadata_source(source: Any) -> dict[str, Any]:
    if not isinstance(source, Mapping):
        raise ValueError("environment metadata cache provenance is missing")
    res = dict(source)
    kind = res.get("kind")
    if kind in {"official_maven_metadata", "qlu_maven_mirror"}:
        exp_url = MAVEN_METADATA if kind == "official_maven_metadata" else MAVEN_METADATA_MIRROR
        vat = res.get("verified_at_epoch")
        if (
            set(res) != {"kind", "source_url", "verified_at_epoch", "metadata_sha256"}
            or res.get("source_url") != exp_url
            or isinstance(vat, bool)
            or not isinstance(vat, (int, float))
            or not 0 < vat <= time.time() + 300
        ):
            raise ValueError("environment metadata cache source provenance is incomplete")
    elif kind == "authenticated_artifact_only_handoff":
        expected = {
            "kind",
            "source_run_id",
            "handoff_manifest_sha256",
            "locked_manifest_source_path",
            "locked_manifest_sha256",
            "locked_manifest_digest",
            "metadata_source_path",
            "metadata_sha256",
        }
        if not expected.issubset(res) or not res.get("source_run_id"):
            raise ValueError("environment metadata cache handoff provenance is incomplete")
    else:
        raise ValueError("environment metadata cache source kind is unsupported")
    return res


def load_neoforge_metadata_cache_locked(
    cache_root: Path,
    cache_entry: Path,
    key: str,
    identity: Mapping[str, Any],
    select_candidate: Callable[[bytes, Mapping[str, Any]], NeoForgeVersionCandidate],
):
    _validate_metadata_cache_dir(cache_root)
    _validate_metadata_cache_dir(cache_entry.parent)
    safe_host_path(cache_entry)
    if not cache_entry.exists():
        return None
    raw = read_bounded_bytes(cache_entry, max_bytes=MAX_NEOFORGE_METADATA_BYTES * 2, require_host_owned=True)
    record = json.loads(raw)
    if not isinstance(record, Mapping) or record.get("cache_key") != key:
        raise ValueError("environment metadata cache record identity is invalid")
    created_at = record.get("created_at_epoch")
    if isinstance(created_at, bool) or not isinstance(created_at, (int, float)) or not 0 < created_at <= time.time() + 300:
        raise ValueError("environment metadata cache timestamp is invalid")
    metadata = base64.b64decode(record["metadata_base64"], validate=True)
    if len(metadata) > MAX_NEOFORGE_METADATA_BYTES:
        raise ValueError("environment metadata cache XML size is invalid")
    unpinned = not identity.get("target_loader_version")
    cand = select_candidate(metadata, identity)
    if unpinned and time.time() - created_at >= NEOFORGE_UNPINNED_METADATA_TTL_SECONDS:
        return None
    src = _validate_metadata_source(record.get("source"))
    return metadata, {
        "kind": "persistent_environment_cache",
        "cache_state": "hit",
        "cache_key": key,
        "cache_path": cache_entry.relative_to(cache_root).as_posix(),
        "metadata_sha256": str(record.get("metadata_sha256", "")),
        "resolved_channel": cand.channel,
        **({"resolved_version": cand.version} if unpinned else {}),
        "source": src,
        "created_at_epoch": created_at,
    }


def read_neoforge_metadata_cache(
    cache_root: Path,
    cache_entry: Path,
    key: str,
    identity: Mapping[str, Any],
    select_candidate: Callable[[bytes, Mapping[str, Any]], NeoForgeVersionCandidate],
):
    lock_path = cache_root / ".locks" / f"neoforge-metadata-{key}.lock"
    with hold_flock(lock_path, blocking=True, timeout=LOCK_TIMEOUT_SECONDS):
        _validate_metadata_cache_dir(cache_root)
        _validate_metadata_cache_dir(lock_path.parent)
        assert_host_entry(lock_path)
        return load_neoforge_metadata_cache_locked(cache_root, cache_entry, key, identity, select_candidate)


def publish_neoforge_metadata_cache(
    cache_root: Path,
    cache_entry: Path,
    key: str,
    identity: Mapping[str, Any],
    metadata: bytes,
    source: Mapping[str, Any],
    select_candidate: Callable[[bytes, Mapping[str, Any]], NeoForgeVersionCandidate],
):
    if len(metadata) > MAX_NEOFORGE_METADATA_BYTES:
        raise ValueError("environment metadata XML exceeds its size limit")
    cand = select_candidate(metadata, identity)
    verified_src = _validate_metadata_source(source)
    meta_digest = hashlib.sha256(metadata).hexdigest()
    rec_payload: dict[str, Any] = {
        "schema": identity["schema"],
        "cache_key": key,
        "target_loader": identity["target_loader"],
        "target_minecraft": identity["target_minecraft"],
        "target_loader_version": identity["target_loader_version"],
        "metadata_base64": base64.b64encode(metadata).decode("ascii"),
        "metadata_sha256": meta_digest,
        "resolved_channel": cand.channel,
        "source": verified_src,
        "created_at_epoch": time.time(),
    }
    if not identity["target_loader_version"]:
        rec_payload["resolved_version"] = cand.version
    record = {**rec_payload, "record_sha256": hashlib.sha256(canonical_json(rec_payload).encode("utf-8")).hexdigest()}
    lock_path = cache_root / ".locks" / f"neoforge-metadata-{key}.lock"
    with hold_flock(lock_path, blocking=True, timeout=LOCK_TIMEOUT_SECONDS):
        _validate_metadata_cache_dir(cache_root)
        _validate_metadata_cache_dir(lock_path.parent)
        assert_host_entry(lock_path)
        if existing := load_neoforge_metadata_cache_locked(cache_root, cache_entry, key, identity, select_candidate):
            return existing
        ensure_host_dir(cache_entry.parent, mode=0o755)
        atomic_publish_file(cache_entry, (canonical_json(record) + "\n").encode("utf-8"))
        published = load_neoforge_metadata_cache_locked(cache_root, cache_entry, key, identity, select_candidate)
        if published is None:
            raise ValueError("environment metadata cache publication did not persist")
        return published[0], {**published[1], "cache_state": "stored"}
