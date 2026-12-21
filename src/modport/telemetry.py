"""Redacted subprocess execution, public agent message extraction, and exit diagnostics."""
from __future__ import annotations

import errno
import json
from pathlib import Path
import re
import selectors
import signal
import subprocess
import tempfile
import time
from typing import Any, Mapping, Sequence
import warnings

from .platform_files import file_os as os

_SECRET_KEY = re.compile(
    r"(?:api[_-]?key|secret|password|authorization|access[_-]?token|refresh[_-]?token|"
    r"credential|(?:^|[_-])token(?:$|[_-])|private[_-]?key|cookie)",
    re.I,
)
_POST_KILL_DRAIN_SECONDS = 0.25

NO_FINAL_AGENT_MESSAGE = "No final agent message was reported; see the invocation log."


def extract_public_last_message(stdout: str) -> str | None:
    """Return redacted public Codex JSONL message text when present."""
    message = None
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(event, dict) or event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
            message = item["text"]
    return redact(message, _secrets()) if message is not None else None


def extract_agent_message(stdout: str, public_messages: Sequence[str] = ()) -> str | None:
    """Extract redacted public message from JSONL stdout or MountedAgents public_messages."""
    message = extract_public_last_message(stdout)
    if message is not None:
        return message
    for candidate in reversed(tuple(public_messages or ())):
        if isinstance(candidate, str) and candidate.strip():
            return redact(candidate, _secrets())
    return None


def public_last_message(stdout: str) -> str:
    """Extract public Codex message text before writing the compatibility log."""
    message = extract_public_last_message(stdout)
    return message if message is not None else NO_FINAL_AGENT_MESSAGE


