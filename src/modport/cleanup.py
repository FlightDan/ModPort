"""Protected-path and ephemeral workspace validation helpers for code_cleanup and final_cleanup roles."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path, PurePosixPath

from .evidence import ensure_run_directory as _ensure_run_directory
from .workspace import is_project_workspace

PROTECTED_CLEANUP_PREFIXES = (
    ".modport/in/",
    ".modport/evidence/",
    ".git/",
)
ALLOWED_CLEANUP_REPORT_PATHS = frozenset({
    ".modport/code-cleanup.md",
    ".modport/final-cleanup.md",
    ".modport/research-index.md",
})


def _project_cleanup_workspace(root: Path, workspace: Path) -> Path:
    """Verify that ``workspace`` is a contained, non-symlink ephemeral workspace under ``root``."""
    root_p = Path(root).resolve()
    ws_p = Path(workspace)
    if ws_p.is_symlink() or ws_p.resolve() != ws_p.absolute() or not ws_p.is_dir():
        raise ValueError("cleanup workspace must be a regular non-symlink directory")
    if not is_project_workspace(root_p, ws_p):
        raise ValueError("cleanup workspace is outside isolated Run workspaces")
    return ws_p


def validate_cleanup_changed_paths(
    changed_paths: Iterable[str],
    *,
    protected_paths: Sequence[str] = (),
) -> list[str]:
    """Reject cleanup edits touching materialized inputs, frozen tests, or wrapper binaries."""
    protected_set = {str(p).replace("\\", "/").lstrip("/") for p in protected_paths}
    protected_set.add("gradle/wrapper/gradle-wrapper.jar")
    validated: list[str] = []
    for raw in changed_paths:
        norm = str(raw).replace("\\", "/").strip("/")
        p = PurePosixPath(norm)
        if not norm or p.is_absolute() or ".." in p.parts:
            raise ValueError(f"unsafe cleanup path: {raw!r}")
        if norm in protected_set:
            raise ValueError(f"cleanup modified protected path: {norm}")
        if any(norm.startswith(pfx) for pfx in PROTECTED_CLEANUP_PREFIXES):
            raise ValueError(f"cleanup modified protected directory: {norm}")
        if norm.startswith(".modport/") and norm not in ALLOWED_CLEANUP_REPORT_PATHS:
            raise ValueError(f"cleanup modified undeclared .modport path: {norm}")
        validated.append(norm)
    return sorted(set(validated))


__all__ = [
    "ALLOWED_CLEANUP_REPORT_PATHS",
    "PROTECTED_CLEANUP_PREFIXES",
    "_ensure_run_directory",
    "_project_cleanup_workspace",
    "validate_cleanup_changed_paths",
]
