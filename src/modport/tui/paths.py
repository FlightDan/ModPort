"""Shared data-root and UI language resolution aligned with the Tauri desktop shell."""

from __future__ import annotations

import json
import locale
import os
from pathlib import Path
import sys

from ..platform_files import atomic_write, make_private_directory
from ..user_paths import configured_path

APP_IDENTIFIER = "io.github.flightdan.modport"


def normalize_ui_language(raw: str | None) -> str:
    value = str(raw or "").strip().lower()
    if value == "zh" or value.startswith("zh-") or value.startswith("zh_") or "chinese" in value:
        return "zh-CN"
    return "en"


def system_default_language() -> str:
    for env_key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return normalize_ui_language(val)
    try:
        loc_name, _ = locale.getlocale()
        if loc_name:
            return normalize_ui_language(loc_name)
    except Exception:
        pass
    return "en"


def resolve_shared_data_root(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the exact data_root shared between Tauri desktop and TUI."""
    if explicit is not None and str(explicit).strip():
        return configured_path(explicit)

    desktop_override = os.environ.get("MODPORT_DESKTOP_DATA_ROOT", "").strip()
    if desktop_override:
        p = Path(desktop_override)
        if not p.is_absolute():
            raise ValueError("MODPORT_DESKTOP_DATA_ROOT must be an absolute path")
        return p

    generic_override = os.environ.get("MODPORT_DATA_ROOT", "").strip()
    if generic_override:
        return configured_path(generic_override)

    home = Path.home()
    if sys.platform == "win32":
        profile = os.environ.get("USERPROFILE", "").strip()
        if profile:
            prof_path = Path(profile)
            if prof_path.is_absolute():
                return prof_path / ".modport"
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            loc_path = Path(local_app)
            if loc_path.is_absolute():
                return loc_path / "ModPort"
        return home / ".modport"

    if sys.platform == "darwin":
        return home / ".modport"

    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (home / ".local" / "share")
    if not base.is_absolute():
        base = home / ".local" / "share"
    return base / APP_IDENTIFIER


def load_ui_language(data_root: Path, override: str | None = None) -> str:
    if override is not None and str(override).strip():
        return normalize_ui_language(override)
    settings_path = data_root / "ui-settings.json"
    try:
        if settings_path.is_file() and not settings_path.is_symlink() and settings_path.stat().st_size <= 4096:
            doc = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(doc, dict) and isinstance(doc.get("language"), str):
                return normalize_ui_language(doc["language"])
    except (OSError, ValueError):
        pass
    return system_default_language()


def save_ui_language(data_root: Path, language: str) -> str:
    normalized = normalize_ui_language(language)
    settings_path = data_root / "ui-settings.json"
    if settings_path.is_symlink():
        raise ValueError("ui-settings.json must not be a symbolic link")
    if not data_root.exists():
        make_private_directory(data_root)
    payload = json.dumps({"language": normalized}, indent=2, ensure_ascii=False).encode("utf-8")
    atomic_write(settings_path, payload, mode=0o600)
    return normalized