def redact(value: Any, secrets: Sequence[str] = ()) -> Any:
    """Remove common credentials and private reasoning without collecting env."""
    if isinstance(value, Mapping):
        if isinstance(value.get("type"), str) and ("reasoning" in value["type"] or value["type"] == "thinking"):
            return {"type": value["type"], "content": "[PRIVATE REASONING OMITTED]"}
        return {
            str(k): (
                "[REDACTED]"
                if _SECRET_KEY.search(str(k)) or str(k) in {"reasoning", "encrypted_content", "thinking"}
                else redact(v, secrets)
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        result = []
        hide_next = False
        for item in value:
            result.append("[REDACTED]" if hide_next else redact(item, secrets))
            hide_next = (
                isinstance(item, str)
                and item.startswith("-")
                and bool(_SECRET_KEY.search(item))
                and "=" not in item
            )
        return result
    if not isinstance(value, str):
        return value
    for secret in sorted(set(secrets), key=len, reverse=True):
        if len(secret) >= 4:
            value = value.replace(secret, "[REDACTED]")
    value = re.sub(r"(?i)(https?://)[^\s/@]+:[^\s/@]+@", r"\1[REDACTED]@", value)
    value = re.sub(r"(?i)(\b(?:authorization)\s*[:=]\s*)(?:bearer\s+|basic\s+)?[^\s,;\"']+", r"\1[REDACTED]", value)
    value = re.sub(
        r"(?i)(\b(?:api[_-]?key|secret|password|access[_-]?token|refresh[_-]?token|token)\s*[=:]\s*)[^\s&;,\"']+",
        r"\1[REDACTED]",
        value,
    )
    return re.sub(r"\b(?:sk-[A-Za-z0-9_-]{10,}|cpa-local-[A-Za-z0-9_-]{10,}|oc_sk_[A-Za-z0-9_-]{10,})", "[REDACTED]", value)


def _secrets(env=None) -> tuple[str, ...]:
    return tuple(str(v) for k, v in {**os.environ, **dict(env or {})}.items() if _SECRET_KEY.search(k) and v)


def run_process(
    args: Sequence[str],
    *,
    cwd: Path,
    log: Path,
    timeout=None,
    env=None,
    pass_fds=(),
    combine_output: bool = True,
    input_text: str | None = None,
    cancel_check=None,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess with redacted log persistence, timeout drain bounds, and OOM diagnostics."""
    if not args or any(not isinstance(item, str) or "\x00" in item for item in args):
        raise ValueError("invalid subprocess argument")
    if input_text is not None and not isinstance(input_text, str):
        raise ValueError("subprocess input must be text")
    from .workspace import git_command

    args, env = git_command(args, cwd=cwd, environment={**os.environ, **dict(env or {})})
    secrets = _secrets(env)
    combined_lines: list[bytes] = []
    stdout_chunks: list[bytes] = []
    errors: list[bytes] = []
    public_lines: list[str] = []
    pending = {"stdout": b"", "stderr": b""}

    def record_line(name: str, raw: bytes) -> None:
        decoded = raw.decode("utf-8", errors="replace")
        public = decoded
        if name == "stdout":
            try:
                event = json.loads(decoded)
            except (ValueError, TypeError):
                event = None
            if isinstance(event, dict):
                item = event.get("item", {})
                if isinstance(item, dict) and item.get("type") in {"reasoning", "thinking"}:
                    event = {**event, "item": {"type": item["type"], "content": "[PRIVATE REASONING OMITTED]"}}
                public = json.dumps(redact(event, secrets), ensure_ascii=False) + "\n"
        public_lines.append(redact(public, secrets))

    process = None
    input_stream = None
    status = "failed"
    drain_incomplete = False
    launch_error = None
    memory_before = None
    started = time.monotonic()
    try:
        if callable(cancel_check) and cancel_check():
            raise RuntimeError("Subprocess aborted before launch by cancellation")
        if input_text is not None:
            input_stream = tempfile.TemporaryFile()
            input_stream.write(input_text.encode("utf-8"))
            input_stream.seek(0)
        try:
            if os.name == "nt":
                from .platform_runtime import spawn_trusted

                process = spawn_trusted(args, cwd=cwd, environment=env, stdin=input_stream)
            else:
                process = subprocess.Popen(
                    list(args),
                    cwd=cwd,
                    env=env,
                    stdin=input_stream if input_stream is not None else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    pass_fds=pass_fds,
                    start_new_session=True,
                )
        except OSError as exc:
            if exc.errno != errno.E2BIG:
                raise
            launch_error = (
                "E2BIG: process arguments or environment exceed OS size limits; "
                "reduce their size. Stdin prompt content is not part of argv."
            )
            raise OSError(errno.E2BIG, launch_error) from None
        try:
            from .process_diagnostics import read_process_memory_events

            memory_before = read_process_memory_events(process.pid)
        except (OSError, ValueError, TypeError):
            memory_before = None
        host_stopped = False
        host_stop_detail = ""
        if os.name == "nt":
            from .platform_runtime import capture_started_process

            def stream_chunk(name: str, data: bytes) -> None:
                (errors if name == "stderr" else stdout_chunks).append(data)
                pending[name] += data
                while b"\n" in pending[name]:
                    raw, pending[name] = pending[name].split(b"\n", 1)
                    line = raw + b"\n"
                    combined_lines.append(line)
                    record_line(name, line)

            capture = capture_started_process(process, timeout=timeout, max_output_bytes=0, on_chunk=stream_chunk)
            timed_out = capture.timed_out
            drain_incomplete = capture.drain_incomplete
            returncode = capture.returncode
        else:
            with selectors.DefaultSelector() as selector:
                for pipe, name in ((process.stdout, "stdout"), (process.stderr, "stderr")):
                    selector.register(pipe, selectors.EVENT_READ, name)
                timed_out = False
                last_stop_check = 0.0
                drain_deadline = None
                while selector.get_map():
                    now = time.monotonic()
                    if (
                        not timed_out
                        and not host_stopped
                        and callable(cancel_check)
                        and now - last_stop_check >= 0.2
                    ):
                        last_stop_check = now
                        if cancel_check():
                            host_stopped = True
                            host_stop_detail = "cancelled"
                            drain_deadline = now + _POST_KILL_DRAIN_SECONDS
                            try:
                                os.killpg(process.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                    if timeout is not None and now - started >= timeout and not timed_out and not host_stopped:
                        timed_out = True
                        drain_deadline = now + _POST_KILL_DRAIN_SECONDS
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    if drain_deadline is not None and now >= drain_deadline:
                        drain_incomplete = True
                        break
                    wait = 0.05 if drain_deadline is None else min(0.05, max(0.0, drain_deadline - now))
                    for key, _ in selector.select(wait):
                        data = os.read(key.fileobj.fileno(), 65536)
                        name = key.data
                        if not data:
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                            if pending[name]:
                                combined_lines.append(pending[name])
                                record_line(name, pending[name])
                                pending[name] = b""
                            continue
                        (errors if name == "stderr" else stdout_chunks).append(data)
                        pending[name] += data
                        while b"\n" in pending[name]:
                            raw, pending[name] = pending[name].split(b"\n", 1)
                            line = raw + b"\n"
                            combined_lines.append(line)
                            record_line(name, line)
                remaining = None if timeout is None else max(0.0, timeout - (time.monotonic() - started))
                try:
                    returncode = process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    returncode = process.wait()
        for name in ("stdout", "stderr"):
            if pending[name]:
                combined_lines.append(pending[name])
                record_line(name, pending[name])
                pending[name] = b""
        output = b"".join(combined_lines if combine_output else stdout_chunks).decode("utf-8", errors="replace")
        stderr = b"".join(errors).decode("utf-8", errors="replace")
        if timed_out:
            status = "timeout"
            raise subprocess.TimeoutExpired(args, timeout, output=output, stderr=stderr)
        if host_stopped:
            status = "failed"
            raise RuntimeError(f"Subprocess aborted by host control: {host_stop_detail or 'stopped'}")
        status = "completed" if returncode == 0 else "failed"
        return subprocess.CompletedProcess(list(args), returncode, output, stderr)
    except BaseException:
        if process is not None and process.poll() is None:
            if os.name == "nt":
                from .platform_runtime import terminate_tree

                terminate_tree(process)
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
        raise
    finally:
        if input_stream is not None:
            input_stream.close()
        if process is not None:
            for pipe in (process.stdout, process.stderr):
                if pipe is not None and not pipe.closed:
                    pipe.close()
        for name, raw in pending.items():
            if raw:
                record_line(name, raw)
        diagnostic_line = ""
        try:
            from .process_diagnostics import diagnose_process_exit, read_memory_events

            memory_after = (
                read_memory_events(memory_before.scope)
                if memory_before is not None and memory_before.scope
                else None
            )
            diag = diagnose_process_exit(
                process.returncode if process else None,
                before=memory_before,
                after=memory_after,
                timed_out=status == "timeout",
            )
            diagnostic_line = f"\nprocess_diagnostic={diag.classification} attribution={diag.attribution}"
            if process is not None:
                diagnostic_line += f" returncode={process.returncode}"
        except (OSError, ValueError, TypeError):
            pass
        try:
            Path(log).parent.mkdir(parents=True, exist_ok=True)
            if input_text is not None:
                Path(str(log) + ".stdin.txt").write_text(redact(input_text, secrets), encoding="utf-8")
            body = "".join(public_lines)
            if drain_incomplete:
                body += "\nOutput drain stopped after timeout; descendant pipes remained open.\n"
            if launch_error is not None:
                body += "\n" + launch_error + "\n"
            Path(log).write_text(
                "$ "
                + " ".join(redact(list(args), secrets))
                + "\n"
                + body
                + (f"\nTIMEOUT after {timeout}s\n" if status == "timeout" else "")
                + f"\nstatus={status}"
                + diagnostic_line
                + "\n",
                encoding="utf-8",
            )
        except OSError:
            warnings.warn("invocation log unavailable", RuntimeWarning)


def probe_process(
    args,
    *,
    cwd=None,
    env=None,
    pass_fds=(),
    text: bool = True,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    check: bool = False,
    timeout=None,
    cancel_check=None,
):
    """Capture-only subprocess probe with optional cancellation check."""
    if cancel_check is None:
        from .workspace import git_probe

        return git_probe(
            args,
            cwd=cwd,
            env=env,
            **({} if os.name == "nt" else {"pass_fds": pass_fds}),
            text=text,
            stdout=stdout,
            stderr=stderr,
            check=check,
            timeout=timeout,
        )
    directory = Path(cwd) if cwd is not None else Path.cwd()
    result = run_process(
        args,
        cwd=directory,
        env=env,
        pass_fds=pass_fds,
        timeout=timeout,
        log=directory / "logs" / "probe.log",
        combine_output=stderr == subprocess.STDOUT,
        cancel_check=cancel_check,
    )
    result.stderr = None if stderr in (subprocess.STDOUT, subprocess.DEVNULL) else result.stderr
    if not text:
        result.stdout = result.stdout.encode()
        if result.stderr is not None:
            result.stderr = result.stderr.encode()
    if check:
        result.check_returncode()
    return result
