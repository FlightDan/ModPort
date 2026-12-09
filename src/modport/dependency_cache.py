"""Verified host-owned Maven seeds, Run snapshot binding, and read-only Gradle mounts."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager, nullcontext
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import Any
import urllib.parse

import httpx

from .atomic_resource import (
    atomic_publish_dir,
    atomic_publish_file,
    hold_flock,
    read_bounded_bytes,
    safe_host_path,
)
from .evidence import file_digest, verified_path
from .http_transport import fetch_bounded_bytes
from .platform_files import file_os as os

MAX_BYTES = 128 * 1024 * 1024
TIMEOUT_SECONDS = 30
MAX_RETRY_WAIT = 10
LOCK_TIMEOUT_SECONDS = 30
MANIFEST = "manifest.json"
REPOSITORY = "artifacts/dependency-repository"
INIT_SCRIPT = "artifacts/dependency-repository.init.gradle"


def _path(path: Path) -> Path:
    return safe_host_path(path)


def _read(path: Path) -> bytes:
    return read_bounded_bytes(_path(path), max_bytes=MAX_BYTES)


def _coordinate(coordinate: str) -> tuple[str, str, str]:
    parts = coordinate.split(":")
    if len(parts) != 3 or any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", p) or ".." in p for p in parts):
        raise ValueError("expected safe group:artifact:version coordinate")
    if any(not p for p in parts[0].split(".")):
        raise ValueError("invalid Maven group")
    return parts[0], parts[1], parts[2]


def _digest(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError("expected SHA-256 hex digest")
    return value.lower()


def _url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or any(ord(c) <= 32 for c in url)
    ):
        raise ValueError("source URL must be HTTPS without credentials or fragment")
    return url


def _json(value: dict) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()


def _files(coordinate: str) -> tuple[str, str, bytes]:
    group, artifact, version = _coordinate(coordinate)
    base = f"repository/{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}"
    pom = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
        f"<groupId>{group}</groupId><artifactId>{artifact}</artifactId><version>{version}</version>"
        "<packaging>jar</packaging></project>\n"
    ).encode()
    return base + ".jar", base + ".pom", pom


@contextmanager
def _lock(store: Path, name: str = ".publication.lock", *, timeout_seconds: float | None = None):
    if timeout_seconds is None:
        timeout_seconds = LOCK_TIMEOUT_SECONDS
    if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        raise ValueError("dependency store lock timeout must be nonnegative and finite")
    lock_path = _path(_path(store) / name)
    with hold_flock(lock_path, blocking=True, timeout=timeout_seconds):
        yield


def _manifest(root: Path, *, missing: bool = False) -> dict:
    manifest = _path(root / MANIFEST)
    if missing and not manifest.exists():
        return {"schema_version": 1, "artifacts": {}}
    value = json.loads(_read(manifest))
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "artifacts"}
        or value["schema_version"] != 1
        or not isinstance(value["artifacts"], dict)
    ):
        raise ValueError("invalid dependency manifest")
    for coordinate, record in value["artifacts"].items():
        jar, pom, pom_data = _files(coordinate)
        if not isinstance(record, dict) or set(record) != {"source_url", "jar", "pom"}:
            raise ValueError("invalid artifact record")
        _url(record["source_url"])
        for kind, expected_path in (("jar", jar), ("pom", pom)):
            item = record[kind]
            expected_keys = {"path", "sha256", "size", "source_url"} if kind == "pom" else {"path", "sha256", "size"}
            if not isinstance(item, dict) or set(item) != expected_keys or item["path"] != expected_path:
                raise ValueError("invalid artifact path")
            data = _read(root / expected_path)
            if (
                type(item["size"]) is not int
                or len(data) != item["size"]
                or hashlib.sha256(data).hexdigest() != _digest(item["sha256"])
            ):
                raise ValueError(f"dependency integrity mismatch: {coordinate} {kind}")
            if kind == "pom":
                if item["source_url"] == "generated:no-transitive-dependencies":
                    if data != pom_data:
                        raise ValueError("generated POM differs from original coordinate")
                else:
                    _url(item["source_url"])
    return value


def _record(
    coordinate: str, data: bytes, expected_sha256: str, source_url: str, pom_data: bytes, pom_url: str
) -> dict:
    jar, pom, _ = _files(coordinate)
    expected_sha256 = _digest(expected_sha256)
    _url(source_url)
    if len(data) > MAX_BYTES or hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ValueError("download/source SHA-256 mismatch or size limit exceeded")
    return {
        "source_url": source_url,
        "jar": {"path": jar, "sha256": expected_sha256, "size": len(data)},
        "pom": {
            "path": pom,
            "sha256": hashlib.sha256(pom_data).hexdigest(),
            "size": len(pom_data),
            "source_url": pom_url,
        },
    }


def publish_artifact(
    store: Path,
    coordinate: str,
    source: Path,
    expected_sha256: str,
    source_url: str,
    *,
    pom_source: Path | None = None,
    pom_sha256: str | None = None,
    pom_url: str | None = None,
    no_transitive_dependencies: bool = False,
) -> dict:
    """Publish pinned JAR/POM bytes, requiring explicit consent for a synthetic POM."""
    store = _path(store)
    data = _read(source)
    if no_transitive_dependencies:
        if any(v is not None for v in (pom_source, pom_sha256, pom_url)):
            raise ValueError("choose original POM or explicit no-transitive-dependencies")
        pom_data, provenance = _files(coordinate)[2], "generated:no-transitive-dependencies"
    else:
        if pom_source is None or pom_sha256 is None or pom_url is None:
            raise ValueError("original POM and digest required unless no_transitive_dependencies=True")
        pom_data, provenance = _read(pom_source), _url(pom_url)
        if hashlib.sha256(pom_data).hexdigest() != _digest(pom_sha256):
            raise ValueError("POM SHA-256 mismatch")
    record = _record(coordinate, data, expected_sha256, source_url, pom_data, provenance)
    with _lock(store):
        manifest = _manifest(store, missing=True)
        existing = manifest["artifacts"].get(coordinate)
        if existing is not None:
            if existing["jar"] != record["jar"] or existing["pom"]["sha256"] != record["pom"]["sha256"]:
                raise ValueError(f"immutable coordinate conflict: {coordinate}")
            return existing
        for kind, content in (("jar", data), ("pom", pom_data)):
            path = _path(store / record[kind]["path"])
            if path.exists():
                if _read(path) != content:
                    raise ValueError(f"unindexed coordinate conflict: {coordinate}")
            else:
                atomic_publish_file(path, content)
        manifest["artifacts"][coordinate] = record
        atomic_publish_file(store / MANIFEST, _json(manifest))
        return record


def validate_snapshot(destination: Path) -> dict:
    """Validate every manifested byte and reject extra files, links and special nodes."""
    root = _path(destination)
    value = _manifest(root)
    expected = {MANIFEST} | {r[k]["path"] for r in value["artifacts"].values() for k in ("jar", "pom")}
    actual = set()
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(directory) / name
            mode = path.lstat().st_mode
            if stat.S_ISREG(mode):
                actual.add(path.relative_to(root).as_posix())
            elif not stat.S_ISDIR(mode):
                raise ValueError(f"unsafe snapshot entry: {path}")
    if expected != actual:
        raise ValueError("snapshot contains missing or unmanifested files")
    return value


def snapshot_repository(store: Path, destination: Path) -> dict:
    """Atomically create independent copies via atomic_publish_dir; reuse only an identical valid snapshot."""
    store, destination = _path(store), _path(destination)
    if store == destination or store in destination.parents or destination in store.parents:
        raise ValueError("snapshot and store must be separate trees")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with _lock(store) if store.exists() else nullcontext():
        manifest = _manifest(store, missing=True)
        if destination.exists() or destination.is_symlink():
            if validate_snapshot(destination) != manifest:
                raise ValueError("existing snapshot differs from current seed store")
            return manifest

        def _build(staging: Path) -> None:
            for record in manifest["artifacts"].values():
                for kind in ("jar", "pom"):
                    rel_path = record[kind]["path"]
                    atomic_publish_file(staging / rel_path, _read(store / rel_path))
            atomic_publish_file(staging / MANIFEST, _json(manifest))

        atomic_publish_dir(
            destination,
            _build,
            validator=lambda d: None if validate_snapshot(d) == manifest else (_ for _ in ()).throw(ValueError("snapshot validation mismatch")),
            ready_check=lambda d: validate_snapshot(d) == manifest,
            fail_on_invalid_existing=True,
        )
    return manifest


def _retry_delay(headers: Mapping[str, Any] | None, attempt: int) -> float:
    value = headers.get("Retry-After") if headers else None
    if value is None:
        return float(attempt + 1)
    try:
        delay = (
            float(value)
            if re.fullmatch(r"[0-9]+", str(value))
            else parsedate_to_datetime(str(value)).timestamp() - time.time()
        )
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("invalid Retry-After; refusing early retry") from exc
    if delay > MAX_RETRY_WAIT:
        raise ValueError(f"Retry-After {delay:.0f}s exceeds bounded wait; retry later")
    return max(0.0, delay)


def _validate_https_redirect(src: str, dst: str) -> bool:
    del src
    _url(dst)
    return True


def _download(url: str) -> tuple[bytes, int]:
    _url(url)
    for attempt in range(4):
        try:
            data, _, _, final_url = fetch_bounded_bytes(
                url,
                max_bytes=MAX_BYTES,
                timeout=TIMEOUT_SECONDS,
                max_redirects=5,
                validate_redirect=_validate_https_redirect,
                overflow_message="download exceeds size limit",
            )
            _url(final_url)
            return data, attempt + 1
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (429, 503) or attempt == 3:
                raise
            time.sleep(_retry_delay(exc.response.headers, attempt))
        except (httpx.RequestError, OSError, TimeoutError):
            if attempt == 3:
                raise
            time.sleep(attempt + 1)
    raise AssertionError("unreachable")


def fetch_artifact(
    store: Path,
    coordinate: str,
    url: str,
    sha256: str,
    *,
    pom_url: str | None = None,
    pom_sha256: str | None = None,
    no_transitive_dependencies: bool = False,
) -> dict:
    """Fetch pinned HTTPS JAR/POM, with at most three retries and no hit network I/O."""
    _coordinate(coordinate)
    _url(url)
    sha256 = _digest(sha256)
    if no_transitive_dependencies:
        if pom_url is not None or pom_sha256 is not None:
            raise ValueError("choose original POM or no-transitive-dependencies")
        expected_pom = hashlib.sha256(_files(coordinate)[2]).hexdigest()
    else:
        if pom_url is None or pom_sha256 is None:
            raise ValueError("original POM URL and digest required")
        _url(pom_url)
        expected_pom = _digest(pom_sha256)
    store = _path(store)
    key = hashlib.sha256(coordinate.encode()).hexdigest()
    with _lock(store, f".download-{key}.lock"):
        with _lock(store):
            existing = _manifest(store, missing=True)["artifacts"].get(coordinate)
            if existing is not None:
                if existing["jar"]["sha256"] != sha256 or existing["pom"]["sha256"] != expected_pom:
                    raise ValueError(f"immutable coordinate conflict: {coordinate}")
                return {"artifact": existing, "cache_hit": True, "download_attempts": 0}
        data, attempts = _download(url)
        if hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError("download SHA-256 mismatch")
        pom_data = None
        if not no_transitive_dependencies:
            assert pom_url is not None
            pom_data, pom_attempts = _download(pom_url)
            attempts += pom_attempts
        if pom_data is not None and hashlib.sha256(pom_data).hexdigest() != expected_pom:
            raise ValueError("POM SHA-256 mismatch")
        with tempfile.TemporaryDirectory(prefix=".download-", dir=store) as temporary:
            source = Path(temporary) / "artifact.jar"
            source.write_bytes(data)
            pom_source = None
            if pom_data is not None:
                pom_source = Path(temporary) / "artifact.pom"
                pom_source.write_bytes(pom_data)
            record = publish_artifact(
                store,
                coordinate,
                source,
                sha256,
                url,
                pom_source=pom_source,
                pom_sha256=pom_sha256,
                pom_url=pom_url,
                no_transitive_dependencies=no_transitive_dependencies,
            )
            return {"artifact": record, "cache_hit": False, "download_attempts": attempts}


def verify_repository(destination: Path) -> dict:
    """Verify a frozen repository snapshot before a sandbox mount."""
    return validate_snapshot(destination)


def verify_store(store: Path) -> dict:
    """Validate a host store while allowing only its recognized lock/temp entries."""
    store = _path(store)
    with _lock(store) if store.exists() else nullcontext():
        manifest = _manifest(store, missing=True)
        expected = ({MANIFEST} if (store / MANIFEST).exists() else set()) | {
            r[k]["path"] for r in manifest["artifacts"].values() for k in ("jar", "pom")
        }
        actual = set()
        for directory, dirs, files in os.walk(store, followlinks=False):
            parent = Path(directory)
            if parent == store:
                dirs[:] = [d for d in dirs if not d.startswith((".download-", ".staging-"))]
            for name in dirs + files:
                if parent == store and (
                    name == ".publication.lock"
                    or name.startswith((".download-", ".seed-", ".tmp-", ".staging-"))
                    or name.endswith(".lock")
                ):
                    continue
                path = parent / name
                mode = path.lstat().st_mode
                if stat.S_ISREG(mode):
                    actual.add(path.relative_to(store).as_posix())
                elif not stat.S_ISDIR(mode):
                    raise ValueError(f"unsafe store entry: {path}")
        if expected != actual:
            raise ValueError("dependency store contains missing or unmanifested files")
        return manifest


def repository_init_script(coordinates: Sequence[str] | Mapping[str, Any]) -> str:
    """Route only exact seeded versions locally, including buildscript lookups."""
    filters = []
    for coordinate in sorted(coordinates):
        group, artifact, version = coordinate.split(":")
        if any(
            any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-" for c in v)
            for v in (group, artifact, version)
        ):
            raise ValueError("unsafe dependency coordinate for Gradle init script")
        filters.append(f"                includeVersion('{group}', '{artifact}', '{version}')")
    if not filters:
        return "// ModPort: no verified Maven seeds in this Run.\n"
    return (
        """// Generated by ModPort from the frozen dependency manifest.
