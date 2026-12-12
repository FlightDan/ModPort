"""Common sandbox environment normalization, ephemeral tmpfs overlays, and headless display wrapping."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
from typing import Any

_GAME_COMMAND = re.compile(r"\b(runClient|runGameTestServer|runServer|runData)\b")
_EPHEMERAL_DIRECTORIES = ("build", ".gradle")


def normalize_sandbox_environment(
    execution_context: Any = None, environment: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Attach execution identity and active storage root to a sandbox environment dict."""
    result = dict(environment or {})
    if execution_context is None:
        return result
    exec_id = (
        execution_context
        if isinstance(execution_context, str)
        else getattr(execution_context, "ticket_id", getattr(execution_context, "command_id", None))
    )
    if exec_id:
        result.setdefault("MODPORT_EXECUTION_ID", str(exec_id))
    result.setdefault("MODPORT_EVIDENCE_NONCE", secrets.token_hex(16))
    from .shared_environment import effective_storage_root_env

    if storage := effective_storage_root_env():
        result.setdefault("MODPORT_STORAGE_ROOT", storage)
    return result


def ephemeral_readonly_mounts(
    workspace: Path, *, readonly_workspace: bool, writable_workspace_paths: Sequence[str] = ()
) -> list[str]:
    """Shadow build/.gradle with writable tmpfs when mounting an ephemeral workspace read-only."""
    if not sys.platform.startswith("linux") or not readonly_workspace or writable_workspace_paths:
        return []
    mounts: list[str] = []
    for name in _EPHEMERAL_DIRECTORIES:
        if (Path(workspace) / name).is_dir():
            mounts.extend(["--tmpfs", f"/workspace/{name}"])
    return mounts


def wrap_headless_display(argv: Sequence[str], *, environment: Mapping[str, str] | None = None) -> list[str]:
    """Wrap interactive game tasks in xvfb-run on Linux hosts without DISPLAY."""
    cmd = list(argv)
    if not sys.platform.startswith("linux") or (environment or {}).get("DISPLAY") or os.environ.get("DISPLAY"):
        return cmd
    if len(cmd) < 3 or cmd[0] not in {"/bin/sh", "sh"} or cmd[1] != "-lc":
        return cmd
    if not _GAME_COMMAND.search(cmd[2]) or shutil.which("xvfb-run") is None:
        return cmd
    quoted = "'" + cmd[2].replace("'", "'\"'\"'") + "'"
    return [
        cmd[0],
        cmd[1],
        f'CI="${{CI:-true}}" SDL_VIDEO_FORCE_EGL="${{SDL_VIDEO_FORCE_EGL:-1}}" exec xvfb-run -a -s "-screen 0 1280x720x24 -nolisten tcp" /bin/sh -c {quoted}',
    ]
