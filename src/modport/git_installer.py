"""Cross-platform Git runtime discovery, custom Git binding, and portable Git installer."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
import http.client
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

from .java_installer import (
    _HrefCollector,
    _default_stream_opener,
    _extract_content_length,
    _natural_version_key,
    _prepend_env_path,
    _replace_directory_with_retry,
    _shell_double_quote_escape,
    _subprocess_creationflags,
    _url_host,
    _validate_https_download_url,
)
from .platform_files import FileLock, assert_no_reparse, atomic_write, make_private_directory

GitInstallScope = Literal["modport", "global"]
GitSourceKind = Literal["custom", "modport", "global", "system"]
GitMirrorPreference = Literal["auto", "npmmirror", "huaweicloud", "github"]
GitMirrorId = Literal["npmmirror", "huaweicloud", "github"]
GitInstallStage = Literal[
    "checking",
    "resolving",
    "downloading",
    "extracting",
    "verifying",
    "configuring",
]

NPMMIRROR_GIT_WINDOWS_BASE_URL = "https://registry.npmmirror.com/-/binary/git-for-windows/"
HUAWEICLOUD_GIT_WINDOWS_BASE_URL = "https://repo.huaweicloud.com/git-for-windows/"
GITHUB_GIT_WINDOWS_LATEST_URL = "https://github.com/git-for-windows/git/releases/latest"
GITHUB_DUGITE_LATEST_URL = "https://github.com/desktop/dugite-native/releases/latest"
GIT_OFFICIAL_DOWNLOAD_PAGE_URL = "https://git-scm.com/downloads"

_MAX_METADATA_BYTES = 2 * 1024 * 1024
_MAX_CONFIG_BYTES = 8192
_MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 768 * 1024 * 1024
_MAX_EXTRACTED_ENTRIES = 25000
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_METADATA_TIMEOUT_SECONDS = 15.0
_DOWNLOAD_READ_TIMEOUT_SECONDS = 20.0
_STALL_WARNING_AFTER_SECONDS = 15.0
_STALL_SPEED_THRESHOLD_BPS = 50.0 * 1024.0
_STALL_FALLBACK_AFTER_SECONDS = 25.0
_STALL_FALLBACK_SPEED_THRESHOLD_BPS = 40.0 * 1024.0
_SPEED_WINDOW_SECONDS = 10.0
_PROGRESS_EMIT_INTERVAL_SECONDS = 0.12

_POSIX_PROFILE_BEGIN = "# >>> modport-git >>>"
_POSIX_PROFILE_END = "# <<< modport-git <<<"
_STDLIB_WHICH = shutil.which
_WINDOWS_TAG_RE = re.compile(r"^v(\d+\.\d+\.\d+)\.windows\.(\d+)/?$")
_GIT_VERSION_RE = re.compile(r"git\s+version\s+([0-9]+(?:\.[0-9]+)+)", re.IGNORECASE)


class GitInstallCancelled(RuntimeError):
    """Raised when an in-progress Git installation is cancelled by the user or shutdown."""


class GitDownloadStalled(RuntimeError):
    """Raised when a mirror download stalls below minimum usable throughput."""


@dataclass(frozen=True)
class DiscoveredGit:
    """A validated local Git installation."""

    git_home: Path
    git_executable: Path
    version: str | None
    source: GitSourceKind

    def display_detail(self, *, modport_tag: str = "ModPort", custom_tag: str = "Custom") -> str:
        base = str(self.git_executable)
        ver_part = f" · Git {self.version}" if self.version else ""
        if self.source == "custom":
            return f"{base}{ver_part} ({custom_tag})"
        if self.source == "modport":
            return f"{base}{ver_part} ({modport_tag})"
        return f"{base}{ver_part}"


@dataclass(frozen=True)
class GitInstallProgress:
    """Structured progress snapshot emitted during automatic Git installation."""

    stage: GitInstallStage
    mirror_id: GitMirrorId | None = None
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
class GitInstallResult:
    """Outcome of a Git runtime installation or existing-installation reuse."""

    runtime: DiscoveredGit
    reused_existing: bool
    scope: GitInstallScope
    configured_user_env: bool = False
    mirror_id: GitMirrorId | None = None
    fallback_used: bool = False


def _git_exe_name(*, is_windows: bool | None = None) -> str:
    win = (os.name == "nt") if is_windows is None else is_windows
    return "git.exe" if win else "git"


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise GitInstallCancelled("Git installation was cancelled")


def _parse_git_version_output(text: str) -> str | None:
    match = _GIT_VERSION_RE.search(text or "")
    return match.group(1) if match else None


def _macos_clt_git_present(environ: Mapping[str, str] | None = None) -> bool:
    """Check whether Apple Xcode or Command Line Tools actually provide Git behind /usr/bin/git."""
    eff_env = os.environ if environ is None else environ
    dev_dir = eff_env.get("DEVELOPER_DIR", "").strip()
    if dev_dir and (Path(dev_dir) / "usr" / "bin" / "git").is_file():
        return True
    for real_git in (
        Path("/Library/Developer/CommandLineTools/usr/bin/git"),
        Path("/Applications/Xcode.app/Contents/Developer/usr/bin/git"),
    ):
        if real_git.is_file():
            return True
    return False


def _is_usable_git_file(path: Path, *, is_windows: bool) -> bool:
    try:
        if not path.is_file():
            return False
        if not is_windows and os.name != "nt" and not os.access(path, os.X_OK):
            return False
        return True
    except OSError:
        return False


def _normalize_git_home_and_exe(
    exe_path: Path,
    *,
    is_windows: bool,
) -> tuple[Path, Path]:
    resolved_exe = exe_path.resolve()
    parent_name = resolved_exe.parent.name.lower()
    if is_windows:
        if parent_name == "bin":
            gp_name = resolved_exe.parent.parent.name.lower()
            if gp_name in {"mingw64", "mingw32", "clangarm64", "usr"}:
                root_cand = resolved_exe.parent.parent.parent
                cmd_git = root_cand / "cmd" / "git.exe"
                if _is_usable_git_file(cmd_git, is_windows=True):
                    return root_cand.resolve(), cmd_git.resolve()
                return root_cand.resolve(), resolved_exe
            return resolved_exe.parent.parent.resolve(), resolved_exe
        if parent_name == "cmd":
            return resolved_exe.parent.parent.resolve(), resolved_exe
        return resolved_exe.parent.resolve(), resolved_exe

    if parent_name in {"bin", "cmd"}:
        return resolved_exe.parent.parent.resolve(), resolved_exe
    return resolved_exe.parent.resolve(), resolved_exe


def _inspect_git_home_candidate(
    candidate: Path,
    source: GitSourceKind,
    *,
    is_windows: bool | None = None,
    environ: Mapping[str, str] | None = None,
    version_hint: str | None = None,
) -> DiscoveredGit | None:
    win = (os.name == "nt") if is_windows is None else is_windows
    exe_name = _git_exe_name(is_windows=win)
    try:
        if not candidate.exists():
            return None
    except OSError:
        return None

    exe_candidates: list[Path] = []
    try:
        if candidate.is_file():
            if candidate.name.lower() == exe_name:
                exe_candidates.append(candidate)
        elif candidate.is_dir():
            if win:
                exe_candidates.extend(
                    (
                        candidate / "cmd" / exe_name,
                        candidate / "bin" / exe_name,
                        candidate / "mingw64" / "bin" / exe_name,
                        candidate / "clangarm64" / "bin" / exe_name,
                        candidate / "mingw32" / "bin" / exe_name,
                        candidate / exe_name,
                    )
                )
            else:
                exe_candidates.extend(
                    (
                        candidate / "bin" / exe_name,
                        candidate / exe_name,
                    )
                )
    except OSError:
        return None

    for raw_exe in exe_candidates:
        if not _is_usable_git_file(raw_exe, is_windows=win):
            continue
        try:
            resolved_exe = raw_exe.resolve()
        except OSError:
            continue
        if not _is_usable_git_file(resolved_exe, is_windows=win):
            continue
        if not win and sys.platform == "darwin":
            if raw_exe == Path("/usr/bin/git") or resolved_exe == Path("/usr/bin/git"):
                if not _macos_clt_git_present(environ):
                    continue
        try:
            git_home, final_exe = _normalize_git_home_and_exe(resolved_exe, is_windows=win)
        except OSError:
            continue
        return DiscoveredGit(
            git_home=git_home,
            git_executable=final_exe,
            version=version_hint,
            source=source,
        )
    return None


def _candidate_rank(item: DiscoveredGit) -> tuple[int, int]:
    source_score = {"custom": 4, "modport": 3, "global": 2, "system": 1}.get(item.source, 0)
    cmd_pref = 1 if item.git_executable.parent.name.lower() in {"cmd", "bin"} else 0
    return (source_score, cmd_pref)


def _iter_children_dirs(parent: Path) -> list[Path]:
    try:
        if not parent.is_dir() or parent.is_symlink():
            return []
        return sorted((p for p in parent.iterdir() if p.is_dir()), reverse=True)
    except OSError:
        return []


def _windows_registry_git_roots() -> list[Path]:
    if sys.platform != "win32":
        return []
    roots: list[Path] = []
    try:
        import winreg
    except ImportError:
        return roots

    access_flags = [winreg.KEY_READ]
    for wow in ("KEY_WOW64_64KEY", "KEY_WOW64_32KEY"):
        flag = getattr(winreg, wow, 0)
        if flag:
            access_flags.append(winreg.KEY_READ | flag)

    key_specs = (
        (r"SOFTWARE\GitForWindows", ("InstallPath",)),
        (
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Git_is1",
            ("InstallLocation", "Inno Setup: App Path"),
        ),
    )
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for subkey, value_names in key_specs:
            for access in access_flags:
                try:
                    with winreg.OpenKey(hive, subkey, 0, access) as key:
                        for value_name in value_names:
                            try:
                                raw_val, _ = winreg.QueryValueEx(key, value_name)
                            except OSError:
                                continue
                            if isinstance(raw_val, str) and raw_val.strip():
                                cleaned = raw_val.strip().strip('"')
                                candidate = Path(cleaned)
                                if candidate not in roots:
                                    roots.append(candidate)
                except OSError:
                    continue
    return roots


def _system_git_roots(
    environ: Mapping[str, str],
    eff_home: Path,
    *,
    sys_platform: str | None = None,
) -> list[Path]:
    plat = sys.platform if sys_platform is None else sys_platform
    roots: list[Path] = []
    if plat == "win32":
        roots.extend(_windows_registry_git_roots())
        for env_key in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
            val = environ.get(env_key, "").strip()
            if val:
                base = Path(val)
                roots.append(base / "Git")
                vs_base = base / "Microsoft Visual Studio"
                for year_dir in _iter_children_dirs(vs_base):
                    for edition_dir in _iter_children_dirs(year_dir):
                        roots.append(
                            edition_dir
                            / "Common7"
                            / "IDE"
                            / "CommonExtensions"
                            / "Microsoft"
                            / "TeamFoundation"
                            / "Team Explorer"
                            / "Git"
                        )
        local_app = environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            la = Path(local_app)
            roots.append(la / "Programs" / "Git")
            roots.append(la / "Microsoft" / "WinGet" / "Links")
            winget_pkgs = la / "Microsoft" / "WinGet" / "Packages"
            for child in _iter_children_dirs(winget_pkgs):
                if child.name.lower().startswith("git."):
                    roots.append(child)
                    roots.extend(_iter_children_dirs(child))
            gh_desktop = la / "GitHubDesktop"
            for app_dir in _iter_children_dirs(gh_desktop):
                if app_dir.name.lower().startswith("app-"):
                    roots.append(app_dir / "resources" / "app" / "git")
            roots.extend(_iter_children_dirs(la / "mise" / "installs" / "git"))

        for drive in ("C:", "D:", "E:", "F:"):
            roots.append(Path(f"{drive}/Git"))
            roots.append(Path(f"{drive}/Program Files/Git"))

        scoop_env = environ.get("SCOOP", "").strip()
        scoop_bases = [eff_home / "scoop", Path("C:/ProgramData/scoop")]
        if scoop_env:
            scoop_bases.insert(0, Path(scoop_env))
        for sb in scoop_bases:
            roots.append(sb / "apps" / "git" / "current")
            roots.append(sb / "apps" / "mingit" / "current")
            roots.append(sb / "shims")

        choco_env = environ.get("ChocolateyInstall", "").strip()
        if choco_env:
            roots.append(Path(choco_env) / "bin")
            roots.append(Path(choco_env) / "lib" / "git.install" / "tools")
        roots.append(Path("C:/ProgramData/chocolatey/lib/git.install/tools"))

        for conda_name in ("miniconda3", "miniforge3", "anaconda3"):
            roots.append(eff_home / conda_name / "Library")
    elif plat == "darwin":
        roots.extend(
            (
                Path("/opt/homebrew"),
                Path("/usr/local"),
                Path("/Library/Developer/CommandLineTools/usr"),
                Path("/Applications/Xcode.app/Contents/Developer/usr"),
                Path("/opt/local"),
                Path("/Applications/GitHub Desktop.app/Contents/Resources/app/git"),
                eff_home / "homebrew",
                eff_home / ".local",
                eff_home / ".nix-profile",
                Path("/nix/var/nix/profiles/default"),
                eff_home / "miniconda3",
                eff_home / "miniforge3",
                eff_home / "anaconda3",
            )
        )
        roots.extend(_iter_children_dirs(eff_home / ".local" / "share" / "mise" / "installs" / "git"))
    else:
        brew_prefix = environ.get("HOMEBREW_PREFIX", "").strip()
        if brew_prefix:
            roots.append(Path(brew_prefix))
        roots.extend(
            (
                Path("/usr"),
                Path("/usr/local"),
                Path("/"),
                Path("/snap"),
                eff_home / ".linuxbrew",
                eff_home / ".local",
                eff_home / ".nix-profile",
                Path("/nix/var/nix/profiles/default"),
                eff_home / "miniconda3",
                eff_home / "miniforge3",
                eff_home / "anaconda3",
            )
        )
        roots.extend(_iter_children_dirs(eff_home / ".local" / "share" / "mise" / "installs" / "git"))
    return roots


def managed_gits_dir(data_root: Path) -> Path:
    """Return the ModPort-owned directory storing private portable Git installations."""
    if sys.platform == "win32":
        return Path(data_root) / "gits"
    return Path(data_root) / "toolchains" / "gits"


def configured_git_config_path(data_root: Path) -> Path:
    """Return the path storing an explicitly selected local Git installation."""
    return Path(data_root) / "toolchains" / "git-config.json"


def _read_configured_git_record(data_root: Path) -> tuple[Path, str | None] | None:
    cfg_path = configured_git_config_path(data_root)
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
        git_home = doc.get("git_home")
        if not isinstance(git_home, str) or not git_home.strip():
            return None
        candidate = Path(git_home.strip())
        if not candidate.is_absolute():
            return None
        version = doc.get("version")
        return candidate, (version.strip() if isinstance(version, str) and version.strip() else None)
    except (OSError, ValueError):
        return None


def read_configured_git_home(data_root: Path) -> Path | None:
    """Read a persisted custom local Git home if present and valid."""
    record = _read_configured_git_record(data_root)
    return record[0] if record is not None else None


def _probe_git_executable_version(git_executable: Path) -> str | None:
    if not git_executable.is_file():
        raise RuntimeError("Git executable is missing")
    clean_env = {
        "PATH": os.environ.get("PATH", ""),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    if sys.platform == "win32":
        for win_key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP"):
            if win_key in os.environ:
                clean_env[win_key] = os.environ[win_key]
    proc = subprocess.run(
        [str(git_executable), "--version"],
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
        raise RuntimeError(f"Git self-check failed (exit {proc.returncode}): {combined.strip()[:240]}")
    version = _parse_git_version_output(combined)
    if version is None:
        raise RuntimeError(f"Unexpected output from git --version: {combined.strip()[:240]}")
    return version


def validate_local_git_directory(
    selected_path: Path | str,
    *,
    verify_runner: Callable[[Path], str | None] | None = None,
) -> DiscoveredGit:
    """Validate a user-selected local Git folder (accepting Git root, cmd/, bin/, or extracted parent)."""
    raw = str(selected_path or "").strip()
    if not raw or any(ord(ch) < 32 for ch in raw):
        raise ValueError("Invalid Git directory path")
    base = Path(raw).expanduser()
    if not base.is_absolute():
        raise ValueError("Git directory path must be absolute")
    if not base.exists():
        raise ValueError("Selected Git path does not exist or is not a directory")

    candidates: list[Path] = [base]
    if base.is_dir():
        if base.name.lower() in {"bin", "cmd"} and base.parent != base:
            candidates.append(base.parent)
            if (
                base.name.lower() == "bin"
                and base.parent.name.lower() in {"mingw64", "mingw32", "clangarm64", "usr"}
                and base.parent.parent != base.parent
            ):
                candidates.append(base.parent.parent)
        try:
            direct_children = [child for child in sorted(base.iterdir()) if child.is_dir()]
        except OSError:
            direct_children = []
        if len(direct_children) == 1:
            candidates.append(direct_children[0])
    elif not base.is_file():
        raise ValueError("Selected Git path does not exist or is not a directory")

    matched: DiscoveredGit | None = None
    for cand in candidates:
        inspected = _inspect_git_home_candidate(cand, "custom")
        if inspected is not None:
            matched = inspected
            break

    if matched is None:
        raise ValueError(
            "Selected folder does not contain a valid Git executable (cmd/git.exe or bin/git); please choose a Git installation folder."
        )

    if verify_runner is not None:
        version = verify_runner(matched.git_executable)
    else:
        version = _probe_git_executable_version(matched.git_executable)

    return DiscoveredGit(
        git_home=matched.git_home,
        git_executable=matched.git_executable,
        version=version,
        source="custom",
    )


def _ensure_safe_gits_root(base_parent: Path, leaf_parts: tuple[str, ...]) -> Path:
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


def configure_local_git_home(
    data_root: Path,
    selected_path: Path | str,
    *,
    verify_runner: Callable[[Path], str | None] | None = None,
) -> DiscoveredGit:
    """Validate and persist a user-selected local Git directory under ``data_root``."""
    validated = validate_local_git_directory(selected_path, verify_runner=verify_runner)
    toolchains_dir = _ensure_safe_gits_root(Path(data_root), ("toolchains",))
    cfg_path = toolchains_dir / "git-config.json"
    if cfg_path.is_symlink():
        raise ValueError(f"Git configuration file must not be a symbolic link: {cfg_path}")
    payload = (
        json.dumps(
            {"git_home": str(validated.git_home), "version": validated.version},
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    atomic_write(cfg_path, payload.encode("utf-8"))
    norm_sel_bin = _norm_path_entry(validated.git_executable.parent)
    with _CUSTOM_GIT_PATH_LOCK:
        os_path_norms = {_norm_path_entry(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p}
        if norm_sel_bin in os_path_norms and norm_sel_bin not in _CUSTOM_GIT_ADDED_PATHS:
            _PREEXISTING_OS_PATH_CUSTOM_BINS.add(norm_sel_bin)
    return validated


_CUSTOM_GIT_PATH_LOCK = threading.Lock()
_CUSTOM_GIT_ADDED_PATHS: set[str] = set()
_CUSTOM_GIT_MOVED_PATHS: dict[str, tuple[str, str | None]] = {}
_PREEXISTING_OS_PATH_CUSTOM_BINS: set[str] = set()
_RECENT_CLEARED_CUSTOM_GIT_BINS: list[str] = []


def _norm_path_entry(raw: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(raw)))


def _inject_custom_git_on_path(environ: MutableMapping[str, str], bin_dir: Path) -> None:
    bin_str = str(bin_dir)
    norm_target = _norm_path_entry(bin_str)
    with _CUSTOM_GIT_PATH_LOCK:
        parts = [p for p in environ.get("PATH", "").split(os.pathsep) if p]
        norm_parts = [_norm_path_entry(p) for p in parts]
        if environ is os.environ:
            if norm_target in _RECENT_CLEARED_CUSTOM_GIT_BINS:
                _RECENT_CLEARED_CUSTOM_GIT_BINS.remove(norm_target)
            if norm_target not in norm_parts:
                _CUSTOM_GIT_ADDED_PATHS.add(norm_target)
            elif (
                norm_target not in _CUSTOM_GIT_ADDED_PATHS
                and norm_target not in _CUSTOM_GIT_MOVED_PATHS
            ):
                idx = norm_parts.index(norm_target)
                if idx > 0:
                    next_norm = norm_parts[idx + 1] if (idx + 1) < len(norm_parts) else None
                    _CUSTOM_GIT_MOVED_PATHS[norm_target] = (parts[idx], next_norm)
        filtered = [p for p in parts if _norm_path_entry(p) != norm_target]
        environ["PATH"] = os.pathsep.join([bin_str, *filtered])


def _prune_inactive_custom_git_from_path(
    environ: MutableMapping[str, str],
    *,
    active_bin_dirs: set[str] | frozenset[str] = frozenset(),
) -> None:
    with _CUSTOM_GIT_PATH_LOCK:
        inactive_added = (
            set(_CUSTOM_GIT_ADDED_PATHS) | set(_RECENT_CLEARED_CUSTOM_GIT_BINS)
        ) - set(active_bin_dirs)
        inactive_moved = (
            {n: info for n, info in _CUSTOM_GIT_MOVED_PATHS.items() if n not in active_bin_dirs}
            if environ is os.environ
            else {}
        )
        if not inactive_added and not inactive_moved:
            return
        parts = [p for p in environ.get("PATH", "").split(os.pathsep) if p]
        new_parts = [p for p in parts if _norm_path_entry(p) not in inactive_added]
        for norm_dir, (orig_entry, next_norm) in inactive_moved.items():
            new_parts = [p for p in new_parts if _norm_path_entry(p) != norm_dir]
            inserted = False
            if next_norm is not None:
                norm_parts = [_norm_path_entry(p) for p in new_parts]
                if next_norm in norm_parts:
                    new_parts.insert(norm_parts.index(next_norm), orig_entry)
                    inserted = True
            if not inserted:
                new_parts.append(orig_entry)
        if new_parts != parts:
            environ["PATH"] = os.pathsep.join(new_parts)
        if environ is os.environ:
            for n in list(_CUSTOM_GIT_ADDED_PATHS):
                if n not in active_bin_dirs:
                    _CUSTOM_GIT_ADDED_PATHS.discard(n)
                    if n not in _RECENT_CLEARED_CUSTOM_GIT_BINS:
                        _RECENT_CLEARED_CUSTOM_GIT_BINS.append(n)
                        if len(_RECENT_CLEARED_CUSTOM_GIT_BINS) > 32:
                            _RECENT_CLEARED_CUSTOM_GIT_BINS.pop(0)
            for n in inactive_moved:
                _CUSTOM_GIT_MOVED_PATHS.pop(n, None)


def _standard_system_git_bin_norms() -> set[str]:
    norms: set[str] = set()
    for sr in _system_git_roots(os.environ, Path.home()):
        for cand in (sr, sr / "bin", sr / "cmd"):
            norms.add(_norm_path_entry(cand))
            try:
                if cand.exists():
                    norms.add(_norm_path_entry(cand.resolve()))
            except OSError:
                pass
    return norms


def clear_configured_git_home(data_root: Path) -> bool:
    """Remove any persisted custom local Git binding."""
    cfg_path = configured_git_config_path(data_root)
    if cfg_path.is_symlink():
        raise ValueError(f"Git configuration file must not be a symbolic link: {cfg_path}")
    prior_record = _read_configured_git_record(data_root)
    removed = False
    try:
        cfg_path.unlink()
        removed = True
    except FileNotFoundError:
        removed = False
    if prior_record is not None:
        prior_home, prior_ver = prior_record
        prior_item = _inspect_git_home_candidate(prior_home, "custom", version_hint=prior_ver)
        if prior_item is not None:
            prior_bin_norm = _norm_path_entry(prior_item.git_executable.parent)
            sys_norms = _standard_system_git_bin_norms()
            with _CUSTOM_GIT_PATH_LOCK:
                if (
                    prior_bin_norm not in _CUSTOM_GIT_MOVED_PATHS
                    and prior_bin_norm not in _PREEXISTING_OS_PATH_CUSTOM_BINS
                    and prior_bin_norm not in sys_norms
                    and prior_bin_norm not in _RECENT_CLEARED_CUSTOM_GIT_BINS
                ):
                    _RECENT_CLEARED_CUSTOM_GIT_BINS.append(prior_bin_norm)
                    if len(_RECENT_CLEARED_CUSTOM_GIT_BINS) > 32:
                        _RECENT_CLEARED_CUSTOM_GIT_BINS.pop(0)
    # Strip any custom Git directory previously injected into process PATH by ModPort.
    list_git_runtimes(data_root)
    return removed


def list_git_runtimes(
    data_root: Path | None = None,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    home_dir: Path | None = None,
    include_system_dirs: bool = True,
    environ: Mapping[str, str] | None = None,
) -> list[DiscoveredGit]:
    """Discover all valid Git installations across custom, ModPort, user-global, PATH, and OS paths."""
    eff_env: Mapping[str, str] = os.environ if environ is None else environ
    eff_home = Path(home_dir) if home_dir is not None else Path.home()
    seen_exes: set[Path] = set()
    discovered: list[DiscoveredGit] = []

    config_data_roots: list[Path] = []
    managed_roots: list[Path] = []

    def _add_root(root_cand: Path) -> None:
        if root_cand not in config_data_roots:
            config_data_roots.append(root_cand)
        for cand_gits in (managed_gits_dir(root_cand), root_cand / "gits", root_cand / "toolchains" / "gits"):
            if cand_gits not in managed_roots:
                managed_roots.append(cand_gits)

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

    custom_homes: list[tuple[Path, str | None]] = []
    custom_resolved_homes: list[Path] = []
    for cdr in config_data_roots:
        record = _read_configured_git_record(cdr)
        if record is not None:
            configured, ver_hint = record
            try:
                resolved_cfg = configured.resolve()
                if resolved_cfg not in custom_resolved_homes:
                    custom_resolved_homes.append(resolved_cfg)
                    custom_homes.append((resolved_cfg, ver_hint))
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
    global_root = (eff_home / ".gits").resolve() if (eff_home / ".gits").exists() else None

    def classify_home(resolved_home: Path, default_source: GitSourceKind) -> GitSourceKind:
        if resolved_home in custom_resolved_homes:
            return "custom"
        for rmr in resolved_managed_roots:
            if resolved_home == rmr or rmr in resolved_home.parents:
                return "modport"
        if global_root is not None and (resolved_home == global_root or global_root in resolved_home.parents):
            return "global"
        return default_source

    def add_candidate(cand: Path, default_source: GitSourceKind, *, version_hint: str | None = None) -> None:
        item = _inspect_git_home_candidate(cand, default_source, environ=eff_env, version_hint=version_hint)
        if item is None:
            return
        actual_source = classify_home(item.git_home, default_source)
        if actual_source != item.source:
            item = DiscoveredGit(
                git_home=item.git_home,
                git_executable=item.git_executable,
                version=item.version,
                source=actual_source,
            )
        if item.git_executable not in seen_exes:
            seen_exes.add(item.git_executable)
            discovered.append(item)

    custom_bin_norms: set[str] = set()
    for ch, ver_hint in custom_homes:
        before_len = len(discovered)
        add_candidate(ch, "custom", version_hint=ver_hint)
        if len(discovered) > before_len:
            custom_bin_norms.add(_norm_path_entry(discovered[-1].git_executable.parent))

    if environ is None or environ is os.environ:
        _prune_inactive_custom_git_from_path(os.environ, active_bin_dirs=custom_bin_norms)

    for mr in managed_roots:
        for child in _iter_children_dirs(mr):
            add_candidate(child, "modport")

    for child in _iter_children_dirs(eff_home / ".gits"):
        add_candidate(child, "global")

    for env_key in ("MODPORT_GIT_BIN", "GIT_INSTALL_ROOT"):
        env_val = eff_env.get(env_key, "").strip()
        if env_val:
            add_candidate(Path(env_val), "system")

    if which_fn is _STDLIB_WHICH and environ is not None and environ is not os.environ:
        with _CUSTOM_GIT_PATH_LOCK:
            stale_norms = (set(_CUSTOM_GIT_ADDED_PATHS) | set(_RECENT_CLEARED_CUSTOM_GIT_BINS)) - custom_bin_norms
        raw_path = eff_env.get("PATH", "")
        if stale_norms:
            clean_parts = [p for p in raw_path.split(os.pathsep) if p and _norm_path_entry(p) not in stale_norms]
            raw_path = os.pathsep.join(clean_parts)
        found_on_path = shutil.which("git", path=raw_path)
    else:
        found_on_path = which_fn("git")
    if found_on_path:
        add_candidate(Path(found_on_path), "system")

    if include_system_dirs:
        for sys_cand in _system_git_roots(eff_env, eff_home):
            add_candidate(sys_cand, "system")

    discovered.sort(key=_candidate_rank, reverse=True)
    return discovered


def discover_git_runtime(
    data_root: Path | None = None,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    home_dir: Path | None = None,
    include_system_dirs: bool = True,
    environ: Mapping[str, str] | None = None,
) -> DiscoveredGit | None:
    """Return the highest-ranked available Git installation, or ``None`` when none is installed."""
    runtimes = list_git_runtimes(
        data_root,
        which_fn=which_fn,
        home_dir=home_dir,
        include_system_dirs=include_system_dirs,
        environ=environ,
    )
    return runtimes[0] if runtimes else None


def ensure_git_on_path(
    data_root: Path | None = None,
    *,
    environ: MutableMapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    home_dir: Path | None = None,
    include_system_dirs: bool = True,
) -> DiscoveredGit | None:
    """Ensure the discovered Git executable directory is on PATH so child processes find it."""
    eff_env: MutableMapping[str, str] = os.environ if environ is None else environ
    discovered = discover_git_runtime(
        data_root,
        which_fn=which_fn,
        home_dir=home_dir,
        include_system_dirs=include_system_dirs,
        environ=None if environ is None else eff_env,
    )
    active_custom_bins = (
        {_norm_path_entry(discovered.git_executable.parent)}
        if (discovered is not None and discovered.source == "custom")
        else set()
    )
    _prune_inactive_custom_git_from_path(eff_env, active_bin_dirs=active_custom_bins)
    if discovered is None:
        return None
    bin_dir = discovered.git_executable.parent
    if discovered.source == "custom":
        _inject_custom_git_on_path(eff_env, bin_dir)
    elif discovered.source in {"modport", "global"}:
        _prepend_env_path(eff_env, bin_dir)
    else:
        current_on_path = shutil.which("git", path=eff_env.get("PATH", ""))
        if not current_on_path:
            _prepend_env_path(eff_env, bin_dir)
    return discovered


def resolve_git_platform(
    *,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> tuple[str, str]:
    """Map Python platform identifiers to ``(git_os, git_arch)`` values."""
    plat = (sys.platform if sys_platform is None else sys_platform).lower()
    if plat == "win32":
        git_os = "windows"
    elif plat == "darwin":
        git_os = "mac"
    elif plat.startswith("linux"):
        git_os = "linux"
    else:
        raise RuntimeError(f"Unsupported operating system for automatic Git installation: {plat}")

    raw_arch = (platform.machine() if machine is None else machine).strip().lower()
    arch_map = {
        "x86_64": "x64",
        "amd64": "x64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }
    git_arch = arch_map.get(raw_arch)
    if git_arch is None:
        raise RuntimeError(f"Unsupported CPU architecture for automatic Git installation: {raw_arch or 'unknown'}")
    return git_os, git_arch


def resolve_git_mirror_order(
    mirror: GitMirrorPreference = "auto",
    *,
    locale: str = "en",
    sys_platform: str | None = None,
) -> list[GitMirrorId]:
    """Resolve ordered mirror attempts for portable Git installation."""
    plat = (sys.platform if sys_platform is None else sys_platform).lower()
    if mirror not in {"auto", "npmmirror", "huaweicloud", "github"}:
        raise ValueError(f"Unsupported Git mirror preference: {mirror!r}")
    if plat != "win32":
        if mirror in {"auto", "github"}:
            return ["github"]
        raise RuntimeError(
            "Domestic git-for-windows mirrors only provide Windows packages; select Auto or GitHub Official on macOS/Linux."
        )
    if mirror == "npmmirror":
        return ["npmmirror"]
    if mirror == "huaweicloud":
        return ["huaweicloud"]
    if mirror == "github":
        return ["github"]
    norm_locale = str(locale or "").strip().lower()
    if norm_locale == "zh" or norm_locale.startswith(("zh-", "zh_")):
        return ["npmmirror", "huaweicloud", "github"]
    return ["github", "npmmirror", "huaweicloud"]


def _mingit_filename_matches(name: str, git_arch: str) -> bool:
    lower = name.lower()
    if not lower.startswith("mingit-") or not lower.endswith(".zip"):
        return False
    if "busybox" in lower:
        return False
    expected_suffix = "-arm64.zip" if git_arch == "arm64" else "-64-bit.zip"
    return lower.endswith(expected_suffix)


def _resolve_npmmirror_windows_url(
    git_arch: str,
    *,
    opener: Callable[..., Any],
    timeout: float = _METADATA_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    _validate_https_download_url(NPMMIRROR_GIT_WINDOWS_BASE_URL)
    req = urllib.request.Request(
        NPMMIRROR_GIT_WINDOWS_BASE_URL,
        headers={"Accept": "application/json", "User-Agent": "ModPort/2.0.0"},
    )
    with opener(req, timeout=timeout) as resp:
        payload = resp.read(_MAX_METADATA_BYTES + 1)
    if len(payload) > _MAX_METADATA_BYTES:
        raise RuntimeError("npmmirror Git directory listing exceeded size limit")
    entries = json.loads(payload.decode("utf-8"))
    if not isinstance(entries, list):
        raise RuntimeError("Unexpected response from npmmirror Git directory listing")

    folders: list[tuple[str, str]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        url = str(item.get("url") or "")
        if _WINDOWS_TAG_RE.match(name) and url:
            folders.append((name, url))
    folders.sort(key=lambda pair: _natural_version_key(pair[0]), reverse=True)

    for _name, folder_url in folders[:4]:
        _validate_https_download_url(folder_url)
        sub_req = urllib.request.Request(
            folder_url,
            headers={"Accept": "application/json", "User-Agent": "ModPort/2.0.0"},
        )
        with opener(sub_req, timeout=timeout) as sub_resp:
            sub_payload = sub_resp.read(_MAX_METADATA_BYTES + 1)
        if len(sub_payload) > _MAX_METADATA_BYTES:
            continue
        files = json.loads(sub_payload.decode("utf-8"))
        if not isinstance(files, list):
            continue
        matches: list[tuple[str, str]] = []
        for entry in files:
            if not isinstance(entry, dict):
                continue
            fname = str(entry.get("name") or "")
            furl = str(entry.get("url") or "")
            if _mingit_filename_matches(fname, git_arch) and furl:
                _validate_https_download_url(furl)
                matches.append((furl, Path(fname).name))
        if matches:
            matches.sort(key=lambda pair: _natural_version_key(pair[1]), reverse=True)
            return matches[0]
    raise RuntimeError(f"No MinGit ({git_arch}) archive found on npmmirror")


def _resolve_huaweicloud_windows_url(
    git_arch: str,
    *,
    opener: Callable[..., Any],
    timeout: float = _METADATA_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    _validate_https_download_url(HUAWEICLOUD_GIT_WINDOWS_BASE_URL)
    req = urllib.request.Request(
        HUAWEICLOUD_GIT_WINDOWS_BASE_URL,
        headers={"Accept": "text/html,*/*", "User-Agent": "ModPort/2.0.0"},
    )
    with opener(req, timeout=timeout) as resp:
        payload = resp.read(_MAX_METADATA_BYTES + 1)
    if len(payload) > _MAX_METADATA_BYTES:
        raise RuntimeError("Huawei Cloud Git mirror directory listing exceeded size limit")
    parser = _HrefCollector()
    parser.feed(payload.decode("utf-8", errors="replace"))
    folders = [href for href in parser.hrefs if _WINDOWS_TAG_RE.match(href)]
    folders.sort(key=_natural_version_key, reverse=True)

    for folder_href in folders[:4]:
        folder_url = urllib.parse.urljoin(HUAWEICLOUD_GIT_WINDOWS_BASE_URL, folder_href)
        _validate_https_download_url(folder_url)
        sub_req = urllib.request.Request(
            folder_url,
            headers={"Accept": "text/html,*/*", "User-Agent": "ModPort/2.0.0"},
        )
        with opener(sub_req, timeout=timeout) as sub_resp:
            sub_payload = sub_resp.read(_MAX_METADATA_BYTES + 1)
        if len(sub_payload) > _MAX_METADATA_BYTES:
            continue
        sub_parser = _HrefCollector()
        sub_parser.feed(sub_payload.decode("utf-8", errors="replace"))
        matches: list[tuple[str, str]] = []
        for href in sub_parser.hrefs:
            if not href or href.startswith(("?", "#", "/")):
                continue
            clean_name = urllib.parse.unquote(Path(urllib.parse.urlsplit(href).path).name)
            if _mingit_filename_matches(clean_name, git_arch):
                resolved_url = urllib.parse.urljoin(folder_url, href)
                _validate_https_download_url(resolved_url)
                matches.append((resolved_url, clean_name))
        if matches:
            matches.sort(key=lambda pair: _natural_version_key(pair[1]), reverse=True)
            return matches[0]
    raise RuntimeError(f"No MinGit ({git_arch}) archive found on Huawei Cloud mirror")


def _resolve_github_latest_tag(
    latest_url: str,
    *,
    opener: Callable[..., Any],
    timeout: float = _METADATA_TIMEOUT_SECONDS,
) -> str:
    _validate_https_download_url(latest_url)
    req = urllib.request.Request(
        latest_url,
        headers={"Accept": "text/html,*/*", "User-Agent": "ModPort/2.0.0"},
    )
    with opener(req, timeout=timeout) as resp:
        final_url = resp.geturl() if callable(getattr(resp, "geturl", None)) else latest_url
        resp.read(4096)
    parts = [p for p in urllib.parse.urlsplit(final_url).path.split("/") if p]
    if "tag" in parts:
        idx = parts.index("tag")
        if idx + 1 < len(parts):
            return urllib.parse.unquote(parts[idx + 1])
    raise RuntimeError(f"Could not determine latest Git release tag from {final_url}")


def _resolve_github_windows_url(
    git_arch: str,
    *,
    opener: Callable[..., Any],
    timeout: float = _METADATA_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    tag = _resolve_github_latest_tag(GITHUB_GIT_WINDOWS_LATEST_URL, opener=opener, timeout=timeout)
    expanded_url = f"https://github.com/git-for-windows/git/releases/expanded_assets/{urllib.parse.quote(tag)}"
    _validate_https_download_url(expanded_url)
    try:
        req = urllib.request.Request(
            expanded_url,
            headers={"Accept": "text/html,*/*", "User-Agent": "ModPort/2.0.0"},
        )
        with opener(req, timeout=timeout) as resp:
            payload = resp.read(_MAX_METADATA_BYTES + 1)
        if len(payload) <= _MAX_METADATA_BYTES:
            parser = _HrefCollector()
            parser.feed(payload.decode("utf-8", errors="replace"))
            for href in parser.hrefs:
                clean_name = urllib.parse.unquote(Path(urllib.parse.urlsplit(href).path).name)
                if _mingit_filename_matches(clean_name, git_arch):
                    resolved_url = urllib.parse.urljoin("https://github.com", href)
                    _validate_https_download_url(resolved_url)
                    return resolved_url, clean_name
    except (OSError, ValueError, RuntimeError, urllib.error.URLError, http.client.HTTPException):
        pass

    match = _WINDOWS_TAG_RE.match(tag)
    if not match:
        raise RuntimeError(f"Unable to locate MinGit ({git_arch}) release asset for tag {tag}")
    base_ver, win_rev = match.group(1), match.group(2)
    ver_token = base_ver if win_rev == "1" else f"{base_ver}.{win_rev}"
    suffix = "arm64.zip" if git_arch == "arm64" else "64-bit.zip"
    filename = f"MinGit-{ver_token}-{suffix}"
    url = f"https://github.com/git-for-windows/git/releases/download/{urllib.parse.quote(tag)}/{filename}"
    _validate_https_download_url(url)
    return url, filename


def _resolve_github_posix_url(
    git_os: str,
    git_arch: str,
    *,
    opener: Callable[..., Any],
    timeout: float = _METADATA_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    target_token = {
        ("mac", "arm64"): "macos-arm64.tar.gz",
        ("mac", "x64"): "macos-x64.tar.gz",
        ("linux", "x64"): "ubuntu-x64.tar.gz",
        ("linux", "arm64"): "ubuntu-arm64.tar.gz",
    }.get((git_os, git_arch))
    if target_token is None:
        raise RuntimeError(f"Unsupported portable Git target: {git_os}/{git_arch}")

    tag = _resolve_github_latest_tag(GITHUB_DUGITE_LATEST_URL, opener=opener, timeout=timeout)
    expanded_url = f"https://github.com/desktop/dugite-native/releases/expanded_assets/{urllib.parse.quote(tag)}"
    _validate_https_download_url(expanded_url)
    req = urllib.request.Request(
        expanded_url,
        headers={"Accept": "text/html,*/*", "User-Agent": "ModPort/2.0.0"},
    )
    with opener(req, timeout=timeout) as resp:
        payload = resp.read(_MAX_METADATA_BYTES + 1)
    if len(payload) > _MAX_METADATA_BYTES:
        raise RuntimeError("GitHub portable Git release asset listing exceeded size limit")
    parser = _HrefCollector()
    parser.feed(payload.decode("utf-8", errors="replace"))
    for href in parser.hrefs:
        clean_name = urllib.parse.unquote(Path(urllib.parse.urlsplit(href).path).name)
        if clean_name.lower().endswith(target_token):
            resolved_url = urllib.parse.urljoin("https://github.com", href)
            _validate_https_download_url(resolved_url)
            return resolved_url, clean_name
    raise RuntimeError(f"No portable Git ({git_os}/{git_arch}) archive found for release {tag}")


def _resolve_git_mirror_download_url(
    mirror_id: GitMirrorId,
    git_os: str,
    git_arch: str,
    *,
    opener: Callable[..., Any],
    timeout: float = _METADATA_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    if git_os == "windows":
        if mirror_id == "npmmirror":
            return _resolve_npmmirror_windows_url(git_arch, opener=opener, timeout=timeout)
        if mirror_id == "huaweicloud":
            return _resolve_huaweicloud_windows_url(git_arch, opener=opener, timeout=timeout)
        return _resolve_github_windows_url(git_arch, opener=opener, timeout=timeout)
    return _resolve_github_posix_url(git_os, git_arch, opener=opener, timeout=timeout)


def _download_git_archive(
    url: str,
    dest_file: Path,
    *,
    opener: Callable[..., Any],
    timeout: float = _DOWNLOAD_READ_TIMEOUT_SECONDS,
    progress_cb: Callable[[GitInstallProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    active_stream_hook: Callable[[Callable[[], None] | None], None] | None = None,
    mirror_id: GitMirrorId | None = None,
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
            GitInstallProgress(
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
                    raise RuntimeError("Declared Git archive size exceeds the 256 MiB safety limit")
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
                        raise RuntimeError("Downloaded Git archive exceeds the 256 MiB safety limit")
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
                        raise GitDownloadStalled(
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
    except GitInstallCancelled:
        raise
    except Exception:
        if cancel_event is not None and cancel_event.is_set():
            raise GitInstallCancelled("Git installation was cancelled") from None
        raise

    if total < 1024:
        raise RuntimeError("Downloaded Git archive is unexpectedly empty or truncated")
    if declared_total is not None and total < declared_total:
        raise RuntimeError(
            f"Downloaded Git archive was truncated ({total} of {declared_total} bytes received)"
        )


def _safe_relative_member_path(extract_root: Path, raw_name: str) -> Path | None:
    normalized = raw_name.replace("\\", "/").lstrip("/")
    if not normalized or normalized == ".":
        return None
    if ":" in normalized.split("/", 1)[0]:
        raise RuntimeError(f"Unsafe drive path in Git archive: {raw_name!r}")
    parts = Path(normalized).parts
    if any(part in {"..", ""} for part in parts):
        raise RuntimeError(f"Unsafe parent traversal in Git archive: {raw_name!r}")
    resolved_root = extract_root.resolve()
    dest = (resolved_root / Path(*parts)).resolve()
    if dest != resolved_root and resolved_root not in dest.parents:
        raise RuntimeError(f"Archive entry escapes target root: {raw_name!r}")
    return dest


def _safe_extract_git_zip(
    archive_path: Path,
    extract_root: Path,
    *,
    progress_cb: Callable[[GitInstallProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    mirror_id: GitMirrorId | None = None,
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
            raise RuntimeError("Git archive contains too many entries")
        if progress_cb is not None:
            progress_cb(
                GitInstallProgress(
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
                raise RuntimeError("Git archive contains too many entries")
            if info.filename.replace("\\", "/").strip("/") == "":
                continue
            dest = _safe_relative_member_path(resolved_root, info.filename)
            if dest is None:
                continue
            unix_mode = (info.external_attr >> 16) & 0xFFFF
            if unix_mode and stat.S_ISLNK(unix_mode):
                link_bytes = zf.read(info)
                if len(link_bytes) > 4096:
                    raise RuntimeError("Symlink target in Git zip archive is too long")
                link_target = link_bytes.decode("utf-8")
                if os.path.isabs(link_target) or link_target.startswith(("/", "\\")):
                    raise RuntimeError(f"Unsafe absolute symlink in Git archive: {link_target!r}")
                target_resolved = (dest.parent / link_target).resolve()
                if target_resolved != resolved_root and resolved_root not in target_resolved.parents:
                    raise RuntimeError(f"Symlink escapes Git extraction directory: {link_target!r}")
                deferred_symlinks.append((link_target, dest))
                continue
            if info.is_dir() or info.filename.endswith(("/", "\\")):
                dest.mkdir(parents=True, exist_ok=True)
            else:
                total_bytes += info.file_size
                if total_bytes > _MAX_EXTRACTED_BYTES:
                    raise RuntimeError("Extracted Git archive exceeds the 768 MiB size limit")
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
                            raise RuntimeError("Git zip entry exceeded declared uncompressed size")
                        out.write(buf)
                if os.name != "nt":
                    if unix_mode & 0o111 or dest.parent.name in {"bin", "git-core"}:
                        dest.chmod(0o755)
            if progress_cb is not None:
                now = time.monotonic()
                if entries == total_entries or (now - last_emit) >= _PROGRESS_EMIT_INTERVAL_SECONDS:
                    last_emit = now
                    progress_cb(
                        GitInstallProgress(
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


def _safe_extract_git_tar_gz(
    archive_path: Path,
    extract_root: Path,
    *,
    progress_cb: Callable[[GitInstallProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    mirror_id: GitMirrorId | None = None,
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
            GitInstallProgress(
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
                raise RuntimeError("Git archive contains too many entries")
            if member.name.strip("/") in {"", "."}:
                continue
            dest = _safe_relative_member_path(resolved_root, member.name)
            if dest is None:
                continue
            if member.ischr() or member.isblk() or member.isfifo() or member.isdev():
                raise RuntimeError(f"Unsupported special device file in Git archive: {member.name!r}")
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
            elif member.isreg():
                if member.size < 0:
                    raise RuntimeError("Invalid negative member size in Git archive")
                total_bytes += member.size
                if total_bytes > _MAX_EXTRACTED_BYTES:
                    raise RuntimeError("Extracted Git archive exceeds the 768 MiB size limit")
                dest.parent.mkdir(parents=True, exist_ok=True)
                extracted_stream = tf.extractfile(member)
                if extracted_stream is None:
                    raise RuntimeError(f"Unable to read regular member from Git archive: {member.name!r}")
                with extracted_stream as src, dest.open("wb") as out:
                    while True:
                        _check_cancelled(cancel_event)
                        buf = src.read(_DOWNLOAD_CHUNK_BYTES)
                        if not buf:
                            break
                        out.write(buf)
                if os.name != "nt":
                    exec_bit = bool(member.mode & 0o111) or dest.parent.name in {"bin", "git-core"}
                    dest.chmod(0o755 if exec_bit else 0o644)
            elif member.issym() or member.islnk():
                deferred_links.append((member, dest))
            else:
                raise RuntimeError(f"Unsupported tar member type in Git archive: {member.name!r}")
            if progress_cb is not None:
                now = time.monotonic()
                if (now - last_emit) >= _PROGRESS_EMIT_INTERVAL_SECONDS:
                    last_emit = now
                    progress_cb(
                        GitInstallProgress(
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
            raise RuntimeError(f"Empty link target in Git archive: {member.name!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if member.issym():
            if os.path.isabs(linkname) or linkname.startswith(("/", "\\")):
                raise RuntimeError(f"Unsafe absolute symlink in Git archive: {linkname!r}")
            target_resolved = (dest.parent / linkname).resolve()
            if target_resolved != resolved_root and resolved_root not in target_resolved.parents:
                raise RuntimeError(f"Symlink escapes Git extraction directory: {linkname!r}")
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
                raise RuntimeError(f"Invalid hardlink target in Git archive: {linkname!r}")
            shutil.copyfile(target_dest, dest)

    if progress_cb is not None:
        progress_cb(
            GitInstallProgress(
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


def _extract_git_archive(
    archive_path: Path,
    extract_root: Path,
    *,
    progress_cb: Callable[[GitInstallProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    mirror_id: GitMirrorId | None = None,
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
        _safe_extract_git_zip(archive_path, extract_root, **kwargs)
    elif header.startswith(b"\x1f\x8b"):
        _safe_extract_git_tar_gz(archive_path, extract_root, **kwargs)
    elif archive_path.name.lower().endswith(".zip"):
        _safe_extract_git_zip(archive_path, extract_root, **kwargs)
    else:
        _safe_extract_git_tar_gz(archive_path, extract_root, **kwargs)


def _locate_extracted_git_home(extract_root: Path) -> Path:
    candidates: list[Path] = [extract_root]
    children = sorted(p for p in extract_root.iterdir() if p.is_dir() and not p.is_symlink())
    if len(children) == 1:
        candidates.append(children[0])
    else:
        candidates.extend(children)
    for cand in candidates:
        inspected = _inspect_git_home_candidate(cand, "modport")
        if inspected is not None:
            return inspected.git_home
    raise RuntimeError("Extracted archive did not contain a complete Git installation (cmd/git.exe or bin/git)")


def _install_posix_relocatable_wrapper(extracted_home: Path, final_install_dir: Path) -> None:
    """Wrap portable POSIX Git binaries so GIT_EXEC_PATH/templates/SSL CA resolve without host env vars."""
    if os.name == "nt":
        return
    git_bin = extracted_home / "bin" / "git"
    libexec_core = extracted_home / "libexec" / "git-core"
    if not git_bin.is_file() or git_bin.is_symlink() or not libexec_core.is_dir():
        return
    with git_bin.open("rb") as handle:
        magic = handle.read(2)
    if magic == b"#!":
        return
    real_bin = extracted_home / "bin" / "git.real"
    os.replace(git_bin, real_bin)
    real_bin.chmod(0o755)
    escaped_install = _shell_double_quote_escape(str(final_install_dir))
    wrapper = (
        "#!/bin/sh\n"
        'SELF_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." 2>/dev/null && pwd -P)\n'
        'if [ ! -x "$SELF_DIR/bin/git.real" ]; then\n'
        f'  SELF_DIR="{escaped_install}"\n'
        "fi\n"
        'if [ -z "${GIT_EXEC_PATH:-}" ] && [ -d "$SELF_DIR/libexec/git-core" ]; then\n'
        '  GIT_EXEC_PATH="$SELF_DIR/libexec/git-core"\n'
        "  export GIT_EXEC_PATH\n"
        "fi\n"
        'if [ -z "${GIT_TEMPLATE_DIR:-}" ] && [ -d "$SELF_DIR/share/git-core/templates" ]; then\n'
        '  GIT_TEMPLATE_DIR="$SELF_DIR/share/git-core/templates"\n'
        "  export GIT_TEMPLATE_DIR\n"
        "fi\n"
        'if [ -z "${GIT_SSL_CAINFO:-}" ] && [ -f "$SELF_DIR/ssl/cacert.pem" ]; then\n'
        '  GIT_SSL_CAINFO="$SELF_DIR/ssl/cacert.pem"\n'
        "  export GIT_SSL_CAINFO\n"
        "fi\n"
        'exec "$SELF_DIR/bin/git.real" "$@"\n'
    )
    git_bin.write_text(wrapper, encoding="utf-8")
    git_bin.chmod(0o755)


def _verify_extracted_git(git_home: Path) -> str | None:
    inspected = _inspect_git_home_candidate(git_home, "modport")
    if inspected is None:
        raise RuntimeError("Installed Git binary is missing")
    if os.name != "nt":
        for folder in (git_home / "bin", git_home / "libexec" / "git-core"):
            if folder.is_dir() and not folder.is_symlink():
                for entry in folder.iterdir():
                    if entry.is_file() and not entry.is_symlink():
                        entry.chmod(0o755)
    return _probe_git_executable_version(inspected.git_executable)


def _cleanup_stale_staging_dirs(gits_root: Path) -> None:
    try:
        for entry in gits_root.iterdir():
            if entry.is_dir() and not entry.is_symlink() and entry.name.startswith(".git-") and "-stage-" in entry.name:
                shutil.rmtree(entry, ignore_errors=True)
    except OSError:
        pass


def _configure_windows_user_git_env(bin_dir: Path) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        import winreg

        bin_str = str(bin_dir)
        norm_bin = os.path.normcase(os.path.normpath(bin_str))
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            "Environment",
            0,
            winreg.KEY_READ | winreg.KEY_WRITE,
        ) as key:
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


def _configure_posix_user_git_env(install_dir: Path, *, home_dir: Path) -> bool:
    if os.name == "nt":
        return False
    configured = False
    gits_root = home_dir / ".gits"
    resolved_gits = gits_root.resolve()
    local_bin = home_dir / ".local" / "bin"
    if not local_bin.is_symlink():
        local_bin.mkdir(parents=True, exist_ok=True)
        target_bin = install_dir / "bin" / "git"
        if target_bin.is_file():
            link_path = local_bin / "git"
            can_replace = False
            if link_path.is_symlink():
                try:
                    existing_target = (link_path.parent / os.readlink(link_path)).resolve()
                    if existing_target == resolved_gits or resolved_gits in existing_target.parents or not link_path.exists():
                        can_replace = True
                except OSError:
                    can_replace = False
            elif not link_path.exists():
                can_replace = True
            if can_replace:
                tmp_link = local_bin / f".git.modport-{uuid4().hex}"
                try:
                    os.symlink(str(target_bin), tmp_link)
                    os.replace(tmp_link, link_path)
                    configured = True
                except OSError:
                    try:
                        tmp_link.unlink(missing_ok=True)
                    except OSError:
                        pass

    escaped_bin = _shell_double_quote_escape(str(install_dir / "bin"))
    env_script = (
        "# Managed by ModPort user-level Git installer\n"
        f'case ":$PATH:" in\n'
        f'  *":{escaped_bin}:"*) ;;\n'
        f'  *) export PATH="{escaped_bin}:$PATH" ;;\n'
        "esac\n"
    )
    env_sh_path = gits_root / "env.sh"
    if not env_sh_path.is_symlink():
        atomic_write(env_sh_path, env_script.encode("utf-8"))
        configured = True

    snippet = (
        f"\n{_POSIX_PROFILE_BEGIN}\n"
        '[ -f "$HOME/.gits/env.sh" ] && . "$HOME/.gits/env.sh"\n'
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


def install_git_runtime(
    data_root: Path,
    *,
    scope: GitInstallScope = "modport",
    mirror: GitMirrorPreference = "auto",
    locale: str = "en",
    home_dir: Path | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    include_system_dirs: bool = True,
    environ: MutableMapping[str, str] | None = None,
    opener: Callable[..., Any] | None = None,
    update_os_user_env: bool = True,
    verify_runner: Callable[[Path], str | None] | None = None,
    progress_cb: Callable[[GitInstallProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    lock_blocking: bool = True,
    active_stream_hook: Callable[[Callable[[], None] | None], None] | None = None,
    stall_warning_seconds: float = _STALL_WARNING_AFTER_SECONDS,
    stall_fallback_seconds: float = _STALL_FALLBACK_AFTER_SECONDS,
    stall_speed_bps: float = _STALL_SPEED_THRESHOLD_BPS,
    fallback_speed_bps: float = _STALL_FALLBACK_SPEED_THRESHOLD_BPS,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> GitInstallResult:
    """Reuse an installed Git runtime if present; otherwise download and install portable Git."""
    if scope not in ("modport", "global"):
        raise ValueError(f"Unsupported Git install scope: {scope!r}")
    mirror_plan = resolve_git_mirror_order(mirror, locale=locale)

    eff_env: MutableMapping[str, str] = os.environ if environ is None else environ
    eff_home = Path(home_dir) if home_dir is not None else Path.home()
    root_path = Path(data_root)

    def _emit_stage(
        stage: GitInstallStage,
        *,
        mirror_id: GitMirrorId | None = None,
        source_host: str | None = None,
        fallback_used: bool = False,
        attempt: int = 1,
        detail: str | None = None,
    ) -> None:
        if progress_cb is not None:
            progress_cb(
                GitInstallProgress(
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
        rel_parts = ("gits",) if sys.platform == "win32" else ("toolchains", "gits")
        gits_root = _ensure_safe_gits_root(root_path, rel_parts)
    else:
        gits_root = _ensure_safe_gits_root(eff_home, (".gits",))

    with FileLock(gits_root / ".git-install.lock", blocking=lock_blocking):
        _check_cancelled(cancel_event)
        _cleanup_stale_staging_dirs(gits_root)

        existing = discover_git_runtime(
            root_path,
            which_fn=which_fn,
            home_dir=eff_home,
            include_system_dirs=include_system_dirs,
            environ=eff_env,
        )
        if existing is not None:
            ensure_git_on_path(
                root_path,
                environ=eff_env,
                which_fn=which_fn,
                home_dir=eff_home,
                include_system_dirs=include_system_dirs,
            )
            return GitInstallResult(
                runtime=existing,
                reused_existing=True,
                scope=scope,
                configured_user_env=False,
            )

        install_dir = gits_root / "portable-git"
        if install_dir.is_symlink():
            raise ValueError(f"Git target path must not be a symbolic link: {install_dir}")

        git_os, git_arch = resolve_git_platform()
        eff_opener = _default_stream_opener(active_stream_hook=active_stream_hook) if opener is None else opener

        chosen_mirror: GitMirrorId = mirror_plan[0]
        chosen_host: str | None = None
        used_fallback = False
        attempt_errors: list[str] = []

        staging_dir = Path(tempfile.mkdtemp(prefix=".git-portable-stage-", dir=gits_root))
        try:
            archive_path: Path | None = None
            for idx, mirror_id in enumerate(mirror_plan):
                _check_cancelled(cancel_event)
                attempt_no = idx + 1
                is_fallback = idx > 0
                can_fallback = idx + 1 < len(mirror_plan)
                default_host = {
                    "npmmirror": "registry.npmmirror.com",
                    "huaweicloud": "repo.huaweicloud.com",
                    "github": "github.com",
                }[mirror_id]
                _emit_stage(
                    "resolving",
                    mirror_id=mirror_id,
                    source_host=default_host,
                    fallback_used=is_fallback,
                    attempt=attempt_no,
                )
                try:
                    download_url, archive_filename = _resolve_git_mirror_download_url(
                        mirror_id,
                        git_os,
                        git_arch,
                        opener=eff_opener,
                    )
                    if active_stream_hook is not None:
                        active_stream_hook(None)
                    _check_cancelled(cancel_event)
                    candidate_archive = staging_dir / f"{mirror_id}-{archive_filename}"
                    _download_git_archive(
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
                except GitInstallCancelled:
                    raise
                except Exception as exc:
                    if cancel_event is not None and cancel_event.is_set():
                        raise GitInstallCancelled("Git installation was cancelled") from None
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
                raise RuntimeError("; ".join(attempt_errors) or "Failed to download Git archive")

            _check_cancelled(cancel_event)
            extract_root = staging_dir / "extracted"
            _extract_git_archive(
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
            extracted_home = _locate_extracted_git_home(extract_root)
            _install_posix_relocatable_wrapper(extracted_home, install_dir)

            _emit_stage(
                "verifying",
                mirror_id=chosen_mirror,
                source_host=chosen_host,
                fallback_used=used_fallback,
                attempt=mirror_plan.index(chosen_mirror) + 1,
            )
            if verify_runner is not None:
                probed_version = verify_runner(extracted_home)
            else:
                probed_version = _verify_extracted_git(extracted_home)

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
                backup_dir = gits_root / f".portable-git.old-{uuid4().hex}"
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

        source_kind: GitSourceKind = "modport" if scope == "modport" else "global"
        installed = _inspect_git_home_candidate(install_dir, source_kind, version_hint=probed_version)
        if installed is None:
            raise RuntimeError("Installed Git could not be verified at destination path")

        _prepend_env_path(eff_env, installed.git_executable.parent)

        configured_env = False
        if scope == "global" and update_os_user_env:
            if sys.platform == "win32":
                configured_env = _configure_windows_user_git_env(installed.git_executable.parent)
            else:
                configured_env = _configure_posix_user_git_env(install_dir, home_dir=eff_home)
                if (eff_home / ".local" / "bin").is_dir():
                    _prepend_env_path(eff_env, eff_home / ".local" / "bin")

        return GitInstallResult(
            runtime=installed,
            reused_existing=False,
            scope=scope,
            configured_user_env=configured_env,
            mirror_id=chosen_mirror,
            fallback_used=used_fallback,
        )
