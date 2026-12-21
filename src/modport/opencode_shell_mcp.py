"""Stateless context-bound sandbox, artifact, GraphRAG, and source-archive tools for AgentApp roles."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager, nullcontext
import json
import math
from pathlib import Path, PurePosixPath
import re
from secrets import token_hex
import selectors
import shlex
import signal
import sqlite3
import stat
import struct
import subprocess
import sys
import time
from typing import Any
from uuid import uuid4
import zipfile
import zlib

from .atomic_resource import atomic_publish_file
from .platform_files import file_os as _fos
from .retry_policy import HARNESS_HOST_OUTPUTS, HARNESS_OUTPUT_DIRS
from .workspace import project_relative, workspace_context

PROTOCOL_VERSION = "2025-06-18"
MAX_COMMAND_SECONDS = 7200
MAX_SOURCE_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_SOURCE_DIRECTORY_BYTES = 8 * 1024 * 1024
MAX_SOURCE_MEMBER_BYTES = 16 * 1024 * 1024
MAX_SOURCE_ARCHIVE_ENTRIES = 100_000
SOURCE_ARCHIVE_MOUNT = "/modport-minecraft-artifacts"
_RESULT_PARTS = HARNESS_OUTPUT_DIRS | HARNESS_HOST_OUTPUTS
_READ_ONLY_ROLES = frozenset({
    "code_review",
    "skill_review",
    "supervisor",
})


def _is_supported_workspace_rel(relative: Path) -> bool:
    parts = relative.parts
    if not parts or any(p in {".", ".."} for p in parts):
        return False
    return (
        parts[0] in {"workspaces", "baseline", "worktree"}
        or (parts[:4] == (".modport", "sdk", ".sdk", "workspaces") and len(parts) >= 5)
        or (parts[:3] == (".modport", "sdk", "workspaces") and len(parts) >= 4)
        or (parts[:2] == (".sdk", "workspaces") and len(parts) >= 3)
    )


def _validate_scope(root: Path, workspace: Path, command_id: str) -> None:
    if not isinstance(command_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]+", command_id) or command_id in {".", ".."}:
        raise ValueError("invalid sandbox command identity")
    root_r, ws_r = Path(root).resolve(), Path(workspace).resolve()
    if ws_r == root_r:
        raise ValueError("sandbox workspace must be an isolated project directory")
    try:
        relative = project_relative(root_r, ws_r)
    except ValueError as exc:
        raise ValueError("sandbox workspace must be an isolated project directory") from exc
    if not _is_supported_workspace_rel(relative):
        raise ValueError("sandbox workspace is outside supported project roots")


def build_sandbox_session(
    root: Path, workspace: Path, command_id: str, timeout: float, *,
    read_only: bool = False, allow_project_commands: bool = True,
    storage_root_override: str | Path | None = None, runtime_selection: Mapping[str, Any] | None = None,
    check_host_env: bool = True, include_producers: bool = True, ephemeral_in_only: bool = False,
    isolate_migrated_mod: bool = False,
) -> dict[str, Any]:
    """Construct a self-contained in-memory sandbox tool session dictionary."""
    root_r, ws_r = Path(root).resolve(strict=True), Path(workspace).resolve(strict=True)
    _validate_scope(root_r, ws_r, command_id)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("sandbox deadline must be positive and finite")
    from .producer_evidence import producer_hints, producer_registry
    from .shared_environment import static_source_contexts, storage_root, storage_root_context
    from .shared_gradle import shared_layout

    with storage_root_context(storage_root_override):
        eff_storage = str(storage_root())
        eff_allow = bool(allow_project_commands) and (not check_host_env or _fos.environ.get("MODPORT_DENY_NETWORK_TOOLS") != "1")
        session: dict[str, Any] = {
            "root": str(root_r), "workspace": str(ws_r), "command_id": command_id,
            "read_only": bool(read_only), "allow_project_command": eff_allow,
            "deadline_epoch": time.time() + float(timeout), "host_storage_root": eff_storage,
            **({"ephemeral_in_only": True} if ephemeral_in_only else {}),
            **({"isolate_migrated_mod": True} if isolate_migrated_mod else {}),
        }
        if runtime_selection is not None:
            session["target_runtime_selection"] = dict(runtime_selection)
        if include_producers and (prod_roots := producer_registry(root_r)):
            session["producer_evidence_roots"] = prod_roots
            session["producer_evidence_hints"] = producer_hints(root_r, prod_roots)
        try:
            layout = shared_layout(root_r, ws_r)
        except TypeError:
            layout = None
        if layout is not None and getattr(layout, "minecraft_artifacts_root", None) is not None:
            session["source_archive_roots"] = {SOURCE_ARCHIVE_MOUNT: str(layout.minecraft_artifacts_root)}
        if contexts := static_source_contexts(root_r):
            session["source_archive_contexts"] = contexts
            session["source_archive_storage_root"] = eff_storage
    return session


def prepare_sandbox_tool(
    root: Path, workspace: Path, command_id: str, timeout: float, *,
    read_only: bool = False, allow_project_commands: bool = True, runtime_selection: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist a stateless sandbox session descriptor under .modport/sandbox-sessions/ for stdio MCP callers."""
    new = build_sandbox_session(
        root, workspace, command_id, timeout, read_only=read_only,
        allow_project_commands=allow_project_commands, runtime_selection=runtime_selection,
    )
    descriptor = Path(new["root"]) / ".modport" / "sandbox-sessions" / command_id / "session.json"
    if descriptor.is_file():
        prev = json.loads(descriptor.read_text(encoding="utf-8"))
        prev_allow = prev.get("allow_project_command", True)
        if type(prev_allow) is not bool or prev_allow != new["allow_project_command"] or any(prev.get(k) != new[k] for k in ("root", "workspace", "command_id", "read_only")):
            raise ValueError("sandbox tool session identity changed")
        if prev.get("host_storage_root") is not None and prev.get("host_storage_root") != new.get("host_storage_root"):
            raise ValueError("sandbox tool host storage root changed")
        new["deadline_epoch"] = min(float(prev["deadline_epoch"]), float(new["deadline_epoch"]))
    atomic_publish_file(descriptor, json.dumps(new, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    from .platform_runtime import trusted_mcp_argv

    return {"modport_sandbox": {
        "type": "local", "command": trusted_mcp_argv("modport.opencode_shell_mcp", Path(__file__).resolve().parents[1], descriptor),
        "environment": {}, "enabled": True, "timeout": max(1000, math.ceil(float(timeout) * 1000)),
    }}


def execute_workspace_tool(rt_ctx: Any, workspace: Path, tool_name: str, arguments: Mapping[str, Any] | None = None, *, agent: str = "") -> dict[str, Any]:
    """Stateless AgentApp custom-tool dispatcher operating directly on the bound ephemeral workspace."""
    is_sup = agent == "supervisor"
    if tool_name == "retrieve_producer_evidence" and not is_sup:
        raise PermissionError("retrieve_producer_evidence is restricted to supervisor; stage roles must declare consumed_artifacts")
    root, ws = Path(rt_ctx.run_dir).resolve(), Path(workspace).resolve()
    rem = (float(rt_ctx.deadline_epoch) - time.time()) if rt_ctx.deadline_epoch is not None else float(MAX_COMMAND_SECONDS)
    if rem <= 0:
        raise TimeoutError("run wall-clock deadline is exhausted")
    read_only = agent in _READ_ONLY_ROLES
    is_probe_adapter = agent == "probe_adapter"
    session = build_sandbox_session(
        root, ws, command_id=f"agent-{agent or 'role'}", timeout=max(0.1, rem),
        read_only=read_only, allow_project_commands=(not read_only and not is_probe_adapter),
        storage_root_override=rt_ctx.storage_root, runtime_selection=rt_ctx.runtime_selection,
        check_host_env=False, include_producers=is_sup, ephemeral_in_only=not is_sup,
        isolate_migrated_mod=is_probe_adapter,
    )
    if rt_ctx.deadline_epoch is not None:
        session["deadline_epoch"] = float(rt_ctx.deadline_epoch)
    res = call_sandbox_tool_inprocess(session, tool_name, arguments)
    if res.get("isError") and tool_name not in {"run_project_command", "compile_artifact_harness"}:
        raise RuntimeError(str(res.get("error") or "workspace tool failed"))
    return dict(res.get("value") or res)


def _optional_java_home(root: Path) -> Path | None:
    from .handlers import _locked_java_home

    try:
        return Path(_locked_java_home(root))
    except (OSError, ValueError, KeyError, RuntimeError):
        return None


def _compile_artifact_harness(session: Mapping[str, Any], arguments: Mapping[str, Any]) -> dict[str, Any]:
    from .handlers import _sandboxed_build_command
    from .shared_environment import storage_root_context
    from .target_runtime import clear_pending_runtime_tx

    if set(arguments) - {"timeout_seconds"}:
        raise ValueError("artifact compilation accepts only timeout_seconds")
    timeout = arguments.get("timeout_seconds", MAX_COMMAND_SECONDS)
    if type(timeout) is not int or not 1 <= timeout <= MAX_COMMAND_SECONDS:
        raise ValueError("artifact compiler timeout is outside the host bound")
    if float(session["deadline_epoch"]) - time.time() <= 0:
        raise TimeoutError("assignment deadline is exhausted")
    root, workspace = Path(session["root"]), Path(session["workspace"])
    _validate_scope(root, workspace, str(session["command_id"]))
    call_deadline = min(float(session["deadline_epoch"]), time.time() + timeout)
    args = ["bash", "/workspace/gradlew", "--no-daemon"]
    if (root / "artifacts/dependency-repository.init.gradle").is_file():
        args += ["--init-script", "/modport-dependency.init.gradle"]
    if init_script := (session.get("artifact_init_script") or ((session.get("options") or {}).get("artifact_init_script"))):
        args += ["--init-script", f"/modport-wiring/{Path(str(init_script)).name}"]
    args += ["compileJava", "compileTestJava"]
    with storage_root_context(session.get("host_storage_root")):
        try:
            java_home = Path(session["java_home"]) if session.get("java_home") else _optional_java_home(root)
            argv = _sandboxed_build_command(root, workspace, args, java_home=java_home, cache_name="target-contract-gradle-cache", _defer_shared_lease=True)
            from .shared_gradle import leased_build

            argv = leased_build(root, workspace, argv, owner=session.get("shared_environment_owner"))
        except BaseException:
            clear_pending_runtime_tx()
            raise
    rem = call_deadline - time.time()
    if rem <= 0:
        raise TimeoutError("assignment deadline exhausted during compiler preparation")
    cleanup_reserve = min(5.0, rem * 0.1) if rem > 1.0 else (rem * 0.25)
    eff_work = max(0.05, min(float(timeout), rem - cleanup_reserve))
    cleanup_timeout = min(5.0, max(cleanup_reserve, rem - eff_work))
    result = _bounded_command(argv, workspace, eff_work, cleanup_timeout=cleanup_timeout, cleanup_deadline_epoch=call_deadline)
    result.update(acceptance_evidence=False, tasks=["compileJava", "compileTestJava"])
    out_file = workspace / ".modport" / "tool-runs" / f"artifact-compile-{uuid4().hex}.json"
    atomic_publish_file(out_file, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return {**result, "artifact_path": out_file.relative_to(workspace).as_posix()}


def _response(rpc_id: Any, *, result: Any = None, error: Mapping[str, Any] | None = None) -> None:
    val = {"jsonrpc": "2.0", "id": rpc_id, **({"result": result} if error is None else {"error": dict(error)})}
    sys.stdout.write(json.dumps(val, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _tool_result(value: Mapping[str, Any], *, failed: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}], "structuredContent": dict(value), "isError": failed}


def _normalize_wrapper_command_lead(command: str) -> str:
    return re.sub(
        r"^(\s*(?:(?:sh|/bin/sh|bash|/bin/bash)\s+)?)\.\\(gradlew(?:\.bat)?)(?=\s|$)",
        r"\1./\2",
        command,
    )


def _direct_gradle_wrapper(command: str) -> bool:
    if re.search(r"[;&|<>`$\r\n]", command):
        return False
    normalized = _normalize_wrapper_command_lead(command)
    try:
        words = shlex.split(normalized)
    except ValueError:
        return False
    if not words:
        return False
    wrapper = {"./gradlew", "/workspace/gradlew", "./gradlew.bat", "/workspace/gradlew.bat", "gradlew.bat"}
    return words[0] in wrapper or (
        len(words) >= 2
        and words[0] in {"sh", "/bin/sh", "bash", "/bin/bash"}
        and words[1] in (wrapper | {"gradlew"})
    )


def _build_project_command_args(command: str, *, has_shared_launcher: bool = False) -> list[str]:
    """Route Gradle wrapper invocations through the host shared launcher and -Xmaxerrs init script."""
    if _direct_gradle_wrapper(command):
        words = shlex.split(_normalize_wrapper_command_lead(command))
        if words[0] in {"sh", "/bin/sh", "bash", "/bin/bash"}:
            words = words[1:]
        return ["bash", "/workspace/gradlew", *words[1:]]
    if has_shared_launcher:
        rewritten = re.sub(
            r"(^|(?:&&|\|\||[;|(])\s*)(?:(?:sh|bash|/bin/sh|/bin/bash)\s+)?(?:(?:\./|\.\\|/workspace/)gradlew(?:\.bat)?|gradlew\.bat)(?=\s|$)",
            r"\1python3 /modport-storage-support/gradle-launch.py -- /workspace/gradlew",
            command,
        )
        return ["/bin/sh", "-lc", rewritten]
    return ["/bin/sh", "-lc", command]


def _run(session: Mapping[str, Any], command: str, timeout_seconds: int) -> dict[str, Any]:
    root, workspace = Path(session["root"]), Path(session["workspace"])
    if not root.is_dir() or root.is_symlink() or root.resolve() != root or not workspace.is_dir() or workspace.is_symlink() or workspace.resolve() != workspace:
        raise ValueError("sandbox tool workspace identity is invalid")
    _validate_scope(root, workspace, str(session["command_id"]))
    if not isinstance(command, str) or not command or "\x00" in command or len(command) > 20000:
        raise ValueError("command must be a bounded non-empty string")
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= MAX_COMMAND_SECONDS:
        raise ValueError(f"timeout_seconds must be between 1 and {MAX_COMMAND_SECONDS}")
    remaining = float(session["deadline_epoch"]) - time.time()
    if remaining <= 0:
        raise TimeoutError("assignment deadline is exhausted")
    actual_timeout = min(float(timeout_seconds), remaining)
    command_deadline = time.monotonic() + actual_timeout
    if min(command_deadline - time.monotonic(), float(session["deadline_epoch"]) - time.time()) <= 0:
        raise TimeoutError("project command deadline exhausted before sandbox execution")
    from .handlers import _sandboxed_build_command
    from .shared_environment import storage_root_context
    from .target_runtime import clear_pending_runtime_tx

    writer_env = {"MODPORT_EXECUTION_ID": str(session["command_id"]), "MODPORT_EVIDENCE_NONCE": token_hex(32)}
    op_ctx: dict[str, Any] = {
        "run_dir": str(root),
        "command_id": str(session["command_id"]),
        "stage_id": str(session.get("stage_id") or ("code_review" if session.get("read_only") else "coder")),
        "options": {
            "deadline_epoch": float(session["deadline_epoch"]),
            **({"target_runtime_selection": dict(session["target_runtime_selection"])} if session.get("target_runtime_selection") else {}),
        },
    }
    execution_id = uuid4().hex
    setup_error: dict[str, Any] | None = None
    try:
        with storage_root_context(session.get("host_storage_root")):
            from .shared_gradle import leased_build, shared_layout

            try:
                has_shared = shared_layout(root, workspace, op_ctx) is not None
            except (TypeError, ValueError, OSError):
                has_shared = False
            cmd_args = _build_project_command_args(command, has_shared_launcher=has_shared)
            java_home = Path(session["java_home"]) if session.get("java_home") else _optional_java_home(root)
            argv = _sandboxed_build_command(
                root, workspace, cmd_args, environment=writer_env,
                readonly_workspace=bool(session.get("read_only")), timeout_seconds=actual_timeout,
                java_home=java_home, operation=op_ctx, _defer_shared_lease=True,
            )
            if argv and (Path(argv[0]).name == "bwrap" or "--spec" in argv or session.get("shared_environment_owner") or session.get("target_runtime_selection")):
                argv = leased_build(
                    root, workspace, argv, op_ctx,
                    owner=session.get("shared_environment_owner"),
                    execution_id=str(session["command_id"]),
                )
    except (ValueError, OSError) as exc:
        clear_pending_runtime_tx()
        setup_error = {"exit_code": 1, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}", "timed_out": False, "stdout_truncated": False, "stderr_truncated": False}
    except BaseException:
        clear_pending_runtime_tx()
        raise

    if setup_error is not None:
        output = setup_error
    else:
        rem_to_deadline = float(session["deadline_epoch"]) - time.time()
        if rem_to_deadline <= 0:
            raise TimeoutError("project command deadline exhausted before sandbox execution")
        cleanup_reserve = min(5.0, rem_to_deadline * 0.1) if rem_to_deadline > 1.0 else (rem_to_deadline * 0.25)
        actual_timeout = min(command_deadline - time.monotonic(), max(0.05, rem_to_deadline - cleanup_reserve))
        if actual_timeout <= 0:
            raise TimeoutError("project command deadline exhausted before sandbox execution")
        cleanup_timeout = min(5.0, max(cleanup_reserve, float(session["deadline_epoch"]) - time.time() - actual_timeout))
        output = _bounded_command(argv, workspace, actual_timeout, cleanup_timeout=cleanup_timeout, cleanup_deadline_epoch=float(session["deadline_epoch"]))
    from .telemetry import redact

    redacted_cmd = redact(command)
    record: dict[str, Any] = {
        "execution_id": execution_id, "request_command_id": session["command_id"],
        "command_redacted": redacted_cmd[:4000], "command_truncated": len(redacted_cmd) > 4000,
        "workspace": str(project_relative(root, workspace)), "timeout_seconds": actual_timeout,
        "execution_nonce": writer_env["MODPORT_EVIDENCE_NONCE"], **output,
    }
    tool_dir = root / ".modport" / "tool-runs" / str(session["command_id"])
    receipt_file = tool_dir / f"{execution_id}.json"
    rel_artifact = receipt_file.relative_to(root).as_posix()
    atomic_publish_file(receipt_file, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    try:
        atomic_publish_file(
            tool_dir / "latest-receipt.json",
            json.dumps({"schema_version": 1, "command_id": session["command_id"], "receipt": receipt_file.name}, indent=2) + "\n",
        )
        marker_written = True
    except OSError:
        marker_written = False
    return {"artifact_path": rel_artifact, "activity_marker_written": marker_written, **record}


def _read_bounded_fd_slice(base_dir: Path, relative: Path, offset: int, limit: int, deadline_epoch: float) -> tuple[bytes, int, str]:
    if not relative.parts or any(part in {".", ".."} for part in relative.parts):
        raise ValueError("artifact path is unsafe")
    if time.time() >= deadline_epoch:
        raise TimeoutError("assignment deadline is exhausted")
    dir_flags = _fos.O_RDONLY | _fos.O_DIRECTORY | _fos.O_NOFOLLOW | _fos.O_CLOEXEC
    file_flags = _fos.O_RDONLY | _fos.O_NOFOLLOW | _fos.O_CLOEXEC
    with ExitStack() as stack:
        desc = _fos.open(base_dir, dir_flags)
        stack.callback(_fos.close, desc)
        for comp in relative.parts[:-1]:
            desc = _fos.open(comp, dir_flags, dir_fd=desc)
            stack.callback(_fos.close, desc)
        src = _fos.open(relative.parts[-1], file_flags, dir_fd=desc)
        stack.callback(_fos.close, src)
        st = _fos.fstat(src)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError("artifact must be a regular, unlinked file")
        total = st.st_size
        if offset > total:
            raise ValueError("artifact offset exceeds file size")
        chunk = _fos.pread(src, limit, offset)
        try:
            content = chunk.decode("utf-8")
        except UnicodeDecodeError as exc:
            if offset + len(chunk) < total and exc.reason == "unexpected end of data" and exc.end == len(chunk):
                if exc.start == 0:
                    raise ValueError("artifact limit is too small for the next UTF-8 character") from exc
                chunk = chunk[:exc.start]
                content = chunk.decode("utf-8")
            else:
                content = chunk.decode("utf-8", errors="replace")
    if time.time() >= deadline_epoch:
        raise TimeoutError("assignment deadline exhausted while reading artifact")
    return chunk, total, content


def _read_run_artifact(session: Mapping[str, Any], path: str, offset: int = 0, limit: int = 65536) -> dict[str, Any]:
    """Read a bounded UTF-8 slice from materialized .modport/in/ or Run artifacts/."""
    root = Path(session["root"])
    ws = Path(session["workspace"]) if session.get("workspace") else None
    if not root.is_dir() or root.is_symlink() or root.resolve() != root:
        raise ValueError("Run artifact root is unsafe")
    if not isinstance(path, str) or not path or "\x00" in path or len(path) > 8192:
        raise ValueError("artifact path must be a bounded non-empty string")
    if type(offset) is not int or offset < 0:
        raise ValueError("artifact offset must be nonnegative")
    if type(limit) is not int or not 1 <= limit <= 131072:
        raise ValueError("artifact limit must be between 1 and 131072 bytes")
    p_obj = Path(path)
    if ws is not None and ws.is_dir() and not ws.is_symlink() and ws.resolve() == ws:
        dot_modport = ws / ".modport"
        raw_in_dir = dot_modport / "in"
        if dot_modport.is_symlink() or raw_in_dir.is_symlink():
            raise ValueError("workspace .modport/in artifact root must not be a symlink")
        if raw_in_dir.is_dir() and raw_in_dir.resolve() == raw_in_dir and raw_in_dir.is_relative_to(ws):
            in_dir = raw_in_dir
            cand = p_obj if p_obj.is_absolute() else (ws / p_obj if p_obj.parts[:2] == (".modport", "in") else in_dir / p_obj)
            ws_target = cand.resolve()
            if ws_target.is_relative_to(in_dir) and ws_target.exists():
                rel = ws_target.relative_to(in_dir)
                chunk, total, content = _read_bounded_fd_slice(in_dir, rel, offset, limit, float(session["deadline_epoch"]))
                return {"path": (Path(".modport/in") / rel).as_posix(), "offset": offset, "next_offset": offset + len(chunk), "total_bytes": total, "content_utf8": content}
    if session.get("ephemeral_in_only"):
        raise ValueError("role artifact reads are confined to declared .modport/in/ consumed_artifacts")
    artifacts = root / "artifacts"
    if not artifacts.is_dir() or artifacts.is_symlink() or artifacts.resolve() != artifacts:
        raise ValueError("Run artifact root is unsafe")
    target = p_obj if p_obj.is_absolute() else root / p_obj
    if not target.is_relative_to(artifacts):
        raise ValueError("artifact path is outside the Run evidence")
    rel = target.relative_to(artifacts)
    chunk, total, content = _read_bounded_fd_slice(artifacts, rel, offset, limit, float(session["deadline_epoch"]))
    return {"path": project_relative(root, target).as_posix(), "offset": offset, "next_offset": offset + len(chunk), "total_bytes": total, "content_utf8": content}


def _source_read_deadline(session: Mapping[str, Any]):
    deadline = session["deadline_epoch"]
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        raise ValueError("source reader requires a finite assignment deadline")
    until, mono_until = min(float(deadline), time.time() + 5.0), time.monotonic() + 5.0

    def check() -> None:
        if time.time() >= until or time.monotonic() >= mono_until:
            raise TimeoutError("source archive read deadline exhausted")

    check()
    return check


def _source_virtual_path(value: str) -> PurePosixPath:
    if (not isinstance(value, str) or not value or len(value) > 8192 or any(ord(ch) < 32 for ch in value)
            or "\\" in value or not value.startswith("/") or value.startswith("//") or any(part in {".", "..", ""} for part in value.split("/")[1:])):
        raise ValueError("source archive path must be a canonical virtual mount path")
    p = PurePosixPath(value)
    if not p.is_relative_to(SOURCE_ARCHIVE_MOUNT):
        raise ValueError("source archive path is outside the declared source mount")
    return p.relative_to(SOURCE_ARCHIVE_MOUNT)


def _source_archive_name(value: str) -> bool:
    return value.endswith(("-sources.jar", "-sources.zip"))


@contextmanager
def _source_directory(path: Path):
    p = Path(path)
    if not p.is_absolute() or ".." in p.parts:
        raise ValueError("source archive root must be an absolute contained path")
    flags = _fos.O_RDONLY | _fos.O_DIRECTORY | _fos.O_NOFOLLOW | _fos.O_CLOEXEC
    with ExitStack() as stack:
        desc = _fos.open(p.anchor, flags)
        stack.callback(_fos.close, desc)
        for part in p.parts[1:]:
            desc = _fos.open(part, flags, dir_fd=desc)
            stack.callback(_fos.close, desc)
        yield desc


class _SourceArchiveFile:
    def __init__(self, stream: Any, size: int, check: Any) -> None:
        self.stream, self.size, self.check = stream, size, check

    def tell(self) -> int:
        return self.stream.tell()

    def seek(self, offset: int, whence: int = 0) -> int:
        self.check()
        pos = offset if whence == 0 else (self.tell() + offset if whence == 1 else (self.size + offset if whence == 2 else -1))
        if whence not in (0, 1, 2) or not 0 <= pos <= self.size:
            raise ValueError("source archive offset is outside the file")
        return self.stream.seek(pos)

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = self.size - self.tell()
        if size > MAX_SOURCE_DIRECTORY_BYTES + 65557:
            raise ValueError("source archive metadata exceeds byte bound")
        result = bytearray()
        while len(result) < size:
            self.check()
            if not (chunk := self.stream.read(min(65536, size - len(result)))):
                break
            result.extend(chunk)
        self.check()
        return bytes(result)


def _source_zip_directory(source: _SourceArchiveFile) -> zipfile.ZipFile:
    source.seek(max(0, source.size - 65557))
    tail = source.read()
    index = tail.rfind(b"PK\x05\x06")
    if index < 0 or index + 22 > len(tail):
        raise ValueError("source archive has no bounded ZIP directory")
    _, disk, dir_disk, disk_count, count, size, offset, comment = struct.unpack_from("<4s4H2IH", tail, index)
    if (disk or dir_disk or disk_count != count or count == 65535 or count > MAX_SOURCE_ARCHIVE_ENTRIES
            or size > MAX_SOURCE_DIRECTORY_BYTES or offset + size > source.size - len(tail) + index or index + 22 + comment != len(tail)):
        raise ValueError("source archive ZIP directory exceeds bounds or uses unsupported disks/ZIP64")
    archive = zipfile.ZipFile(source)
    if len(archive.infolist()) > MAX_SOURCE_ARCHIVE_ENTRIES:
        archive.close()
        raise ValueError("source archive has too many members")
    return archive


def _source_member_name(name: str) -> str:
    if (not isinstance(name, str) or not name or len(name) > 8192 or name.startswith("/") or "\\" in name
            or any(ord(ch) < 32 for ch in name) or any(part in {"", ".", ".."} for part in name.rstrip("/").split("/"))):
        raise ValueError("source archive member name is unsafe")
    return name


def _decode_utf8_slice(raw_chunk: bytes, *, has_more: bool) -> tuple[bytes, str]:
    try:
        return raw_chunk, raw_chunk.decode("utf-8")
    except UnicodeDecodeError as exc:
        if has_more and exc.reason == "unexpected end of data" and exc.end == len(raw_chunk):
            if exc.start == 0:
                raise ValueError("source limit is too small for the next UTF-8 character") from exc
            trimmed = raw_chunk[: exc.start]
            return trimmed, trimmed.decode("utf-8")
        raise ValueError("source archive slice is not UTF-8 at this offset") from exc


def _validate_source_slice_bounds(offset: int, limit: int | None, *, has_member: bool) -> int:
    if type(offset) is not int or offset < 0:
        raise ValueError("source archive offset must be nonnegative")
    if limit is None:
        limit = 65536 if has_member else 100
    maximum = 131072 if has_member else 200
    if type(limit) is not int or not 1 <= limit <= maximum:
        raise ValueError(f"source archive limit must be between 1 and {maximum}")
    return limit


def _source_member_slice(source: _SourceArchiveFile, info: zipfile.ZipInfo, offset: int, limit: int) -> dict[str, Any]:
    if (info.is_dir() or stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1 or info.compress_type not in (0, 8)
            or info.file_size > MAX_SOURCE_MEMBER_BYTES or info.compress_size > MAX_SOURCE_MEMBER_BYTES or offset > info.file_size):
        raise ValueError("source archive member is not a bounded readable source file")
    source.seek(info.header_offset)
    header = source.read(30)
    if len(header) != 30:
        raise ValueError("source archive local header is truncated")
    sig, _, flags, method, _, _, _, _, _, name_bytes, extra_bytes = struct.unpack("<4s5H3I2H", header)
    if sig != b"PK\x03\x04" or flags & 1 or method != info.compress_type:
        raise ValueError("source archive local header is invalid")
    if source.read(name_bytes).decode("utf-8" if flags & 0x800 else "cp437") != info.orig_filename:
        raise ValueError("source archive member header differs from its directory name")
    source.seek(extra_bytes, 1)
    if source.tell() + info.compress_size > source.size:
        raise ValueError("source archive compressed member is truncated")
    if method == 0 and info.compress_size != info.file_size:
        raise ValueError("stored source member size is invalid")
    end, produced, remaining = min(info.file_size, offset + limit), 0, info.compress_size
    result, decoder, pending = bytearray(), (zlib.decompressobj(-15) if method == 8 else None), b""
    while produced < end:
        source.check()
        if not pending:
            if remaining <= 0 or not (pending := source.read(min(65536, remaining))):
                raise ValueError("source archive compressed member is truncated")
            remaining -= len(pending)
        if decoder is None:
            chunk, pending = pending[: end - produced], b""
        else:
            chunk = decoder.decompress(pending, min(65536, end - produced))
            pending = decoder.unconsumed_tail
            if decoder.eof and produced + len(chunk) < end:
                raise ValueError("source archive member ended before its declared size")
        result.extend(chunk[max(0, offset - produced) :])
        produced += len(chunk)
    raw_chunk, content = _decode_utf8_slice(bytes(result), has_more=(end < info.file_size))
    source.check()
    return {"member": info.filename, "offset": offset, "next_offset": offset + len(raw_chunk), "total_bytes": info.file_size, "content_utf8": content}


def _read_original_mod_git_source(
    session: Mapping[str, Any],
    check: Any,
    *,
    path: str,
    member: str | None,
    q_needle: str,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    """Read bounded file listings or UTF-8 slices from the locked original mod commit in repo.git."""
    root_raw = session.get("root")
    if not isinstance(root_raw, str) or not root_raw:
        raise ValueError("locked original mod source commit is unavailable in this Run")
    root_p = Path(root_raw).resolve()
    src_meta_path = root_p / "artifacts" / "source.json"
    if not root_p.is_dir() or not src_meta_path.is_file() or src_meta_path.is_symlink():
        raise ValueError("locked original mod source commit is unavailable in this Run")
    try:
        src_doc = json.loads(src_meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("locked original mod source commit is unavailable in this Run") from exc
    if not isinstance(src_doc, Mapping):
        raise ValueError("locked original mod source commit is unavailable in this Run")
    source_commit = str(src_doc.get("source_commit") or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40}", source_commit):
        raise ValueError("locked original mod source commit is unavailable in this Run")
    from .sdk_compat import sdk_state_dir

    repo_git = sdk_state_dir(root_p) / ".sdk" / "git" / "repo.git"
    if not repo_git.is_dir() or repo_git.is_symlink():
        raise ValueError("locked original mod source commit is unavailable in this Run")

    provenance = {
        k: str(src_doc[k])
        for k in ("source_minecraft", "source_loader", "source_loader_version")
        if src_doc.get(k)
    }
    req_path = root_p / "request.json"
    if len(provenance) < 3 and req_path.is_file() and not req_path.is_symlink():
        try:
            req_doc = json.loads(req_path.read_text(encoding="utf-8"))
            if isinstance(req_doc, Mapping):
                for k in ("source_minecraft", "source_loader", "source_loader_version"):
                    if k not in provenance and req_doc.get(k):
                        provenance[k] = str(req_doc[k])
        except (OSError, json.JSONDecodeError):
            pass

    evidence = {
        "kind": "locked_original_mod_source",
        "mount": SOURCE_ARCHIVE_MOUNT,
        "path": path,
        "context": "original",
        "source_kind": "mod",
        "source_commit": source_commit,
        "stack": provenance,
        "read_only": True,
    }
    check()
    run_extra = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if _fos.name == "nt" else {}
    if member is None:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo_git), "ls-tree", "-r", "--long", "-z", source_commit],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5.0,
            check=False,
            **run_extra,
        )
        check()
        if proc.returncode != 0:
            raise ValueError("unable to list locked original mod source commit")
        filtered: list[tuple[str, int]] = []
        for raw_rec in proc.stdout.split(b"\x00"):
            if not raw_rec:
                continue
            rec = raw_rec.decode("utf-8", errors="replace")
            meta, sep, fname = rec.partition("\t")
            if not sep:
                continue
            parts = meta.split()
            if len(parts) < 4:
                continue
            mode, obj_type, _oid, size_str = parts[0], parts[1], parts[2], parts[3]
            if obj_type != "blob" or mode not in {"100644", "100755"}:
                continue
            try:
                _source_member_name(fname)
                file_size = int(size_str)
            except ValueError:
                continue
            if q_needle and q_needle not in fname.lower():
                continue
            filtered.append((fname, file_size))
        if offset > len(filtered):
            raise ValueError("source archive listing offset exceeds member count")
        rows: list[dict[str, Any]] = []
        out_bytes = 0
        for fname, file_size in filtered[offset : offset + limit]:
            check()
            row = {"member": fname, "total_bytes": file_size, "directory": False}
            rb = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
            if out_bytes + rb > 131072:
                break
            rows.append(row)
            out_bytes += rb
        check()
        return {
            **evidence,
            "members": rows,
            "offset": offset,
            "next_offset": offset + len(rows),
            "total_members": len(filtered),
            "has_more": offset + len(rows) < len(filtered),
        }

    _source_member_name(member)
    ls_proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_git), "ls-tree", "--long", "-z", source_commit, "--", member],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=5.0,
        check=False,
        **run_extra,
    )
    check()
    if ls_proc.returncode != 0:
        raise ValueError("unable to inspect locked original mod source member")
    matched_size: int | None = None
    match_count = 0
    for raw_rec in ls_proc.stdout.split(b"\x00"):
        if not raw_rec:
            continue
        rec = raw_rec.decode("utf-8", errors="replace")
        meta, sep, fname = rec.partition("\t")
        if not sep or fname != member:
            continue
        parts = meta.split()
        if len(parts) < 4:
            continue
        mode, obj_type, _oid, size_str = parts[0], parts[1], parts[2], parts[3]
        if obj_type != "blob" or mode not in {"100644", "100755"}:
            continue
        try:
            matched_size = int(size_str)
            match_count += 1
        except ValueError:
            continue
    if match_count != 1 or matched_size is None or not 0 <= matched_size <= MAX_SOURCE_MEMBER_BYTES or offset > matched_size:
        raise ValueError("original mod source member is missing or not a bounded regular file")
    cat_proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_git), "cat-file", "blob", f"{source_commit}:{member}"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=5.0,
        check=False,
        **run_extra,
    )
    check()
    if cat_proc.returncode != 0:
        raise ValueError("unable to read original mod source member")
    raw_all = cat_proc.stdout
    total_bytes = len(raw_all)
    if total_bytes > MAX_SOURCE_MEMBER_BYTES or offset > total_bytes:
        raise ValueError("original mod source member is missing or not a bounded regular file")
    end = min(total_bytes, offset + limit)
    raw_chunk, content = _decode_utf8_slice(raw_all[offset:end], has_more=(end < total_bytes))
    check()
    return {
        **evidence,
        "member": member,
        "offset": offset,
        "next_offset": offset + len(raw_chunk),
        "total_bytes": total_bytes,
        "content_utf8": content,
    }


