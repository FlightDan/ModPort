"""Workspace specification validation and path resolution for isolated Run and SDK ephemeral workspaces."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path, PureWindowsPath
import subprocess
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, StrictStr, ValidationError, field_validator, model_validator

_ACTIVE_ROOT: ContextVar[Path | None] = ContextVar("modport_workspace_root", default=None)
WORKSPACE_MODES = frozenset({"git_worktree", "copy", "direct"})


class _WorkspaceSpecModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["git_worktree", "copy", "direct"]
    path: StrictStr
    original_path: StrictStr
    branch: StrictStr | None = None
    git_directory: StrictStr | None = None

    @field_validator("path", "original_path")
    @classmethod
    def _check_abs_path(cls, v: str) -> str:
        if not v or len(v) > 4096 or any(ord(ch) < 32 for ch in v) or not Path(v).is_absolute() or ".." in Path(v).parts:
            raise ValueError("local workspace requires absolute project paths")
        return v

    @model_validator(mode="after")
    def _check_mode_rules(self) -> "_WorkspaceSpecModel":
        if self.mode == "git_worktree":
            if not self.branch or not self.branch.strip():
                raise ValueError("Git worktree requires a new branch name")
            if not self.git_directory or not Path(self.git_directory).is_absolute() or ".." in Path(self.git_directory).parts:
                raise ValueError("Git worktree requires its host-registered Git directory")
        elif self.branch is not None:
            raise ValueError("only Git worktree mode accepts a branch")
        if self.mode == "direct" and self.path != self.original_path:
            raise ValueError("direct development must use the selected folder")
        return self


def validate_workspace_spec(value: Any) -> None:
    """Validate local_workspace structure; filesystem safety is rechecked on use."""
    if not isinstance(value, Mapping):
        raise ValueError("invalid local workspace settings")
    if "mode" in value and value.get("mode") not in WORKSPACE_MODES:
        raise ValueError("unsupported local workspace mode")
    try:
        _WorkspaceSpecModel.model_validate(dict(value))
    except ValidationError as exc:
        raise ValueError(exc.errors()[0].get("msg", "invalid local workspace settings")) from exc


def workspace_spec(root: str | Path) -> dict[str, Any] | None:
    root_p = Path(root).absolute()
    header = root_p / "run.json"
    if not header.exists():
        return None
    from .platform_files import assert_no_reparse, safe_open

    descriptor = safe_open(root_p, "run.json")
    with os.fdopen(descriptor, "rb") as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("Run header exceeds workspace settings size limit")
    value = (json.loads(raw).get("request") or {}).get("local_workspace")
    if value is None:
        return None
    validate_workspace_spec(value)
    path = Path(value["path"])
    assert_no_reparse(path)
    if path.resolve() != path.absolute():
        raise ValueError("local workspace cannot traverse links or junctions")
    if path == root_p or path in root_p.parents or root_p in path.parents:
        raise ValueError("developer workspace must be separate from Run state")
    return dict(value)


def project_path(root: str | Path, relative: str | Path = "workspaces") -> Path:
    """Resolve a contained relative path inside a Run root (or bound local_workspace when explicitly requested)."""
    root_p = Path(root)
    rel_p = Path(relative)
    if (
        rel_p.is_absolute()
        or any(PureWindowsPath(part).drive for part in rel_p.parts)
        or ".." in rel_p.parts
        or any("\\" in part for part in rel_p.parts)
        or (os.name == "nt" and any(":" in part for part in rel_p.parts))
    ):
        raise ValueError("project reference must be a contained relative path")
    if rel_p.parts and rel_p.parts[0] == "worktree":
        spec = workspace_spec(root_p)
        if spec:
            base = Path(spec["path"])
            res = base.joinpath(*rel_p.parts[1:])
            if not res.is_relative_to(base):
                raise ValueError("project reference escapes the registered workspace")
            return res
    return root_p / rel_p


def project_relative(root: str | Path, path: str | Path) -> Path:
    root_p, path_p = Path(root).absolute(), Path(path).absolute()
    if path_p.is_relative_to(root_p):
        return path_p.relative_to(root_p)
    spec = workspace_spec(root_p)
    if spec and path_p.is_relative_to(Path(spec["path"])):
        return Path("worktree") / path_p.relative_to(Path(spec["path"]))
    raise ValueError("path is outside this Run and its developer workspace")


def is_project_workspace(root: str | Path, path: str | Path) -> bool:
    try:
        relative = project_relative(root, path)
    except ValueError:
        return False
    parts = relative.parts
    if not parts:
        return False
    if parts[0] in {"baseline", "worktree", "workspaces"}:
        return True
    if parts[:4] == (".modport", "sdk", ".sdk", "workspaces") and len(parts) >= 5:
        return True
    if parts[:2] == (".sdk", "workspaces") and len(parts) >= 3:
        return True
    return False


def is_run_path(root: str | Path, path: str | Path) -> bool:
    try:
        project_relative(root, path)
        return True
    except ValueError:
        return False


@contextmanager
def workspace_context(root: str | Path):
    token = _ACTIVE_ROOT.set(Path(root).absolute())
    try:
        yield
    finally:
        _ACTIVE_ROOT.reset(token)


def engine_repository(root: str | Path) -> Path | None:
    root_p = Path(root).absolute()
    sdk_git = root_p / ".modport" / "sdk" / ".sdk" / "git" / "repo.git"
    if sdk_git.is_dir():
        return sdk_git
    spec = workspace_spec(root_p)
    if spec and spec["mode"] in {"copy", "direct"}:
        legacy = root_p / "workspace.git"
        return legacy if legacy.exists() else sdk_git
    return None


def _credential_excludes(root: Path) -> Path:
    from .local_workspace_sandbox import ENV_EXAMPLES, SENSITIVE_NAMES
    from .platform_files import atomic_write

    def _pat(val: str) -> str:
        return "".join(f"[{ch.lower()}{ch.upper()}]" if ch.isascii() and ch.isalpha() else ch for ch in val)

    data = "\n".join(_pat(name) for name in sorted(SENSITIVE_NAMES | {".env", ".env.*"}))
    data += "\n" + "\n".join("!" + _pat(name) for name in sorted(ENV_EXAMPLES)) + "\n"
    dest = Path(root) / "workspace-git-excludes"
    if not dest.exists():
        atomic_write(dest, data.encode("utf-8"))
    return dest


def git_command(
    arguments: list[str] | tuple[str, ...],
    *,
    cwd: str | Path | None = None,
    environment: Mapping[str, str] | None = None,
    root: str | Path | None = None,
) -> tuple[list[str], dict[str, str] | None]:
    """Harden host Git invocations against local hooks, filters, and credential helpers."""
    argv = list(arguments)
    eff_root = Path(root) if root is not None else _ACTIVE_ROOT.get()
    if eff_root is None or not argv or Path(argv[0]).name.lower() not in {"git", "git.exe"}:
        return argv, (dict(environment) if environment is not None else None)
    spec = workspace_spec(eff_root)
    if not spec:
        return argv, (dict(environment) if environment is not None else None)
    ws_path = Path(spec["path"])
    directory = Path(cwd or os.getcwd()).absolute()
    explicit_repo = any(arg == "--git-dir" or arg.startswith("--git-dir=") for arg in argv[1:])
    for idx, arg in enumerate(argv[:-1]):
        if arg == "-C":
            sel = Path(argv[idx + 1])
            directory = sel.absolute() if sel.is_absolute() else directory / sel
    if directory != ws_path or explicit_repo:
        return argv, (dict(environment) if environment is not None else None)
    if spec["mode"] == "direct" and "reset" in argv and "--hard" in argv:
        raise ValueError("direct development preserves partial edits; automatic hard reset is disabled")
    env = {k: v for k, v in dict(os.environ if environment is None else environment).items() if not k.upper().startswith("GIT_")}
    env.update({
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ATTR_NOSYSTEM": "1",
    })
    opts = [
        "-c", "core.longpaths=true",
        "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false",
        "-c", "core.untrackedCache=false", "-c", f"core.attributesFile={os.devnull}",
        "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
        "-c", "credential.helper=", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
        "-c", "user.name=ModPort", "-c", "user.email=modport@localhost",
        "-c", f"core.excludesFile={_credential_excludes(eff_root)}",
    ]
    return [argv[0], *opts, *argv[1:]], env


def git_probe(arguments: list[str] | tuple[str, ...], **options: Any) -> subprocess.CompletedProcess[Any]:
    argv, env = git_command(arguments, cwd=options.get("cwd"), environment=options.get("env"))
    if argv and Path(argv[0]).name.lower() in {"git", "git.exe"} and "core.longpaths=true" not in argv:
        argv = [argv[0], "-c", "core.longpaths=true", *argv[1:]]
    if env is not None:
        options["env"] = env
    if "input" not in options and "stdin" not in options:
        options["stdin"] = subprocess.DEVNULL
    if os.name == "nt" and "creationflags" not in options:
        options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(argv, **options)
