"""Cross-platform Java runtime discovery, custom JDK binding, and Temurin JDK installer."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
from html.parser import HTMLParser
import http.client
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any, Literal
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4
import zipfile

from .platform_files import FileLock, assert_no_reparse, atomic_write, make_private_directory
from .platform_matrix import gradle_supports_bootstrap_java, normalize_java_major

DEFAULT_JAVA_FEATURE_VERSION = 21
JavaInstallScope = Literal["modport", "global"]
JavaSourceKind = Literal["custom", "modport", "global", "system"]
JavaMirrorPreference = Literal["auto", "tuna", "adoptium"]
JavaMirrorId = Literal["tuna", "adoptium"]
JavaInstallStage = Literal[
    "checking",
    "resolving",
    "downloading",
    "extracting",
    "verifying",
    "configuring",
]

TUNA_ADOPTIUM_BASE_URL = "https://mirrors.tuna.tsinghua.edu.cn/Adoptium"
ADOPTIUM_RELEASES_PAGE_URL = "https://adoptium.net/temurin/releases/?version=21"
TUNA_DOWNLOAD_PAGE_URL = "https://mirrors.tuna.tsinghua.edu.cn/Adoptium/21/jdk/"

_MAX_METADATA_BYTES = 1024 * 1024
_MAX_CONFIG_BYTES = 8192
_MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 1536 * 1024 * 1024
_MAX_EXTRACTED_ENTRIES = 25000
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_HTTP_TIMEOUT_SECONDS = 60.0
_METADATA_TIMEOUT_SECONDS = 15.0
_DOWNLOAD_CONNECT_TIMEOUT_SECONDS = 15.0
_DOWNLOAD_READ_TIMEOUT_SECONDS = 20.0
_STALL_WARNING_AFTER_SECONDS = 15.0
_STALL_SPEED_THRESHOLD_BPS = 50.0 * 1024.0
_STALL_FALLBACK_AFTER_SECONDS = 25.0
_STALL_FALLBACK_SPEED_THRESHOLD_BPS = 40.0 * 1024.0
_SPEED_WINDOW_SECONDS = 10.0
_PROGRESS_EMIT_INTERVAL_SECONDS = 0.12

_POSIX_PROFILE_BEGIN = "# >>> modport-jdk >>>"
_POSIX_PROFILE_END = "# <<< modport-jdk <<<"
_JDK_BIN_TOOLS = ("java", "javac", "jar", "javadoc", "javap", "jps", "jstack", "keytool")
_EXCLUDED_ARCHIVE_TOKENS = ("debugimage", "testimage", "static-libs", "sources", "jmods", "sbom")


class JavaInstallCancelled(RuntimeError):
    """Raised when an in-progress JDK installation is cancelled by the user or shutdown."""


class JavaDownloadStalled(RuntimeError):
    """Raised when a mirror download stalls below minimum usable throughput."""


@dataclass(frozen=True)
class DiscoveredJava:
    """A validated local Java runtime or JDK installation."""

    java_home: Path
    java_executable: Path
    major: int | None
    has_javac: bool
    source: JavaSourceKind

    def display_detail(self, *, modport_tag: str = "ModPort", custom_tag: str = "Custom") -> str:
        base = str(self.java_home) if self.major is not None else str(self.java_executable)
        if self.major is None:
            return base
        if self.source == "custom":
            return f"{base} · Java {self.major} ({custom_tag})"
        if self.source == "modport":
            return f"{base} · Java {self.major} ({modport_tag})"
        return f"{base} · Java {self.major}"


@dataclass(frozen=True)
class JavaInstallProgress:
    """Structured progress snapshot emitted during automatic JDK installation."""

    stage: JavaInstallStage
    mirror_id: JavaMirrorId | None = None
    source_host: str | None = None
    fallback_used: bool = False
    attempt: int = 1
    total_attempts: int = 1
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    speed_bps: float | None = None
    eta_seconds: float | None = None
    extracted_entries: int = 0
    total_entries: int | None = None
    stalled: bool = False
    detail: str | None = None


@dataclass(frozen=True)
class JavaInstallResult:
    """Outcome of a Java runtime installation or existing-installation reuse."""

    runtime: DiscoveredJava
    reused_existing: bool
    scope: JavaInstallScope
    configured_user_env: bool = False
    mirror_id: JavaMirrorId | None = None
    fallback_used: bool = False


def _java_exe_name(*, is_windows: bool | None = None) -> str:
    win = (os.name == "nt") if is_windows is None else is_windows
    return "java.exe" if win else "java"


def _javac_exe_name(*, is_windows: bool | None = None) -> str:
    win = (os.name == "nt") if is_windows is None else is_windows
    return "javac.exe" if win else "javac"


def _subprocess_creationflags() -> int:
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise JavaInstallCancelled("Java installation was cancelled")


def read_java_release_major(java_home: Path) -> int | None:
    """Read JAVA_VERSION major from a JDK/JRE ``release`` file without spawning a process."""
    release_file = java_home / "release"
    try:
        if not release_file.is_file() or release_file.is_symlink():
            return None
        with release_file.open("rb") as handle:
            raw = handle.read(65537)
        if len(raw) > 65536:
            return None
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r'^JAVA_VERSION="([^"]+)"', text, re.MULTILINE)
    if not match:
        return None
    norm = normalize_java_major(match.group(1))
    return int(norm) if norm is not None else None


def _inspect_java_home_candidate(
    candidate: Path,
    source: JavaSourceKind,
    *,
    is_windows: bool | None = None,
) -> DiscoveredJava | None:
    exe_name = _java_exe_name(is_windows=is_windows)
    javac_name = _javac_exe_name(is_windows=is_windows)
    homes_to_try = [candidate]
    mac_home = candidate / "Contents" / "Home"
    if mac_home.is_dir():
        homes_to_try.insert(0, mac_home)
    for home in homes_to_try:
        try:
            if not home.is_dir():
                continue
            java_exe = home / "bin" / exe_name
            if not java_exe.is_file():
                continue
            resolved_home = home.resolve()
            resolved_exe = java_exe.resolve()
            if not resolved_exe.is_file():
                continue
            major = read_java_release_major(resolved_home)
            if major is None:
                major = read_java_release_major(home)
            has_javac = (resolved_home / "bin" / javac_name).is_file() or (home / "bin" / javac_name).is_file()
            return DiscoveredJava(
                java_home=resolved_home,
                java_executable=resolved_exe,
                major=major,
                has_javac=has_javac,
                source=source,
            )
        except OSError:
            continue
    return None


def _candidate_rank(item: DiscoveredJava) -> tuple[int, int, int, int, int]:
    major = item.major
    if major == 21:
        major_score = 5
    elif major == 17:
        major_score = 4
    elif major is not None and major >= 21:
        major_score = 3
    elif major is not None and major >= 11:
        major_score = 2
    elif major is not None and major >= 8:
        major_score = 1
    else:
        major_score = 0
    source_score = {"custom": 4, "modport": 3, "global": 2, "system": 1}.get(item.source, 0)
    return (
        1 if (item.source == "custom" and item.has_javac) else 0,
        1 if item.has_javac else 0,
        major_score,
        source_score,
        major or 0,
    )


def _iter_children_dirs(parent: Path) -> list[Path]:
    try:
        if not parent.is_dir() or parent.is_symlink():
            return []
        return sorted((p for p in parent.iterdir() if p.is_dir()), reverse=True)
    except OSError:
        return []


def _system_jdk_roots(environ: Mapping[str, str], eff_home: Path) -> list[Path]:
    roots: list[Path] = []
    if sys.platform == "win32":
        for env_key in ("ProgramFiles", "ProgramW6432", "LOCALAPPDATA"):
            base_val = environ.get(env_key)
            if not base_val:
                continue
            base = Path(base_val)
            if env_key == "LOCALAPPDATA":
                base = base / "Programs"
            for vendor in ("Eclipse Adoptium", "AdoptOpenJDK", "Java", "Microsoft", "BellSoft", "Zulu"):
                roots.extend(_iter_children_dirs(base / vendor))
    elif sys.platform == "darwin":
        for jvm_base in (
            Path("/Library/Java/JavaVirtualMachines"),
            eff_home / "Library" / "Java" / "JavaVirtualMachines",
        ):
            roots.extend(_iter_children_dirs(jvm_base))
        for brew_opt in (Path("/opt/homebrew/opt"), Path("/usr/local/opt")):
            if brew_opt.is_dir():
                for child in _iter_children_dirs(brew_opt):
                    if child.name == "openjdk" or child.name.startswith("openjdk@"):
                        jdk_bundle = child / "libexec" / "openjdk.jdk"
                        if jdk_bundle.is_dir():
                            roots.append(jdk_bundle)
    else:
        roots.extend(_iter_children_dirs(Path("/usr/lib/jvm")))
        roots.extend(_iter_children_dirs(Path("/usr/java")))

    sdkman_current = eff_home / ".sdkman" / "candidates" / "java" / "current"
    if sdkman_current.is_dir():
        roots.append(sdkman_current)
    roots.extend(_iter_children_dirs(eff_home / ".sdkman" / "candidates" / "java"))
    roots.extend(_iter_children_dirs(eff_home / ".local" / "share" / "mise" / "installs" / "java"))
    return roots


def managed_jdks_dir(data_root: Path) -> Path:
    """Return the ModPort-owned directory storing private portable JDKs."""
    if sys.platform == "win32":
        return Path(data_root) / "jdks"
    return Path(data_root) / "toolchains" / "jdks"


def configured_java_config_path(data_root: Path) -> Path:
    """Return the path storing an explicitly selected local JDK home."""
    return Path(data_root) / "toolchains" / "java-config.json"


def read_configured_java_home(data_root: Path) -> Path | None:
    """Read a persisted custom local JDK home if present and valid."""
    cfg_path = configured_java_config_path(data_root)
    try:
        if not cfg_path.is_file() or cfg_path.is_symlink():
            return None
        with cfg_path.open("rb") as handle:
            raw = handle.read(_MAX_CONFIG_BYTES + 1)
        if len(raw) > _MAX_CONFIG_BYTES:
            return None
        doc = json.loads(raw.decode("utf-8"))
        if not isinstance(doc, dict):
            return None
        java_home = doc.get("java_home")
        if not isinstance(java_home, str) or not java_home.strip():
            return None
        candidate = Path(java_home.strip())
        if not candidate.is_absolute():
            return None
        return candidate
    except (OSError, ValueError):
        return None


def _parse_java_version_output(text: str) -> int | None:
    match = re.search(r'version\s+"([^"]+)"', text)
    if not match:
        return None
    norm = normalize_java_major(match.group(1))
    return int(norm) if norm is not None else None


def _probe_java_executable_version(java_home: Path, *, expected_major: int | None = None) -> int | None:
    exe_path = java_home / "bin" / _java_exe_name()
    if not exe_path.is_file():
        raise RuntimeError("JDK binary is missing java executable")
    clean_env = {"PATH": os.environ.get("PATH", ""), "JAVA_HOME": str(java_home)}
    if sys.platform == "win32":
        for win_key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP"):
            if win_key in os.environ:
                clean_env[win_key] = os.environ[win_key]
    proc = subprocess.run(
        [str(exe_path), "-version"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        env=clean_env,
        check=False,
        creationflags=_subprocess_creationflags(),
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    if proc.returncode != 0:
        raise RuntimeError(f"JDK self-check failed (exit {proc.returncode}): {combined.strip()[:240]}")
    probed_major = _parse_java_version_output(combined)
    if expected_major is not None and probed_major is not None and probed_major != int(expected_major):
        raise RuntimeError(f"JDK version ({probed_major}) did not match expected Java {expected_major}")
    return probed_major


def validate_local_java_directory(
    selected_path: Path | str,
    *,
    verify_runner: Callable[[Path, int | None], int | None] | None = None,
) -> DiscoveredJava:
    """Validate a user-selected local JDK folder (accepting JDK root, ``bin/``, or single extracted subdir)."""
    raw = str(selected_path or "").strip()
    if not raw or any(ord(ch) < 32 for ch in raw):
        raise ValueError("Invalid JDK directory path")
    base = Path(raw).expanduser()
    if not base.is_absolute():
        raise ValueError("JDK directory path must be absolute")
    if not base.exists() or not base.is_dir():
        raise ValueError("Selected JDK path does not exist or is not a directory")

    candidates: list[Path] = [base]
    if base.name.lower() == "bin" and base.parent != base:
        candidates.append(base.parent)
    try:
        direct_children = [child for child in sorted(base.iterdir()) if child.is_dir()]
    except OSError:
        direct_children = []
    if len(direct_children) == 1:
        candidates.append(direct_children[0])

    found_jre_only: DiscoveredJava | None = None
    matched_jdk: DiscoveredJava | None = None
    for cand in candidates:
        inspected = _inspect_java_home_candidate(cand, "custom")
        if inspected is None:
            continue
        if inspected.has_javac:
            matched_jdk = inspected
            break
        if found_jre_only is None:
            found_jre_only = inspected

    if matched_jdk is None:
        if found_jre_only is not None:
            raise ValueError("Selected folder contains a JRE without javac; please choose a full JDK folder.")
        raise ValueError("Selected folder does not contain bin/java and bin/javac; please choose a JDK root folder.")

    probed_major: int | None
    if verify_runner is not None:
        probed_major = verify_runner(matched_jdk.java_home, matched_jdk.major)
    else:
        probed_major = _probe_java_executable_version(matched_jdk.java_home)

    final_major = matched_jdk.major if matched_jdk.major is not None else probed_major
    return DiscoveredJava(
        java_home=matched_jdk.java_home,
        java_executable=matched_jdk.java_executable,
        major=final_major,
        has_javac=True,
        source="custom",
    )


def configure_local_java_home(
    data_root: Path,
    selected_path: Path | str,
    *,
    verify_runner: Callable[[Path, int | None], int | None] | None = None,
) -> DiscoveredJava:
    """Validate and persist a user-selected local JDK directory under ``data_root``."""
    validated = validate_local_java_directory(selected_path, verify_runner=verify_runner)
    toolchains_dir = _ensure_safe_jdks_root(Path(data_root), ("toolchains",))
    cfg_path = toolchains_dir / "java-config.json"
    if cfg_path.is_symlink():
        raise ValueError(f"Java configuration file must not be a symbolic link: {cfg_path}")
    payload = json.dumps({"java_home": str(validated.java_home)}, ensure_ascii=False, indent=2) + "\n"
    atomic_write(cfg_path, payload.encode("utf-8"))
    return validated


def clear_configured_java_home(data_root: Path) -> bool:
    """Remove any persisted custom local JDK binding."""
    cfg_path = configured_java_config_path(data_root)
    if cfg_path.is_symlink():
        raise ValueError(f"Java configuration file must not be a symbolic link: {cfg_path}")
    try:
        cfg_path.unlink()
        return True
    except FileNotFoundError:
        return False


def list_java_runtimes(
    data_root: Path | None = None,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    home_dir: Path | None = None,
    include_system_dirs: bool = True,
    environ: Mapping[str, str] | None = None,
) -> list[DiscoveredJava]:
    """Discover all valid Java runtimes across custom, ModPort, user-global, PATH, and OS paths."""
    eff_env: Mapping[str, str] = os.environ if environ is None else environ
    eff_home = Path(home_dir) if home_dir is not None else Path.home()
    seen_exes: set[Path] = set()
    discovered: list[DiscoveredJava] = []

    config_data_roots: list[Path] = []
    managed_roots: list[Path] = []
    def _add_root(root_cand: Path) -> None:
        if root_cand not in config_data_roots:
            config_data_roots.append(root_cand)
        for cand_jdks in (managed_jdks_dir(root_cand), root_cand / "jdks", root_cand / "toolchains" / "jdks"):
            if cand_jdks not in managed_roots:
                managed_roots.append(cand_jdks)

    if data_root is not None:
        dr = Path(data_root)
        _add_root(dr)
        if dr.parent.name in {"instances", "runs"}:
            _add_root(dr.parent.parent)
        marker = dr / "desktop-instance.json"
        if marker.is_file() and not marker.is_symlink():
            try:
                marker_doc = json.loads(marker.read_text(encoding="utf-8"))
                app_root = marker_doc.get("application_root") if isinstance(marker_doc, dict) else None
                if isinstance(app_root, str) and app_root.strip():
                    _add_root(Path(app_root.strip()))
            except (OSError, ValueError):
                pass
    if include_system_dirs:
        try:
            from .user_paths import data_root as resolve_user_data_root

            _add_root(resolve_user_data_root())
        except Exception:
            pass
        try:
            from .shared_environment import storage_root

            _add_root(storage_root())
        except Exception:
            pass
        if sys.platform == "win32":
            roaming = eff_env.get("APPDATA", "").strip()
            if roaming:
                _add_root(Path(roaming) / "io.github.flightdan.modport")

    custom_homes: list[Path] = []
    for cdr in config_data_roots:
        configured = read_configured_java_home(cdr)
        if configured is not None:
            try:
                resolved_cfg = configured.resolve()
                if resolved_cfg not in custom_homes:
                    custom_homes.append(resolved_cfg)
            except OSError:
                continue

    resolved_managed_roots: list[Path] = []
    for mr in managed_roots:
        try:
            if mr.exists():
                rmr = mr.resolve()
                if rmr not in resolved_managed_roots:
                    resolved_managed_roots.append(rmr)
        except OSError:
            continue
    global_root = (eff_home / ".jdks").resolve() if (eff_home / ".jdks").exists() else None

    def classify_home(resolved_home: Path, default_source: JavaSourceKind) -> JavaSourceKind:
        if resolved_home in custom_homes:
            return "custom"
        for rmr in resolved_managed_roots:
            if resolved_home == rmr or rmr in resolved_home.parents:
                return "modport"
        if global_root is not None and (resolved_home == global_root or global_root in resolved_home.parents):
            return "global"
        return default_source

    def add_candidate(cand: Path, default_source: JavaSourceKind) -> None:
        item = _inspect_java_home_candidate(cand, default_source)
        if item is None:
            return
        actual_source = classify_home(item.java_home, default_source)
        if actual_source != item.source:
            item = DiscoveredJava(
                java_home=item.java_home,
                java_executable=item.java_executable,
                major=item.major,
                has_javac=item.has_javac,
                source=actual_source,
            )
        if item.java_executable not in seen_exes:
            seen_exes.add(item.java_executable)
            discovered.append(item)

    for ch in custom_homes:
        add_candidate(ch, "custom")

    for mr in managed_roots:
        for child in _iter_children_dirs(mr):
            add_candidate(child, "modport")

    for child in _iter_children_dirs(eff_home / ".jdks"):
        add_candidate(child, "global")

    env_java_home = eff_env.get("JAVA_HOME", "").strip()
    if env_java_home:
        add_candidate(Path(env_java_home), "system")

    found_on_path = which_fn("java")
    if found_on_path:
        try:
            resolved_bin = Path(found_on_path).resolve()
            if resolved_bin.is_file():
                add_candidate(resolved_bin.parent.parent, "system")
                if resolved_bin not in seen_exes:
                    javac_found = which_fn("javac")
                    has_javac = bool(javac_found and Path(javac_found).is_file())
                    seen_exes.add(resolved_bin)
                    discovered.append(
                        DiscoveredJava(
                            java_home=resolved_bin.parent.parent,
                            java_executable=resolved_bin,
                            major=None,
                            has_javac=has_javac,
                            source=classify_home(resolved_bin.parent.parent, "system"),
                        )
                    )
        except OSError:
            pass

    if include_system_dirs:
        for sys_cand in _system_jdk_roots(eff_env, eff_home):
            add_candidate(sys_cand, "system")

    cache_roots: list[Path] = []
    if data_root is not None:
        cache_roots.append(Path(data_root) / "cache" / "gradle")
    if include_system_dirs:
        try:
            from .shared_environment import storage_root

            sr = storage_root()
            if (sr / "toolchains" / "jdks").is_dir():
                for child in _iter_children_dirs(sr / "toolchains" / "jdks"):
                    add_candidate(child, "modport")
            cache_roots.append(sr / "cache" / "gradle")
        except Exception:
            pass
    for cache_gradle in cache_roots:
        try:
            if cache_gradle.is_dir() and not cache_gradle.is_symlink():
                for gradle_dir in _iter_children_dirs(cache_gradle):
                    for jdk_dir in _iter_children_dirs(gradle_dir / "jdks"):
                        add_candidate(jdk_dir, "system")
        except OSError:
            continue

    discovered.sort(key=_candidate_rank, reverse=True)
    return discovered


def discover_java_runtime(
    data_root: Path | None = None,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    home_dir: Path | None = None,
    include_system_dirs: bool = True,
    environ: Mapping[str, str] | None = None,
) -> DiscoveredJava | None:
    """Return the highest-ranked available Java runtime, or ``None`` when none is installed."""
    runtimes = list_java_runtimes(
        data_root,
        which_fn=which_fn,
        home_dir=home_dir,
        include_system_dirs=include_system_dirs,
        environ=environ,
    )
    return runtimes[0] if runtimes else None


def discover_compatible_bootstrap_java_home(
    data_root: Path | None,
    gradle_version: str,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    home_dir: Path | None = None,
    include_system_dirs: bool = True,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """Find a JDK home whose major version can bootstrap ``gradle_version``."""
    for runtime in list_java_runtimes(
        data_root,
        which_fn=which_fn,
        home_dir=home_dir,
        include_system_dirs=include_system_dirs,
        environ=environ,
    ):
        if runtime.major is not None and gradle_supports_bootstrap_java(gradle_version, runtime.major):
            return runtime.java_home
    return None


def resolve_adoptium_platform(
    *,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> tuple[str, str]:
    """Map Python platform identifiers to Adoptium API v3 ``(os, architecture)`` values."""
    plat = (sys.platform if sys_platform is None else sys_platform).lower()
    if plat == "win32":
        adoptium_os = "windows"
    elif plat == "darwin":
        adoptium_os = "mac"
    elif plat.startswith("linux"):
        adoptium_os = "linux"
    else:
        raise RuntimeError(f"Unsupported operating system for automatic JDK installation: {plat}")

    raw_arch = (platform.machine() if machine is None else machine).strip().lower()
    arch_map = {
        "x86_64": "x64",
        "amd64": "x64",
        "aarch64": "aarch64",
        "arm64": "aarch64",
        "armv7l": "arm",
        "ppc64le": "ppc64le",
        "riscv64": "riscv64",
        "s390x": "s390x",
    }
    adoptium_arch = arch_map.get(raw_arch)
    if adoptium_arch is None:
        raise RuntimeError(f"Unsupported CPU architecture for automatic JDK installation: {raw_arch or 'unknown'}")
    return adoptium_os, adoptium_arch


def resolve_mirror_order(
    mirror: JavaMirrorPreference = "auto",
    *,
    locale: str = "en",
) -> list[JavaMirrorId]:
    """Resolve ordered mirror attempts. Chinese auto-mode prefers Tsinghua TUNA then falls back to Adoptium."""
    if mirror == "tuna":
        return ["tuna"]
    if mirror == "adoptium":
        return ["adoptium"]
    if mirror != "auto":
        raise ValueError(f"Unsupported Java mirror preference: {mirror!r}")
    norm_locale = str(locale or "").strip().lower()
    if norm_locale == "zh" or norm_locale.startswith(("zh-", "zh_")):
        return ["tuna", "adoptium"]
    return ["adoptium", "tuna"]


def _validate_https_download_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError(f"JDK download requires an HTTPS URL: {url}")
    if parsed.username or parsed.password:
        raise ValueError("JDK download URL must not contain credentials")
    host = parsed.hostname.lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise ValueError("JDK download URL must not target a local host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        raise ValueError("JDK download URL must not target a private IP address")


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_https_download_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _default_url_opener() -> Callable[..., Any]:
    director = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
    return director.open


class _HttpxStreamAdapter:
    """Adapter exposing a urllib-like streaming response interface backed by httpx."""

    def __init__(self, client: Any, stream_cm: Any, response: Any, final_url: str) -> None:
        self._client = client
        self._stream_cm = stream_cm
        self._response = response
        self._final_url = final_url
        self._iter = response.iter_bytes(chunk_size=_DOWNLOAD_CHUNK_BYTES)
        self._buf = bytearray()
        self._eof = False
        self._closed = False
        self._close_lock = threading.Lock()
        self.headers = response.headers

    def geturl(self) -> str:
        return self._final_url

    def read(self, size: int = -1) -> bytes:
        while not self._eof and (size < 0 or len(self._buf) < size):
            try:
                chunk = next(self._iter)
            except StopIteration:
                self._eof = True
                break
            if chunk:
                self._buf.extend(chunk)
        if size < 0 or size >= len(self._buf):
            out = bytes(self._buf)
            self._buf.clear()
            return out
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._stream_cm.__exit__(None, None, None)
        except Exception:
            pass
        try:
            self._client.close()
        except Exception:
            pass

    def __enter__(self) -> "_HttpxStreamAdapter":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def _safe_httpx_mounts() -> dict[str, Any] | None:
    """Build httpx proxy mounts from environment/OS registry, skipping unsupported SOCKS when socksio is absent."""
    import importlib.util
    import httpx

    has_socks = importlib.util.find_spec("socksio") is not None
    raw_proxies = urllib.request.getproxies()
    mounts: dict[str, Any] = {}
    for scheme in ("http", "https", "all"):
        target = raw_proxies.get(scheme)
        if not target:
            continue
        url = target if "://" in target else f"http://{target}"
        parsed_scheme = urllib.parse.urlsplit(url).scheme.lower()
        if parsed_scheme.startswith("socks") and not has_socks:
            continue
        if parsed_scheme not in {"http", "https", "socks5", "socks5h", "socks4", "socks4a"}:
            continue
        try:
            mounts[f"{scheme}://"] = httpx.HTTPTransport(proxy=url)
        except Exception:
            continue

    no_proxy = raw_proxies.get("no", "")
    for host in (h.strip() for h in no_proxy.split(",") if h.strip()):
        if host == "*":
            return {}
        if "://" in host:
            mounts[host] = None
        elif host.lower() == "localhost":
            mounts[f"all://{host}"] = None
        else:
            mounts[f"all://*{host}"] = None
    return mounts or None


def _open_httpx_stream(
    req: urllib.request.Request,
    *,
    timeout: float,
    active_stream_hook: Callable[[Callable[[], None] | None], None] | None = None,
) -> _HttpxStreamAdapter:
    import httpx

    current_url = req.full_url
    _validate_https_download_url(current_url)
    headers = dict(req.header_items())
    read_timeout = max(1.0, float(timeout))
    connect_timeout = min(_DOWNLOAD_CONNECT_TIMEOUT_SECONDS, read_timeout)
    timeout_cfg = httpx.Timeout(
        connect=connect_timeout,
        read=read_timeout,
        write=read_timeout,
        pool=connect_timeout,
    )
    mounts = _safe_httpx_mounts()
    client = httpx.Client(
        follow_redirects=False,
        timeout=timeout_cfg,
        headers=headers,
        mounts=mounts,
        trust_env=False,
    )
    if active_stream_hook is not None:
        active_stream_hook(client.close)
    stream_cm: Any = None
    try:
        for _ in range(10):
            stream_cm = client.stream("GET", current_url)
            response = stream_cm.__enter__()
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                stream_cm.__exit__(None, None, None)
                stream_cm = None
                if not location:
                    raise RuntimeError("HTTP redirect response missing Location header")
                next_url = urllib.parse.urljoin(current_url, location)
                _validate_https_download_url(next_url)
                current_url = next_url
                continue
            if response.status_code >= 400:
                status_code = response.status_code
                reason = response.reason_phrase or ""
                stream_cm.__exit__(None, None, None)
                stream_cm = None
                raise RuntimeError(f"HTTP {status_code} {reason}".strip())
            adapter = _HttpxStreamAdapter(client, stream_cm, response, current_url)
            if active_stream_hook is not None:
                active_stream_hook(adapter.close)
            return adapter
        raise RuntimeError("JDK download exceeded maximum redirect count")
    except BaseException:
        if active_stream_hook is not None:
            active_stream_hook(None)
        if stream_cm is not None:
            try:
                stream_cm.__exit__(None, None, None)
            except Exception:
                pass
        try:
            client.close()
        except Exception:
            pass
        raise


def _default_stream_opener(
    active_stream_hook: Callable[[Callable[[], None] | None], None] | None = None,
) -> Callable[..., Any]:
    try:
        import httpx  # noqa: F401

        def _open(req: urllib.request.Request, *, timeout: float = _HTTP_TIMEOUT_SECONDS) -> _HttpxStreamAdapter:
            return _open_httpx_stream(req, timeout=timeout, active_stream_hook=active_stream_hook)

        return _open
    except ImportError:
        return _default_url_opener()


class _HrefCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        for key, value in attrs:
            if key.lower() == "href" and value:
                self.hrefs.append(value.strip())


def _natural_version_key(name: str) -> list[tuple[int, int | str]]:
    parts = re.split(r"(\d+)", name)
    return [(0, int(p)) if p.isdigit() else (1, p.lower()) for p in parts if p]


def _resolve_tuna_download_url(
    feature_version: int,
    adoptium_os: str,
    adoptium_arch: str,
    *,
    opener: Callable[..., Any],
    timeout: float = _METADATA_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    index_url = (
        f"{TUNA_ADOPTIUM_BASE_URL}/{int(feature_version)}/jdk/"
        f"{urllib.parse.quote(adoptium_arch)}/{urllib.parse.quote(adoptium_os)}/"
    )
    _validate_https_download_url(index_url)
    req = urllib.request.Request(
        index_url,
        headers={"Accept": "text/html,*/*", "User-Agent": "ModPort/2.0.0"},
    )
    with opener(req, timeout=timeout) as resp:
        payload = resp.read(_MAX_METADATA_BYTES + 1)
    if len(payload) > _MAX_METADATA_BYTES:
        raise RuntimeError("Tsinghua TUNA mirror directory listing exceeded size limit")
    html = payload.decode("utf-8", errors="replace")
    parser = _HrefCollector()
    parser.feed(html)

    expected_ext = ".zip" if adoptium_os == "windows" else ".tar.gz"
    expected_prefix = f"openjdk{int(feature_version)}u-jdk_"
    candidates: list[tuple[str, str]] = []
    for href in parser.hrefs:
        if not href or href.startswith(("?", "#", "/")):
            continue
        clean_name = urllib.parse.unquote(Path(urllib.parse.urlsplit(href).path).name)
        lower_name = clean_name.lower()
        if not lower_name.endswith(expected_ext):
            continue
        if any(tok in lower_name for tok in _EXCLUDED_ARCHIVE_TOKENS):
            continue
        if not (lower_name.startswith(expected_prefix) or "hotspot" in lower_name):
            continue
        resolved_url = urllib.parse.urljoin(index_url, href)
        _validate_https_download_url(resolved_url)
        candidates.append((resolved_url, clean_name))

    if not candidates:
        raise RuntimeError(
            f"No Temurin JDK {feature_version} ({adoptium_os}/{adoptium_arch}) package found on Tsinghua TUNA mirror"
        )
    candidates.sort(key=lambda item: _natural_version_key(item[1]), reverse=True)
    return candidates[0]


def _resolve_adoptium_download_url(
    feature_version: int,
    adoptium_os: str,
    adoptium_arch: str,
    *,
    opener: Callable[..., Any],
    timeout: float = _METADATA_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    assets_url = (
        f"https://api.adoptium.net/v3/assets/latest/{int(feature_version)}/hotspot"
        f"?architecture={urllib.parse.quote(adoptium_arch)}"
        f"&image_type=jdk&os={urllib.parse.quote(adoptium_os)}&vendor=eclipse"
    )
    _validate_https_download_url(assets_url)
    req = urllib.request.Request(
        assets_url,
        headers={"Accept": "application/json", "User-Agent": "ModPort/2.0.0"},
    )
    try:
        with opener(req, timeout=timeout) as resp:
            payload = resp.read(_MAX_METADATA_BYTES + 1)
        if len(payload) <= _MAX_METADATA_BYTES:
            items = json.loads(payload.decode("utf-8"))
            if isinstance(items, list):
                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    binary = entry.get("binary")
                    pkg = binary.get("package") if isinstance(binary, dict) else None
                    link = pkg.get("link") if isinstance(pkg, dict) else None
                    name = pkg.get("name") if isinstance(pkg, dict) else None
                    if isinstance(link, str) and link.strip():
                        clean_link = link.strip()
                        _validate_https_download_url(clean_link)
                        ext = ".zip" if adoptium_os == "windows" else ".tar.gz"
                        clean_name = (
                            Path(name).name
                            if isinstance(name, str) and name.strip()
                            else f"temurin-{feature_version}-{adoptium_os}-{adoptium_arch}{ext}"
                        )
                        return clean_link, clean_name
    except (OSError, ValueError, RuntimeError, urllib.error.URLError, http.client.HTTPException):
        pass

    fallback_url = (
        f"https://api.adoptium.net/v3/binary/latest/{int(feature_version)}/ga/"
        f"{urllib.parse.quote(adoptium_os)}/{urllib.parse.quote(adoptium_arch)}/jdk/hotspot/normal/eclipse"
    )
    _validate_https_download_url(fallback_url)
    ext = ".zip" if adoptium_os == "windows" else ".tar.gz"
    return fallback_url, f"temurin-{feature_version}-{adoptium_os}-{adoptium_arch}{ext}"


def _resolve_mirror_download_url(
    mirror_id: JavaMirrorId,
    feature_version: int,
    adoptium_os: str,
    adoptium_arch: str,
    *,
    opener: Callable[..., Any],
    timeout: float = _METADATA_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    if mirror_id == "tuna":
        return _resolve_tuna_download_url(
            feature_version,
            adoptium_os,
            adoptium_arch,
            opener=opener,
            timeout=timeout,
        )
    return _resolve_adoptium_download_url(
        feature_version,
        adoptium_os,
        adoptium_arch,
        opener=opener,
        timeout=timeout,
    )


def _extract_content_length(resp: Any) -> int | None:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    raw_val = None
    try:
        raw_val = headers.get("Content-Length") or headers.get("content-length")
    except Exception:
        return None
    if raw_val is None:
        return None
    try:
        parsed = int(str(raw_val).strip())
        return parsed if parsed > 0 else None
    except ValueError:
        return None


def _url_host(url: str) -> str | None:
    try:
        return urllib.parse.urlsplit(url).hostname
    except Exception:
        return None


def _download_archive(
    url: str,
    dest_file: Path,
    *,
    opener: Callable[..., Any],
    timeout: float = _DOWNLOAD_READ_TIMEOUT_SECONDS,
    progress_cb: Callable[[JavaInstallProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    active_stream_hook: Callable[[Callable[[], None] | None], None] | None = None,
    mirror_id: JavaMirrorId | None = None,
    fallback_used: bool = False,
    attempt: int = 1,
    total_attempts: int = 1,
    can_fallback: bool = False,
    stall_warning_seconds: float = _STALL_WARNING_AFTER_SECONDS,
    stall_fallback_seconds: float = _STALL_FALLBACK_AFTER_SECONDS,
    stall_speed_bps: float = _STALL_SPEED_THRESHOLD_BPS,
    fallback_speed_bps: float = _STALL_FALLBACK_SPEED_THRESHOLD_BPS,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> None:
    _check_cancelled(cancel_event)
    _validate_https_download_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "ModPort/2.0.0"})
    total = 0
    declared_total: int | None = None
    start_ts = monotonic_fn()
    last_emit = start_ts - _PROGRESS_EMIT_INTERVAL_SECONDS
    low_speed_since: float | None = None
    samples: deque[tuple[float, int]] = deque([(start_ts, 0)])

    def _emit(
        *,
        host: str | None,
        speed: float | None,
        eta: float | None,
        stalled: bool,
        force: bool = False,
    ) -> None:
        nonlocal last_emit
        if progress_cb is None:
            return
        now = monotonic_fn()
        if not force and (now - last_emit) < _PROGRESS_EMIT_INTERVAL_SECONDS:
            return
        last_emit = now
        progress_cb(
            JavaInstallProgress(
                stage="downloading",
                mirror_id=mirror_id,
                source_host=host,
                fallback_used=fallback_used,
                attempt=attempt,
                total_attempts=total_attempts,
                downloaded_bytes=total,
                total_bytes=declared_total,
                speed_bps=speed,
                eta_seconds=eta,
                stalled=stalled,
            )
        )

    try:
        with opener(req, timeout=timeout) as resp, dest_file.open("wb") as out:
            if active_stream_hook is not None and callable(getattr(resp, "close", None)):
                active_stream_hook(resp.close)
            try:
                declared_total = _extract_content_length(resp)
                if declared_total is not None and declared_total > _MAX_ARCHIVE_BYTES:
                    raise RuntimeError("Declared JDK archive size exceeds the 512 MiB safety limit")
                final_url = resp.geturl() if callable(getattr(resp, "geturl", None)) else url
                host = _url_host(final_url) or _url_host(url)
                _emit(host=host, speed=None, eta=None, stalled=False, force=True)

                was_stalled = False
                while True:
                    _check_cancelled(cancel_event)
                    chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
                    _check_cancelled(cancel_event)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_ARCHIVE_BYTES:
                        raise RuntimeError("Downloaded JDK archive exceeds the 512 MiB safety limit")
                    out.write(chunk)

                    now = monotonic_fn()
                    samples.append((now, total))
                    while len(samples) > 2 and (now - samples[0][0]) > _SPEED_WINDOW_SECONDS:
                        samples.popleft()
                    window_dt = now - samples[0][0]
                    elapsed = now - start_ts
                    speed: float | None = None
                    eta: float | None = None
                    if window_dt >= 0.2:
                        speed = max(0.0, (total - samples[0][1]) / window_dt)
                    elif elapsed >= 0.2:
                        speed = max(0.0, total / elapsed)
                    if speed is not None and speed > 1.0 and declared_total is not None and declared_total > total:
                        eta = (declared_total - total) / speed

                    is_stalled = (
                        elapsed >= stall_warning_seconds
                        and speed is not None
                        and speed < stall_speed_bps
                    )
                    if speed is not None and speed < fallback_speed_bps:
                        if low_speed_since is None:
                            low_speed_since = now
                    else:
                        low_speed_since = None

                    if (
                        can_fallback
                        and low_speed_since is not None
                        and (now - low_speed_since) >= stall_fallback_seconds
                    ):
                        _emit(host=host, speed=speed, eta=eta, stalled=True, force=True)
                        raise JavaDownloadStalled(
                            f"Download from {host or mirror_id or 'mirror'} stalled at {int(speed or 0) // 1024} KB/s"
                        )

                    _emit(
                        host=host,
                        speed=speed,
                        eta=eta,
                        stalled=is_stalled,
                        force=(is_stalled != was_stalled),
                    )
                    was_stalled = is_stalled

                _emit(host=host, speed=None, eta=0.0, stalled=False, force=True)
            finally:
                if active_stream_hook is not None:
                    active_stream_hook(None)
    except JavaInstallCancelled:
        raise
    except Exception:
        if cancel_event is not None and cancel_event.is_set():
            raise JavaInstallCancelled("Java installation was cancelled") from None
        raise

    if total < 1024:
        raise RuntimeError("Downloaded JDK archive is unexpectedly empty or truncated")
    if declared_total is not None and total < declared_total:
        raise RuntimeError(
            f"Downloaded JDK archive was truncated ({total} of {declared_total} bytes received)"
        )


def _safe_relative_member_path(extract_root: Path, raw_name: str) -> Path | None:
    normalized = raw_name.replace("\\", "/").lstrip("/")
    if not normalized or normalized == ".":
        return None
    if ":" in normalized.split("/", 1)[0]:
        raise RuntimeError(f"Unsafe drive path in JDK archive: {raw_name!r}")
    parts = Path(normalized).parts
    if any(part in {"..", ""} for part in parts):
        raise RuntimeError(f"Unsafe parent traversal in JDK archive: {raw_name!r}")
    resolved_root = extract_root.resolve()
    dest = (resolved_root / Path(*parts)).resolve()
    if dest != resolved_root and resolved_root not in dest.parents:
        raise RuntimeError(f"Archive entry escapes target root: {raw_name!r}")
    return dest


def _safe_extract_zip(
    archive_path: Path,
    extract_root: Path,
    *,
    progress_cb: Callable[[JavaInstallProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    mirror_id: JavaMirrorId | None = None,
    source_host: str | None = None,
    fallback_used: bool = False,
    attempt: int = 1,
    total_attempts: int = 1,
) -> None:
    extract_root.mkdir(parents=True, exist_ok=True)
    resolved_root = extract_root.resolve()
    total_bytes = 0
    entries = 0
    last_emit = 0.0
    deferred_symlinks: list[tuple[str, Path]] = []
    with zipfile.ZipFile(archive_path, "r") as zf:
        infos = zf.infolist()
        total_entries = len(infos)
        if total_entries > _MAX_EXTRACTED_ENTRIES:
            raise RuntimeError("JDK archive contains too many entries")
        if progress_cb is not None:
            progress_cb(
                JavaInstallProgress(
                    stage="extracting",
                    mirror_id=mirror_id,
                    source_host=source_host,
                    fallback_used=fallback_used,
                    attempt=attempt,
                    total_attempts=total_attempts,
                    extracted_entries=0,
                    total_entries=total_entries,
                )
            )
            last_emit = time.monotonic()

        for info in infos:
            _check_cancelled(cancel_event)
            entries += 1
            if entries > _MAX_EXTRACTED_ENTRIES:
                raise RuntimeError("JDK archive contains too many entries")
            if info.filename.replace("\\", "/").strip("/") == "":
                continue
            dest = _safe_relative_member_path(resolved_root, info.filename)
            if dest is None:
                continue
            unix_mode = (info.external_attr >> 16) & 0xFFFF
            if unix_mode and stat.S_ISLNK(unix_mode):
                link_bytes = zf.read(info)
                if len(link_bytes) > 4096:
                    raise RuntimeError("Symlink target in JDK zip archive is too long")
                link_target = link_bytes.decode("utf-8")
                if os.path.isabs(link_target) or link_target.startswith(("/", "\\")):
                    raise RuntimeError(f"Unsafe absolute symlink in JDK archive: {link_target!r}")
                target_resolved = (dest.parent / link_target).resolve()
                if target_resolved != resolved_root and resolved_root not in target_resolved.parents:
                    raise RuntimeError(f"Symlink escapes JDK extraction directory: {link_target!r}")
                deferred_symlinks.append((link_target, dest))
                continue
            if info.is_dir() or info.filename.endswith(("/", "\\")):
                dest.mkdir(parents=True, exist_ok=True)
            else:
                total_bytes += info.file_size
                if total_bytes > _MAX_EXTRACTED_BYTES:
                    raise RuntimeError("Extracted JDK archive exceeds the 1.5 GiB size limit")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, dest.open("wb") as out:
                    copied = 0
                    while True:
                        _check_cancelled(cancel_event)
                        buf = src.read(_DOWNLOAD_CHUNK_BYTES)
                        if not buf:
                            break
                        copied += len(buf)
                        if copied > info.file_size + 1024 or total_bytes > _MAX_EXTRACTED_BYTES:
                            raise RuntimeError("JDK zip entry exceeded declared uncompressed size")
                        out.write(buf)
                if os.name != "nt":
                    if unix_mode & 0o111 or dest.parent.name == "bin" or dest.name == "jspawnhelper":
                        dest.chmod(0o755)
            if progress_cb is not None:
                now = time.monotonic()
                if entries == total_entries or (now - last_emit) >= _PROGRESS_EMIT_INTERVAL_SECONDS:
                    last_emit = now
                    progress_cb(
                        JavaInstallProgress(
                            stage="extracting",
                            mirror_id=mirror_id,
                            source_host=source_host,
                            fallback_used=fallback_used,
                            attempt=attempt,
                            total_attempts=total_attempts,
                            extracted_entries=entries,
                            total_entries=total_entries,
                        )
                    )

    for link_target, dest in deferred_symlinks:
        _check_cancelled(cancel_event)
        target_resolved = (dest.parent / link_target).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            if target_resolved.is_file():
                shutil.copyfile(target_resolved, dest)
            elif target_resolved.is_dir():
                shutil.copytree(target_resolved, dest)
        else:
            os.symlink(link_target, dest)


def _safe_extract_tar_gz(
    archive_path: Path,
    extract_root: Path,
    *,
    progress_cb: Callable[[JavaInstallProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    mirror_id: JavaMirrorId | None = None,
    source_host: str | None = None,
    fallback_used: bool = False,
    attempt: int = 1,
    total_attempts: int = 1,
) -> None:
    extract_root.mkdir(parents=True, exist_ok=True)
    resolved_root = extract_root.resolve()
    total_bytes = 0
    entries = 0
    last_emit = 0.0
    deferred_links: list[tuple[tarfile.TarInfo, Path]] = []
    if progress_cb is not None:
        progress_cb(
            JavaInstallProgress(
                stage="extracting",
                mirror_id=mirror_id,
                source_host=source_host,
                fallback_used=fallback_used,
                attempt=attempt,
                total_attempts=total_attempts,
                extracted_entries=0,
                total_entries=None,
            )
        )
        last_emit = time.monotonic()

    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf:
            _check_cancelled(cancel_event)
            entries += 1
            if entries > _MAX_EXTRACTED_ENTRIES:
                raise RuntimeError("JDK archive contains too many entries")
            if member.name.strip("/") in {"", "."}:
                continue
            dest = _safe_relative_member_path(resolved_root, member.name)
            if dest is None:
                continue
            if member.ischr() or member.isblk() or member.isfifo() or member.isdev():
                raise RuntimeError(f"Unsupported special device file in JDK archive: {member.name!r}")
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
            elif member.isreg():
                if member.size < 0:
                    raise RuntimeError("Invalid negative member size in JDK archive")
                total_bytes += member.size
                if total_bytes > _MAX_EXTRACTED_BYTES:
                    raise RuntimeError("Extracted JDK archive exceeds the 1.5 GiB size limit")
                dest.parent.mkdir(parents=True, exist_ok=True)
                extracted_stream = tf.extractfile(member)
                if extracted_stream is None:
                    raise RuntimeError(f"Unable to read regular member from JDK archive: {member.name!r}")
                with extracted_stream as src, dest.open("wb") as out:
                    while True:
                        _check_cancelled(cancel_event)
                        buf = src.read(_DOWNLOAD_CHUNK_BYTES)
                        if not buf:
                            break
                        out.write(buf)
                if os.name != "nt":
                    exec_bit = bool(member.mode & 0o111) or dest.parent.name == "bin" or dest.name == "jspawnhelper"
                    dest.chmod(0o755 if exec_bit else 0o644)
            elif member.issym() or member.islnk():
                deferred_links.append((member, dest))
            else:
                raise RuntimeError(f"Unsupported tar member type in JDK archive: {member.name!r}")
            if progress_cb is not None:
                now = time.monotonic()
                if (now - last_emit) >= _PROGRESS_EMIT_INTERVAL_SECONDS:
                    last_emit = now
                    progress_cb(
                        JavaInstallProgress(
                            stage="extracting",
                            mirror_id=mirror_id,
                            source_host=source_host,
                            fallback_used=fallback_used,
                            attempt=attempt,
                            total_attempts=total_attempts,
                            extracted_entries=entries,
                            total_entries=None,
                        )
                    )

    for member, dest in deferred_links:
        _check_cancelled(cancel_event)
        linkname = member.linkname
        if not linkname:
            raise RuntimeError(f"Empty link target in JDK archive: {member.name!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if member.issym():
            if os.path.isabs(linkname) or linkname.startswith(("/", "\\")):
                raise RuntimeError(f"Unsafe absolute symlink in JDK archive: {linkname!r}")
            target_resolved = (dest.parent / linkname).resolve()
            if target_resolved != resolved_root and resolved_root not in target_resolved.parents:
                raise RuntimeError(f"Symlink escapes JDK extraction directory: {linkname!r}")
            if os.name == "nt":
                if target_resolved.is_file():
                    shutil.copyfile(target_resolved, dest)
                elif target_resolved.is_dir():
                    shutil.copytree(target_resolved, dest)
            else:
                os.symlink(linkname, dest)
        else:
            target_dest = _safe_relative_member_path(resolved_root, linkname)
            if target_dest is None or not target_dest.is_file():
                raise RuntimeError(f"Invalid hardlink target in JDK archive: {linkname!r}")
            shutil.copyfile(target_dest, dest)

    if progress_cb is not None:
        progress_cb(
            JavaInstallProgress(
                stage="extracting",
                mirror_id=mirror_id,
                source_host=source_host,
                fallback_used=fallback_used,
                attempt=attempt,
                total_attempts=total_attempts,
                extracted_entries=entries,
                total_entries=entries,
            )
        )


def _extract_jdk_archive(
    archive_path: Path,
    extract_root: Path,
    *,
    progress_cb: Callable[[JavaInstallProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    mirror_id: JavaMirrorId | None = None,
    source_host: str | None = None,
    fallback_used: bool = False,
    attempt: int = 1,
    total_attempts: int = 1,
) -> None:
    with archive_path.open("rb") as handle:
        header = handle.read(4)
    kwargs = {
        "progress_cb": progress_cb,
        "cancel_event": cancel_event,
        "mirror_id": mirror_id,
        "source_host": source_host,
        "fallback_used": fallback_used,
        "attempt": attempt,
        "total_attempts": total_attempts,
    }
    if header.startswith(b"PK\x03\x04"):
        _safe_extract_zip(archive_path, extract_root, **kwargs)
    elif header.startswith(b"\x1f\x8b"):
        _safe_extract_tar_gz(archive_path, extract_root, **kwargs)
    elif archive_path.name.lower().endswith(".zip"):
        _safe_extract_zip(archive_path, extract_root, **kwargs)
    else:
        _safe_extract_tar_gz(archive_path, extract_root, **kwargs)


def _locate_extracted_java_home(extract_root: Path) -> Path:
    candidates: list[Path] = [extract_root]
    children = sorted(p for p in extract_root.iterdir() if p.is_dir() and not p.is_symlink())
    for child in children:
        candidates.append(child / "Contents" / "Home")
        candidates.append(child)
    exe_name = _java_exe_name()
    javac_name = _javac_exe_name()
    for cand in candidates:
        if (cand / "bin" / exe_name).is_file() and (cand / "bin" / javac_name).is_file() and (cand / "release").is_file():
            return cand
    raise RuntimeError("Extracted archive did not contain a complete JDK directory (bin/java, bin/javac, release)")


def _verify_extracted_jdk(java_home: Path, expected_major: int) -> None:
    exe_path = java_home / "bin" / _java_exe_name()
    javac_path = java_home / "bin" / _javac_exe_name()
    if not exe_path.is_file() or not javac_path.is_file():
        raise RuntimeError("Installed JDK binary is missing java or javac")
    if os.name != "nt":
        for bin_entry in (java_home / "bin").iterdir():
            if bin_entry.is_file() and not bin_entry.is_symlink():
                bin_entry.chmod(0o755)
        helper = java_home / "lib" / "jspawnhelper"
        if helper.is_file() and not helper.is_symlink():
            helper.chmod(0o755)
    major = read_java_release_major(java_home)
    if major != int(expected_major):
        raise RuntimeError(f"Extracted JDK major version ({major}) did not match expected Java {expected_major}")
    _probe_java_executable_version(java_home, expected_major=expected_major)


def _replace_directory_with_retry(src: Path, dst: Path) -> None:
    attempts = 8 if os.name == "nt" else 1
    delay = 0.15
    for idx in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if idx + 1 >= attempts:
                raise
            time.sleep(delay)
            delay = min(0.5, delay * 1.35)


def _cleanup_stale_staging_dirs(jdks_root: Path) -> None:
    try:
        for entry in jdks_root.iterdir():
            if entry.is_dir() and not entry.is_symlink() and entry.name.startswith(".jdk-") and "-stage-" in entry.name:
                shutil.rmtree(entry, ignore_errors=True)
    except OSError:
        pass


def _prepend_env_path(environ: MutableMapping[str, str], bin_dir: Path) -> None:
    bin_str = str(bin_dir)
    existing = environ.get("PATH", "")
    parts = [p for p in existing.split(os.pathsep) if p]
    norm_target = os.path.normcase(os.path.normpath(bin_str))
    filtered = [p for p in parts if os.path.normcase(os.path.normpath(p)) != norm_target]
    environ["PATH"] = os.pathsep.join([bin_str, *filtered])


def _configure_windows_user_env(install_dir: Path) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        import winreg

        bin_str = str(install_dir / "bin")
        norm_bin = os.path.normcase(os.path.normpath(bin_str))
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            "Environment",
            0,
            winreg.KEY_READ | winreg.KEY_WRITE,
        ) as key:
            winreg.SetValueEx(key, "JAVA_HOME", 0, winreg.REG_SZ, str(install_dir))
            try:
                current_path, reg_type = winreg.QueryValueEx(key, "Path")
                if not isinstance(current_path, str):
                    current_path = ""
                if reg_type not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                    reg_type = winreg.REG_EXPAND_SZ
            except FileNotFoundError:
                current_path = ""
                reg_type = winreg.REG_EXPAND_SZ
            entries = [item for item in current_path.split(";") if item.strip()]
            if not any(os.path.normcase(os.path.normpath(item)) == norm_bin for item in entries):
                new_path = ";".join([bin_str, *entries])
                winreg.SetValueEx(key, "Path", 0, reg_type, new_path)

        HWND_BROADCAST = 0xFFFF
        WM_SETTINGCHANGE = 0x001A
        SMTO_ABORTIFHUNG = 0x0002
        result = ctypes.c_ulong(0)
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST,
            WM_SETTINGCHANGE,
            0,
            "Environment",
            SMTO_ABORTIFHUNG,
            3000,
            ctypes.byref(result),
        )
        return True
    except OSError:
        return False


def _shell_double_quote_escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )


def _configure_posix_user_env(install_dir: Path, *, home_dir: Path) -> bool:
    if os.name == "nt":
        return False
    configured = False
    jdks_root = home_dir / ".jdks"
    resolved_jdks = jdks_root.resolve()
    local_bin = home_dir / ".local" / "bin"
    if not local_bin.is_symlink():
        local_bin.mkdir(parents=True, exist_ok=True)
        for tool in _JDK_BIN_TOOLS:
            target_bin = install_dir / "bin" / tool
            if not target_bin.is_file():
                continue
            link_path = local_bin / tool
            can_replace = False
            if link_path.is_symlink():
                try:
                    existing_target = (link_path.parent / os.readlink(link_path)).resolve()
                    if existing_target == resolved_jdks or resolved_jdks in existing_target.parents or not link_path.exists():
                        can_replace = True
                except OSError:
                    can_replace = False
            elif not link_path.exists():
                can_replace = True
            if can_replace:
                tmp_link = local_bin / f".{tool}.modport-{uuid4().hex}"
                try:
                    os.symlink(str(target_bin), tmp_link)
                    os.replace(tmp_link, link_path)
                    configured = True
                except OSError:
                    try:
                        tmp_link.unlink(missing_ok=True)
                    except OSError:
                        pass

    escaped_home = _shell_double_quote_escape(str(install_dir))
    env_script = (
        "# Managed by ModPort user-level JDK installer\n"
        f'export JAVA_HOME="{escaped_home}"\n'
        'case ":$PATH:" in\n'
        '  *":$JAVA_HOME/bin:"*) ;;\n'
        '  *) export PATH="$JAVA_HOME/bin:$PATH" ;;\n'
        "esac\n"
    )
    env_sh_path = jdks_root / "env.sh"
    if not env_sh_path.is_symlink():
        atomic_write(env_sh_path, env_script.encode("utf-8"))
        configured = True

    snippet = (
        f"\n{_POSIX_PROFILE_BEGIN}\n"
        '[ -f "$HOME/.jdks/env.sh" ] && . "$HOME/.jdks/env.sh"\n'
        f"{_POSIX_PROFILE_END}\n"
    )
    profile_targets = [home_dir / ".profile"]
    for optional_rc in (home_dir / ".bashrc", home_dir / ".zshrc"):
        if optional_rc.is_file() and not optional_rc.is_symlink():
            profile_targets.append(optional_rc)

    for rc_path in profile_targets:
        if rc_path.is_symlink():
            continue
        try:
            existing_text = rc_path.read_text(encoding="utf-8", errors="replace") if rc_path.is_file() else ""
            if _POSIX_PROFILE_BEGIN not in existing_text:
                updated = existing_text.rstrip("\n") + snippet if existing_text.strip() else snippet.lstrip("\n")
                atomic_write(rc_path, updated.encode("utf-8"))
        except OSError:
            continue
    return configured


def _ensure_safe_jdks_root(base_parent: Path, leaf_parts: tuple[str, ...]) -> Path:
    if base_parent.is_symlink():
        raise ValueError(f"Installation parent directory must not be a symbolic link: {base_parent}")
    base_parent.mkdir(parents=True, exist_ok=True)
    assert_no_reparse(base_parent)
    cur = base_parent
    for part in leaf_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Installation target directory must not be a symbolic link: {cur}")
        make_private_directory(cur)
    return cur


def install_java_runtime(
    data_root: Path,
    *,
    scope: JavaInstallScope = "modport",
    feature_version: int = DEFAULT_JAVA_FEATURE_VERSION,
    managed_only: bool = False,
    mirror: JavaMirrorPreference = "auto",
    locale: str = "en",
    home_dir: Path | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    include_system_dirs: bool = True,
    environ: MutableMapping[str, str] | None = None,
    opener: Callable[..., Any] | None = None,
    update_os_user_env: bool = True,
    verify_runner: Callable[[Path, int], None] | None = None,
    progress_cb: Callable[[JavaInstallProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    lock_blocking: bool = True,
    active_stream_hook: Callable[[Callable[[], None] | None], None] | None = None,
    stall_warning_seconds: float = _STALL_WARNING_AFTER_SECONDS,
    stall_fallback_seconds: float = _STALL_FALLBACK_AFTER_SECONDS,
    stall_speed_bps: float = _STALL_SPEED_THRESHOLD_BPS,
    fallback_speed_bps: float = _STALL_FALLBACK_SPEED_THRESHOLD_BPS,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> JavaInstallResult:
    """Reuse only the requested JDK major, or install it alongside other versions."""
    if scope not in ("modport", "global"):
        raise ValueError(f"Unsupported Java install scope: {scope!r}")
    mirror_plan = resolve_mirror_order(mirror, locale=locale)

    eff_env: MutableMapping[str, str] = os.environ if environ is None else environ
    eff_home = Path(home_dir) if home_dir is not None else Path.home()
    root_path = Path(data_root)

    def _emit_stage(
        stage: JavaInstallStage,
        *,
        mirror_id: JavaMirrorId | None = None,
        source_host: str | None = None,
        fallback_used: bool = False,
        attempt: int = 1,
        detail: str | None = None,
    ) -> None:
        if progress_cb is not None:
            progress_cb(
                JavaInstallProgress(
                    stage=stage,
                    mirror_id=mirror_id,
                    source_host=source_host,
                    fallback_used=fallback_used,
                    attempt=attempt,
                    total_attempts=len(mirror_plan),
                    detail=detail,
                )
            )

    _check_cancelled(cancel_event)
    _emit_stage("checking")

    if scope == "modport":
        rel_parts = ("jdks",) if sys.platform == "win32" else ("toolchains", "jdks")
        jdks_root = _ensure_safe_jdks_root(root_path, rel_parts)
    else:
        jdks_root = _ensure_safe_jdks_root(eff_home, (".jdks",))

    with FileLock(jdks_root / ".java-install.lock", blocking=lock_blocking):
        _check_cancelled(cancel_event)
        _cleanup_stale_staging_dirs(jdks_root)

        candidates = list_java_runtimes(
            root_path,
            which_fn=which_fn,
            home_dir=eff_home,
            include_system_dirs=include_system_dirs,
            environ=eff_env,
        )
        existing = next((jdk for jdk in candidates
                         if jdk.major == int(feature_version) and jdk.has_javac
                         and (not managed_only or jdk.java_home.is_relative_to(jdks_root.resolve()))), None)
        if existing is not None:
            return JavaInstallResult(
                runtime=existing,
                reused_existing=True,
                scope=scope,
                configured_user_env=False,
            )

        install_dir = jdks_root / f"temurin-{int(feature_version)}"
        if install_dir.is_symlink():
            raise ValueError(f"JDK target path must not be a symbolic link: {install_dir}")

        adoptium_os, adoptium_arch = resolve_adoptium_platform()
        eff_opener = _default_stream_opener(active_stream_hook=active_stream_hook) if opener is None else opener

        chosen_mirror: JavaMirrorId = mirror_plan[0]
        chosen_host: str | None = None
        used_fallback = False
        attempt_errors: list[str] = []

        staging_dir = Path(tempfile.mkdtemp(prefix=f".jdk-{feature_version}-stage-", dir=jdks_root))
        try:
            archive_path: Path | None = None
            for idx, mirror_id in enumerate(mirror_plan):
                _check_cancelled(cancel_event)
                attempt_no = idx + 1
                is_fallback = idx > 0
                can_fallback = idx + 1 < len(mirror_plan)
                default_host = (
                    "mirrors.tuna.tsinghua.edu.cn" if mirror_id == "tuna" else "api.adoptium.net"
                )
                _emit_stage(
                    "resolving",
                    mirror_id=mirror_id,
                    source_host=default_host,
                    fallback_used=is_fallback,
                    attempt=attempt_no,
                )
                try:
                    download_url, archive_filename = _resolve_mirror_download_url(
                        mirror_id,
                        feature_version,
                        adoptium_os,
                        adoptium_arch,
                        opener=eff_opener,
                    )
                    if active_stream_hook is not None:
                        active_stream_hook(None)
                    _check_cancelled(cancel_event)
                    candidate_archive = staging_dir / f"{mirror_id}-{archive_filename}"
                    _download_archive(
                        download_url,
                        candidate_archive,
                        opener=eff_opener,
                        progress_cb=progress_cb,
                        cancel_event=cancel_event,
                        active_stream_hook=active_stream_hook,
                        mirror_id=mirror_id,
                        fallback_used=is_fallback,
                        attempt=attempt_no,
                        total_attempts=len(mirror_plan),
                        can_fallback=can_fallback,
                        stall_warning_seconds=stall_warning_seconds,
                        stall_fallback_seconds=stall_fallback_seconds,
                        stall_speed_bps=stall_speed_bps,
                        fallback_speed_bps=fallback_speed_bps,
                        monotonic_fn=monotonic_fn,
                    )
                    archive_path = candidate_archive
                    chosen_mirror = mirror_id
                    chosen_host = _url_host(download_url) or default_host
                    used_fallback = is_fallback
                    break
                except JavaInstallCancelled:
                    raise
                except Exception as exc:
                    if cancel_event is not None and cancel_event.is_set():
                        raise JavaInstallCancelled("Java installation was cancelled") from None
                    try:
                        for partial in staging_dir.glob(f"{mirror_id}-*"):
                            if partial.is_file():
                                partial.unlink(missing_ok=True)
                    except OSError:
                        pass
                    attempt_errors.append(f"{mirror_id}: {exc}")
                    if not can_fallback:
                        if len(attempt_errors) > 1:
                            raise RuntimeError("; ".join(attempt_errors)) from exc
                        raise

            if archive_path is None:
                raise RuntimeError("; ".join(attempt_errors) or "Failed to download JDK archive")

            _check_cancelled(cancel_event)
            extract_root = staging_dir / "extracted"
            _extract_jdk_archive(
                archive_path,
                extract_root,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                mirror_id=chosen_mirror,
                source_host=chosen_host,
                fallback_used=used_fallback,
                attempt=mirror_plan.index(chosen_mirror) + 1,
                total_attempts=len(mirror_plan),
            )
            _check_cancelled(cancel_event)
            extracted_home = _locate_extracted_java_home(extract_root)

            _emit_stage(
                "verifying",
                mirror_id=chosen_mirror,
                source_host=chosen_host,
                fallback_used=used_fallback,
                attempt=mirror_plan.index(chosen_mirror) + 1,
            )
            if verify_runner is not None:
                verify_runner(extracted_home, int(feature_version))
            else:
                _verify_extracted_jdk(extracted_home, int(feature_version))

            _check_cancelled(cancel_event)
            _emit_stage(
                "configuring",
                mirror_id=chosen_mirror,
                source_host=chosen_host,
                fallback_used=used_fallback,
                attempt=mirror_plan.index(chosen_mirror) + 1,
            )

            backup_dir: Path | None = None
            if install_dir.exists():
                assert_no_reparse(install_dir)
                backup_dir = jdks_root / f".temurin-{int(feature_version)}.old-{uuid4().hex}"
                _replace_directory_with_retry(install_dir, backup_dir)
            try:
                _replace_directory_with_retry(extracted_home, install_dir)
            except BaseException:
                if backup_dir is not None and backup_dir.exists() and not install_dir.exists():
                    try:
                        _replace_directory_with_retry(backup_dir, install_dir)
                    except OSError:
                        pass
                raise
            finally:
                if backup_dir is not None and backup_dir.exists():
                    shutil.rmtree(backup_dir, ignore_errors=True)
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

        configured_env = False
        if scope == "global":
            eff_env["JAVA_HOME"] = str(install_dir)
            _prepend_env_path(eff_env, install_dir / "bin")
            if update_os_user_env:
                if sys.platform == "win32":
                    configured_env = _configure_windows_user_env(install_dir)
                else:
                    configured_env = _configure_posix_user_env(install_dir, home_dir=eff_home)
                    if (eff_home / ".local" / "bin").is_dir():
                        _prepend_env_path(eff_env, eff_home / ".local" / "bin")

        source_kind: JavaSourceKind = "modport" if scope == "modport" else "global"
        installed = _inspect_java_home_candidate(install_dir, source_kind)
        if installed is None or installed.major != int(feature_version) or not installed.has_javac:
            raise RuntimeError("Installed JDK could not be verified at destination path")
        return JavaInstallResult(
            runtime=installed,
            reused_existing=False,
            scope=scope,
            configured_user_env=configured_env,
            mirror_id=chosen_mirror,
            fallback_used=used_fallback,
        )