def _read_source_archive(
    session: Mapping[str, Any], path: str, member: str | None = None, offset: int = 0,
    limit: int | None = None, context: str = "target", source_kind: str = "platform",
    query: str | None = None,
) -> dict[str, Any]:
    check = _source_read_deadline(session)
    relative = _source_virtual_path(path)
    if query is not None and (not isinstance(query, str) or len(query) > 512 or "\x00" in query):
        raise ValueError("source archive query must be a bounded string")
    q_needle = query.strip().lower() if query else ""
    if context not in {"original", "target"}:
        raise ValueError("source context must be original or target")
    if source_kind not in {"platform", "loader", "mod"}:
        raise ValueError("source_kind must be platform, loader, or mod")
    if (session.get("isolate_migrated_mod") or session.get("command_id") == "agent-probe_adapter") and (
        source_kind == "mod" or context == "original"
    ):
        raise PermissionError("probe_adapter is isolated from migrated mod and original source context")
    if source_kind == "mod":
        if context != "original":
            raise ValueError("source_kind 'mod' requires context='original'")
        if relative.parts:
            raise ValueError("original mod source reads require path='/modport-minecraft-artifacts'")
        eff_limit = _validate_source_slice_bounds(offset, limit, has_member=(member is not None))
        return _read_original_mod_git_source(
            session,
            check,
            path=path,
            member=member,
            q_needle=q_needle,
            offset=offset,
            limit=eff_limit,
        )
    contexts = session.get("source_archive_contexts")
    provenance: dict[str, Any] = {}
    selected: Mapping[str, Any] | None = None
    candidate_roots: list[Path] = []
    if contexts is not None:
        if not isinstance(contexts, Mapping) or not set(contexts) <= {"original", "target"}:
            raise ValueError("invalid locked source archive contexts")
        selected = contexts.get(context)
        if not isinstance(selected, Mapping) or not isinstance(selected.get("root"), str):
            raise ValueError(f"no locked {context} source context is declared")
        root_key = "root" if source_kind == "platform" else "loader_sources_root"
        if not isinstance(selected.get(root_key), str):
            raise ValueError(f"no locked {context} {source_kind} source context is declared")
        src_root = Path(selected[root_key])
        candidate_roots.append(src_root)
        if context == "target" and source_kind == "platform":
            if isinstance(selected.get("project_artifacts_root"), str):
                candidate_roots.append(Path(selected["project_artifacts_root"]))
            ws_str = session.get("workspace")
            if isinstance(ws_str, str) and ws_str:
                ws_root_p = Path(ws_str)
                for rel_sub in ("build/minecraft-artifacts", "build/moddev/artifacts"):
                    candidate_roots.append(ws_root_p / rel_sub)
        provenance = {k: selected[k] for k in ("minecraft", "loader", "loader_version")}
    else:
        roots = session.get("source_archive_roots")
        if context != "target" or source_kind != "platform" or not isinstance(roots, Mapping) or set(roots) != {SOURCE_ARCHIVE_MOUNT} or not isinstance(roots[SOURCE_ARCHIVE_MOUNT], str):
            raise ValueError("no locked source archive mount is declared for this session")
        src_root = Path(roots[SOURCE_ARCHIVE_MOUNT])
        candidate_roots.append(src_root)
    existing_roots = [r for r in dict.fromkeys(candidate_roots) if r.exists() or r.is_symlink()]
    if not existing_roots:
        if context == "original" and source_kind == "platform" and (selected or {}).get("loader") not in {"forge", "neoforge"}:
            suffix = "; standalone original source archive preparation supports Forge and NeoForge only — inspect the checked-out workspace and locked target sources (context='target') instead"
        else:
            suffix = (
                "; use prepare_source_archive, then repeat the original platform read" if (context == "original" and source_kind == "platform")
                else ("; inspect the original platform archive with source_kind platform for embedded hook helpers, events and listeners" if (context == "original" and source_kind == "loader")
                      else "; the exact locked target sources are unavailable in this host cache")
            )
        raise ValueError(f"locked {context} {source_kind} source text is not prepared{suffix}")
    limit = _validate_source_slice_bounds(offset, limit, has_member=(member is not None))
    evidence = {"kind": "locked_source_archive", "mount": SOURCE_ARCHIVE_MOUNT, "path": path, "context": context, "source_kind": source_kind, "stack": provenance, "read_only": True}
    if not relative.parts:
        if member is not None:
            raise ValueError("source member reads require an archive path")
        found: list[dict[str, Any]] = []
        seen_rel_paths: set[str] = set()
        visited = matched = out_bytes = 0

        def scan(directory: int, prefix: PurePosixPath, depth: int) -> bool:
            nonlocal visited, matched, out_bytes
            check()
            if depth > 20:
                raise ValueError("source archive discovery exceeds directory depth bound")
            entries: list[str] = []
            with _fos.scandir(directory) as it:
                for ent in it:
                    check()
                    visited += 1
                    if visited > MAX_SOURCE_ARCHIVE_ENTRIES:
                        raise ValueError("source archive discovery exceeds entry bound")
                    entries.append(ent.name)
            for name in sorted(entries):
                check()
                st = _fos.stat(name, dir_fd=directory, follow_symlinks=False)
                virt = prefix / name
                if stat.S_ISDIR(st.st_mode):
                    sub = _fos.open(name, _fos.O_RDONLY | _fos.O_DIRECTORY | _fos.O_NOFOLLOW | _fos.O_CLOEXEC, dir_fd=directory)
                    try:
                        if scan(sub, virt, depth + 1):
                            return True
                    finally:
                        _fos.close(sub)
                elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and _source_archive_name(name):
                    virt_str = virt.as_posix()
                    if virt_str in seen_rel_paths:
                        continue
                    seen_rel_paths.add(virt_str)
                    if q_needle and q_needle not in virt_str.lower():
                        continue
                    matched += 1
                    if matched <= offset:
                        continue
                    row = {"path": (PurePosixPath(SOURCE_ARCHIVE_MOUNT) / virt).as_posix(), "archive_bytes": st.st_size}
                    rb = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
                    if len(found) >= limit or out_bytes + rb > 131072:
                        return True
                    found.append(row)
                    out_bytes += rb
            return False

        more = False
        for cand_root in existing_roots:
            with _source_directory(cand_root) as dir_fd:
                if scan(dir_fd, PurePosixPath(), 0):
                    more = True
                    break
        check()
        if offset > matched:
            raise ValueError("source archive discovery offset exceeds archive count")
        return {**evidence, "archives": found, "offset": offset, "next_offset": offset + len(found), "has_more": more}
    if not _source_archive_name(relative.name):
        raise ValueError("only -sources.jar or -sources.zip archives are readable")
    if member is not None:
        _source_member_name(member)
    from .platform_files import safe_open

    chosen_root = next(
        (
            r
            for r in existing_roots
            if r.is_symlink() or (r / Path(*relative.parts)).exists() or (r / Path(*relative.parts)).is_symlink()
        ),
        existing_roots[0],
    )
    desc = safe_open(chosen_root, Path(*relative.parts), _fos.O_RDONLY | _fos.O_NONBLOCK)
    with _fos.fdopen(desc, "rb") as stream:
        size = _fos.fstat(stream.fileno()).st_size
        if not 0 < size <= MAX_SOURCE_ARCHIVE_BYTES:
            raise ValueError("source archive exceeds file byte bound")
        source = _SourceArchiveFile(stream, size, check)
        with _source_zip_directory(source) as archive:
            entries = archive.infolist()
            if member is None:
                filtered_entries = [i for i in entries if not q_needle or q_needle in i.filename.lower()]
                if offset > len(filtered_entries):
                    raise ValueError("source archive listing offset exceeds member count")
                rows: list[dict[str, Any]] = []
                out_bytes = 0
                for info in filtered_entries[offset : offset + limit]:
                    check()
                    _source_member_name(info.orig_filename)
                    _source_member_name(info.filename)
                    row = {"member": info.filename, "total_bytes": info.file_size, "directory": info.is_dir()}
                    rb = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
                    if out_bytes + rb > 131072:
                        break
                    rows.append(row)
                    out_bytes += rb
                val = {"members": rows, "offset": offset, "next_offset": offset + len(rows), "total_members": len(filtered_entries), "has_more": offset + len(rows) < len(filtered_entries)}
            else:
                matches = [i for i in entries if i.filename == member]
                if len(matches) != 1:
                    raise ValueError("source member is missing or has duplicate archive entries")
                _source_member_name(matches[0].orig_filename)
                val = _source_member_slice(source, matches[0], offset, limit)
    check()
    return {**evidence, "archive_bytes": size, **val}