def configureSeed = { repos ->
    if (repos.findByName('ModPortVerifiedSeed') == null) {
        repos.exclusiveContent {
            forRepository {
                repos.maven {
                    name = 'ModPortVerifiedSeed'
                    url = 'file:/modport-dependencies/repository'
                    metadataSources { mavenPom(); artifact() }
                }
            }
            filter {
"""
        + "\n".join(filters)
        + """
            }
        }
    }
}
def useProjectRepositories = true
gradle.settingsEvaluated { settings ->
    configureSeed(settings.dependencyResolutionManagement.repositories)
    useProjectRepositories = settings.dependencyResolutionManagement.repositoriesMode.get().name() == 'PREFER_PROJECT'
}
gradle.beforeProject { project ->
    if (useProjectRepositories) { configureSeed(project.repositories) }
    configureSeed(project.buildscript.repositories)
}
"""
    )


def validate_dependency_seed_location(store: str | Path, root: str | Path) -> Path:
    store_p = _path(Path(store))
    root_p = Path(root).resolve()
    if store_p == root_p or store_p.is_relative_to(root_p) or root_p.is_relative_to(store_p):
        raise ValueError("shared dependency store and Run must not contain each other")
    return store_p


def prepare_dependency_seed(store: str | Path, root: str | Path) -> dict[str, dict[str, str]]:
    """Freeze a copy and its init script as submission evidence."""
    root_p = Path(root)
    store_p = validate_dependency_seed_location(store, root_p)
    manifest = snapshot_repository(store_p, root_p / REPOSITORY)
    script = root_p / INIT_SCRIPT
    atomic_publish_file(script, repository_init_script(manifest["artifacts"]))
    return {
        alias: {"path": relative, "sha256": file_digest(root_p / relative), "media_type": media}
        for alias, relative, media in (
            ("dependency_repository", REPOSITORY + "/manifest.json", "application/json"),
            ("dependency_repository_init", INIT_SCRIPT, "text/plain"),
        )
    }


def dependency_mounts(root: str | Path, args: Sequence[str]) -> tuple[list[str], list[str]]:
    """Authenticate the frozen seed and add a read-only mount and init flag."""
    root_p = Path(root)
    header_path = root_p / "run.json"
    if not header_path.exists():
        return [], list(args)
    if header_path.is_symlink():
        raise RuntimeError("unsafe dependency seed Run header")
    header = json.loads(header_path.read_text(encoding="utf-8"))
    refs = header.get("initial_refs", {})
    ref = refs.get("dependency_repository")
    if ref is None:
        if header.get("request", {}).get("dependency_cache"):
            raise RuntimeError("configured dependency repository is not frozen")
        return [], list(args)
    try:
        if ref["path"] != REPOSITORY + "/manifest.json":
            raise ValueError("unexpected dependency repository path")
        manifest_path = verified_path(root_p, ref)
        if file_digest(manifest_path) != ref.get("sha256"):
            raise ValueError("dependency manifest differs from its frozen digest")
        script_ref = refs["dependency_repository_init"]
        if script_ref["path"] != INIT_SCRIPT:
            raise ValueError("unexpected dependency init script path")
        script = verified_path(root_p, script_ref)
        if file_digest(script) != script_ref.get("sha256"):
            raise ValueError("dependency init script differs from its frozen digest")
        manifest = verify_repository(root_p / REPOSITORY)
    except (OSError, ValueError, KeyError) as error:
        raise RuntimeError(f"dependency seed validation failed: {error}") from error
    result = list(args)
    if not manifest["artifacts"]:
        return [], result
    if "/workspace/gradlew" in result:
        offset = result.index("/workspace/gradlew") + 1
        result[offset:offset] = ["--init-script", "/modport-dependency.init.gradle"]
    elif not (len(result) >= 3 and result[:2] in (["/bin/sh", "-lc"], ["sh", "-lc"])):
        return [], result
    mounts = [
        "--ro-bind",
        str(root_p / REPOSITORY),
        "/modport-dependencies",
        "--ro-bind",
        str(script),
        "/modport-dependency.init.gradle",
    ]
    return mounts, result


def gradle_failure_kind(output: str) -> str:
    """Classify dependency transport failures without restarting the build."""
    lower = output.lower()
    if "received status code 429" in lower or "429 too many requests" in lower:
        return "dependency_rate_limited"
    if any(
        marker in lower
        for marker in (
            "unknownhostexception",
            "temporary failure in name resolution",
            "received status code 503",
            "connect timed out",
            "connection timed out",
            "read timed out",
            "connection refused",
            "network is unreachable",
        )
    ):
        return "dependency_resolution_failed"
    return "gradle_failed"