def _format_head_tail_stream(
    head_buf: bytes | bytearray,
    tail_buf: bytes | bytearray,
    total_size: int,
    stream_name: str,
    *,
    limit: int = 32768,
    head_limit: int = 16384,
    tail_limit: int = 16384,
) -> str:
    if total_size <= limit:
        return bytes(tail_buf).decode("utf-8", errors="replace")
    est_dropped = max(0, total_size - limit)
    marker = f"\n\n... [TRUNCATED {est_dropped} bytes of {stream_name}] ...\n\n"
    avail = max(2, limit - len(marker.encode("utf-8")))
    h_cap = min(head_limit, avail // 2)
    t_cap = min(tail_limit, avail - h_cap)
    head_bytes = bytes(head_buf[:h_cap])
    tail_bytes = bytes(tail_buf[-t_cap:])
    dropped_bytes = max(0, total_size - len(head_bytes) - len(tail_bytes))
    marker = f"\n\n... [TRUNCATED {dropped_bytes} bytes of {stream_name}] ...\n\n"
    overflow = len(head_bytes) + len(tail_bytes) + len(marker.encode("utf-8")) - limit
    if overflow > 0 and len(tail_bytes) > overflow:
        tail_bytes = tail_bytes[overflow:]
        dropped_bytes = max(0, total_size - len(head_bytes) - len(tail_bytes))
        marker = f"\n\n... [TRUNCATED {dropped_bytes} bytes of {stream_name}] ...\n\n"
    head_text = head_bytes.decode("utf-8", errors="replace").rstrip("\ufffd")
    tail_text = tail_bytes.decode("utf-8", errors="replace").lstrip("\ufffd")
    return f"{head_text}{marker}{tail_text}"


def _bounded_command(
    argv: list[str], workspace: Path, timeout: float, *,
    cleanup_timeout: float = 0.0, cleanup_deadline_epoch: float | None = None,
) -> dict[str, Any]:
    limit = 32768
    head_limit = 16384
    tail_limit = 16384
    from .shared_environment import subprocess_storage_env

    child_env = subprocess_storage_env()
    heads = {"stdout": bytearray(), "stderr": bytearray()}
    tails = {"stdout": bytearray(), "stderr": bytearray()}
    sizes = {"stdout": 0, "stderr": 0}

    def _record_chunk(stream_name: str, chunk: bytes) -> None:
        if not chunk:
            return
        sizes[stream_name] += len(chunk)
        if len(heads[stream_name]) < head_limit:
            need = head_limit - len(heads[stream_name])
            heads[stream_name].extend(chunk[:need])
        tails[stream_name].extend(chunk)
        if len(tails[stream_name]) > limit:
            del tails[stream_name][:-limit]

    if _fos.name == "nt":
        from .platform_runtime import capture_process

        cap = capture_process(
            argv,
            cwd=workspace,
            timeout=timeout,
            environment=child_env,
            max_output_bytes=limit,
            on_chunk=_record_chunk,
        )
        return {
            "exit_code": None if cap.timed_out else cap.returncode,
            "stdout": _format_head_tail_stream(
                heads["stdout"], tails["stdout"] or cap.stdout, sizes["stdout"] or len(cap.stdout), "stdout",
                limit=limit, head_limit=head_limit, tail_limit=tail_limit,
            ),
            "stderr": _format_head_tail_stream(
                heads["stderr"], tails["stderr"] or cap.stderr, sizes["stderr"] or len(cap.stderr), "stderr",
                limit=limit, head_limit=head_limit, tail_limit=tail_limit,
            ),
            "stdout_truncated": (sizes["stdout"] > limit) or cap.stdout_truncated,
            "stderr_truncated": (sizes["stderr"] > limit) or cap.stderr_truncated,
            **({"timed_out": True} if cap.timed_out else {}),
        }
    proc = subprocess.Popen(argv, cwd=workspace, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=child_env, start_new_session=True)
    deadline = time.monotonic() + timeout
    timed_out = False

    def _drain_ready(sel: selectors.BaseSelector, sel_timeout: float) -> None:
        for key, _ in sel.select(timeout=sel_timeout):
            if not (chunk := _fos.read(key.fd, 65536)):
                sel.unregister(key.fileobj)
                key.fileobj.close()
                continue
            _record_chunk(key.data, chunk)

    with selectors.DefaultSelector() as selector:
        assert proc.stdout is not None and proc.stderr is not None
        selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
        selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
        try:
            while selector.get_map():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    timed_out = True
                    break
                _drain_ready(selector, min(rem, 0.5))
            if not timed_out:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    timed_out = True
                else:
                    try:
                        proc.wait(timeout=rem)
                    except subprocess.TimeoutExpired:
                        timed_out = True
        finally:
            if timed_out and cleanup_timeout > 0:
                try:
                    _fos.kill(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                c_deadline = time.monotonic() + cleanup_timeout
                if cleanup_deadline_epoch is not None:
                    c_deadline = min(c_deadline, time.monotonic() + max(0.0, cleanup_deadline_epoch - time.time()))
                while selector.get_map() and time.monotonic() < c_deadline:
                    _drain_ready(selector, min(max(0.0, c_deadline - time.monotonic()), 0.05))
                if (rem := c_deadline - time.monotonic()) > 0:
                    try:
                        proc.wait(timeout=rem)
                    except subprocess.TimeoutExpired:
                        pass
            try:
                _fos.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            for key in list(selector.get_map().values()):
                selector.unregister(key.fileobj)
                key.fileobj.close()
    return {
        "exit_code": None if timed_out else proc.returncode,
        "stdout": _format_head_tail_stream(
            heads["stdout"], tails["stdout"], sizes["stdout"], "stdout",
            limit=limit, head_limit=head_limit, tail_limit=tail_limit,
        ),
        "stderr": _format_head_tail_stream(
            heads["stderr"], tails["stderr"], sizes["stderr"], "stderr",
            limit=limit, head_limit=head_limit, tail_limit=tail_limit,
        ),
        "stdout_truncated": sizes["stdout"] > limit,
        "stderr_truncated": sizes["stderr"] > limit,
        **({"timed_out": True} if timed_out else {}),
    }


def list_sandbox_tool_specs(session: Mapping[str, Any]) -> list[dict[str, Any]]:
    if session.get("kind") == "artifact_compile":
        return [{"name": "compile_artifact_harness", "description": "Compile harness and JUnit sources against delivered binary.", "inputSchema": {"type": "object", "properties": {"timeout_seconds": {"type": "integer", "minimum": 1, "maximum": MAX_COMMAND_SECONDS}}, "additionalProperties": False}}]
    available: list[dict[str, Any]] = [
        {"name": "run_project_command", "description": "Run a project build or check command in the credential-free ModPort sandbox.", "inputSchema": {"type": "object", "properties": {"command": {"type": "string"}, "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": MAX_COMMAND_SECONDS}}, "required": ["command"], "additionalProperties": False}},
        {"name": "read_run_artifact", "description": "Read a bounded UTF-8 slice of a materialized .modport/in/ or artifacts/ file without hash verification.", "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 131072}}, "required": ["path"], "additionalProperties": False}},
        {"name": "query_context_graph", "description": "Query the Run and Wiki GraphRAG index (BM25 lexical search + 0-2 hop expansion).", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "seed_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 32}, "domain": {"type": "string", "enum": ["all", "run", "wiki"], "default": "all"}, "kinds": {"type": "array", "items": {"type": "string"}, "maxItems": 16}, "hops": {"type": "integer", "minimum": 0, "maximum": 2, "default": 1}, "limit": {"type": "integer", "minimum": 1, "maximum": 64, "default": 20}}, "additionalProperties": False}},
    ]
    if session.get("producer_evidence_roots"):
        available.append({"name": "retrieve_producer_evidence", "description": "Retrieve settled upstream producer metadata or redacted diagnostic evidence.", "inputSchema": {"type": "object", "properties": {"producer_id": {"type": "string"}, "output": {"type": "integer", "minimum": 0, "maximum": 3}, "path": {"type": "string"}}, "additionalProperties": False}})
    if session.get("allow_project_command") is False:
        available = [t for t in available if t["name"] != "run_project_command"]
    if session.get("source_archive_roots") or session.get("source_archive_contexts"):
        available.append({"name": "read_source_archive", "description": "Read locked-version platform/loader archives or the locked original mod commit (context='original', source_kind='mod', path='/modport-minecraft-artifacts') without running scripts or extra checksum verification (limit <= 200 entries for archive/member listing with optional query filter, <= 131072 bytes when reading a member).", "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "member": {"type": "string"}, "query": {"type": "string"}, "context": {"type": "string", "enum": ["original", "target"], "default": "target"}, "source_kind": {"type": "string", "enum": ["platform", "loader", "mod"], "default": "platform"}, "offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 131072}}, "required": ["path"], "additionalProperties": False}})
    if "original" in (session.get("source_archive_contexts") or {}):
        available.append({"name": "prepare_source_archive", "description": "Prepare locked original platform and loader source archives.", "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}})
    return available


def call_sandbox_tool_inprocess(session: Mapping[str, Any], name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if name not in {"run_project_command", "read_run_artifact", "query_context_graph", "read_source_archive", "prepare_source_archive", "compile_artifact_harness", "retrieve_producer_evidence"}:
        return {"isError": True, "error": f"Unsupported sandbox tool: {name!r}"}
    if (name == "compile_artifact_harness") != (session.get("kind") == "artifact_compile"):
        return {"isError": True, "error": "Artifact compiler tool is disabled by host policy"}
    if name == "run_project_command" and session.get("allow_project_command") is False:
        return {"isError": True, "error": "Project commands disabled by host policy"}
    args = dict(arguments or {})
    storage = session.get("host_storage_root", session.get("source_archive_storage_root"))
    from .shared_environment import storage_root_context

    try:
        with storage_root_context(storage if isinstance(storage, str) and storage else None), (workspace_context(session["root"]) if isinstance(session.get("root"), str) and session["root"] else nullcontext()):
            if name == "compile_artifact_harness":
                val = _compile_artifact_harness(session, args)
            elif name == "retrieve_producer_evidence":
                if set(args) - {"producer_id", "output", "path"}:
                    raise ValueError("retrieve_producer_evidence accepts only producer_id, output, and path")
                from .producer_evidence import retrieve

                val = retrieve(session, **args)
            elif name == "read_run_artifact":
                if set(args) - {"path", "offset", "limit"}:
                    raise ValueError("read_run_artifact accepts only path, offset and limit; read without additional hash verification")
                val = _read_run_artifact(session, args.get("path"), args.get("offset", 0), args.get("limit", 65536))
            elif name == "query_context_graph":
                if session.get("isolate_migrated_mod") or session.get("command_id") == "agent-probe_adapter":
                    raise PermissionError("probe_adapter is isolated from Run context graph")
                if set(args) - {"query", "seed_ids", "domain", "kinds", "hops", "limit"}:
                    raise ValueError("query_context_graph received unsupported arguments")
                from .graph_rag import query_context_graph, run_graph_path, sync_run_graph

                root_p = Path(session["root"]).resolve()
                sync_run_graph(root_p, workspace=(Path(session["workspace"]).resolve() if session.get("workspace") else None))
                val = query_context_graph(run_graph_path(root_p), query=args.get("query"), seed_ids=args.get("seed_ids") or (), domain=args.get("domain", "all"), kinds=args.get("kinds") or (), hops=args.get("hops", 1), limit=args.get("limit", 20))
            elif name == "read_source_archive":
                val = _read_source_archive(session, args.get("path"), args.get("member"), args.get("offset", 0), args.get("limit"), args.get("context", "target"), args.get("source_kind", "platform"), args.get("query"))
            elif name == "prepare_source_archive":
                from .source_context import prepare_original_sources

                val = prepare_original_sources(session)
            else:
                def_to = min(MAX_COMMAND_SECONDS, max(1, math.ceil(float(session["deadline_epoch"]) - time.time())))
                val = _run(session, args.get("command"), args.get("timeout_seconds", def_to))
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, TimeoutError, sqlite3.Error, zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, struct.error) as exc:
        return {"isError": True, "error": f"{type(exc).__name__}: {exc}", "value": {"error": type(exc).__name__, "detail": str(exc)}}
    return {"isError": bool((val.get("exit_code") != 0) if name in {"run_project_command", "compile_artifact_harness"} else False), "value": val}


def _dispatch(session: Mapping[str, Any], request: Mapping[str, Any]) -> None:
    method, rpc_id = request.get("method"), request.get("id")
    if method == "notifications/initialized" or rpc_id is None:
        return
    if method == "initialize":
        _response(rpc_id, result={"protocolVersion": (request.get("params") or {}).get("protocolVersion") or PROTOCOL_VERSION, "capabilities": {"tools": {"listChanged": False}}, "serverInfo": {"name": "modport_sandbox", "version": "1"}})
        return
    if method == "ping":
        _response(rpc_id, result={})
        return
    if method == "tools/list":
        _response(rpc_id, result={"tools": list_sandbox_tool_specs(session)})
        return
    if method != "tools/call":
        _response(rpc_id, error={"code": -32601, "message": "Method not found"})
        return
    params = request.get("params")
    if not isinstance(params, dict) or params.get("name") not in {"run_project_command", "read_run_artifact", "query_context_graph", "read_source_archive", "prepare_source_archive", "compile_artifact_harness", "retrieve_producer_evidence"}:
        _response(rpc_id, error={"code": -32602, "message": "Invalid tool call"})
        return
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        _response(rpc_id, error={"code": -32602, "message": "Invalid arguments"})
        return
    res = call_sandbox_tool_inprocess(session, str(params["name"]), arguments)
    if res.get("error") in {"Artifact compiler tool is disabled by host policy", "Project commands disabled by host policy"}:
        _response(rpc_id, error={"code": -32602, "message": res["error"]})
        return
    _response(rpc_id, result=_tool_result(res.get("value", {}), failed=bool(res.get("isError"))))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--session", type=Path, required=True)
    path = parser.parse_args(argv).session
    if path.is_symlink() or not path.is_file() or path.resolve() != path.absolute():
        raise SystemExit("invalid sandbox tool session path")
    session = json.loads(path.read_text(encoding="utf-8"))
    storage = session.get("host_storage_root", session.get("source_archive_storage_root"))
    if storage is not None and (not isinstance(storage, str) or not storage or not Path(storage).is_absolute() or Path(storage).resolve() != Path(storage)):
        raise SystemExit("invalid sandbox tool host storage root")
    from .shared_environment import storage_root_context

    with storage_root_context(storage):
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                req = json.loads(line)
                if not isinstance(req, dict):
                    raise ValueError("request must be an object")
            except ValueError:
                _response(None, error={"code": -32700, "message": "Parse error"})
                continue
            with workspace_context(session["root"]) if isinstance(session.get("root"), str) and session["root"] else nullcontext():
                _dispatch(session, req)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
