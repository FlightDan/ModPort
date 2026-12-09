"""Reusable host process, memory and isolated-import platform primitives.

Trusted process containment and untrusted command permissions are separate.
Project code must use ``windows_sandbox`` or the Linux bubblewrap build gate.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, BinaryIO, Callable, Mapping, Sequence

import psutil


@dataclass(frozen=True)
class ProcessCapture:
    returncode: int | None
    stdout: bytes
    stderr: bytes
    stdout_bytes: int
    stderr_bytes: int
    timed_out: bool
    drain_incomplete: bool

    @property
    def stdout_truncated(self) -> bool:
        return self.stdout_bytes > len(self.stdout)

    @property
    def stderr_truncated(self) -> bool:
        return self.stderr_bytes > len(self.stderr)


def process_birth(pid: int) -> str | None:
    if type(pid) is not int or pid <= 0:
        return None
    if os.name == "nt":
        from .windows_process import process_birth as windows_birth
        return windows_birth(pid)
    boot_path = Path("/proc/sys/kernel/random/boot_id")
    stat_path = Path(f"/proc/{pid}/stat")
    if boot_path.exists():
        try:
            fields = stat_path.read_text(encoding="utf-8").rsplit(")", 1)[1].split()
            if fields[0] in {"Z", "X"}:
                return None
            boot = boot_path.read_text(encoding="ascii").strip()
            return f"{boot}:{fields[19]}"
        except (OSError, IndexError):
            return None
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return f"psutil:{int(proc.create_time() * 1_000_000)}"
    except (psutil.Error, OSError):
        return None


def process_alive(pid: int | None, birth: str | None) -> bool:
    return bool(pid is not None and birth and process_birth(pid) == birth)


def pid_namespace() -> str | None:
    if os.name == "nt":
        return "windows-native"
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return "posix-host" if sys.platform == "darwin" else None


def driver_namespace_match(snapshot: Mapping[str, Any] | None) -> bool | None:
    if not isinstance(snapshot, Mapping) or "pid_namespace" not in snapshot:
        return None
    recorded = snapshot.get("pid_namespace")
    current = pid_namespace()
    if not isinstance(recorded, str) or not recorded or current is None:
        return False
    return recorded == current


def process_identity_state(pid: int | None, birth: str | None) -> bool | None:
    if type(pid) is not int or pid <= 0 or not isinstance(birth, str) or not birth:
        return None
    if os.name == "nt":
        from .windows_process import process_identity_state as native_identity
        return native_identity(pid, birth)
    current = process_birth(pid)
    if current is not None:
        return current == birth
    try:
        if not psutil.pid_exists(pid):
            return False
        proc = psutil.Process(pid)
        return False if proc.status() == psutil.STATUS_ZOMBIE else None
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, psutil.Error, OSError):
        return None


def spawn_trusted(argv: Sequence[str], *, cwd: Path | str,
                  environment: Mapping[str, str] | None = None,
                  stdin: BinaryIO | None = None, pass_fds: Sequence[int] = (),
                  memory_limit_bytes: int | None = None):
    """Start host-owned code with killable descendants, never execute a shell implicitly."""
    environment = dict(os.environ if environment is None else environment)
    if os.name == "nt":
        if pass_fds:
            raise ValueError("Windows host commands cannot inherit arbitrary Unix descriptors")
        from .windows_process import launch
        arguments = list(argv)
        if not arguments:
            raise ValueError("trusted command requires an executable")
        executable = (str(Path(arguments[0])) if Path(arguments[0]).is_absolute()
                      else shutil.which(arguments[0], path=environment.get("PATH", os.defpath)))
        if executable is None:
            raise FileNotFoundError("trusted executable is unavailable: " + arguments[0])
        if Path(executable).suffix.lower() in {".cmd", ".bat"}:
            raise ValueError("trusted batch files require an explicit native shell invocation")
        arguments[0] = str(Path(executable).absolute())
        if stdin is not None:
            return launch(arguments, cwd=cwd, environment=environment, stdin=stdin,
                          memory_limit_bytes=memory_limit_bytes)
        with open(os.devnull, "rb") as input_file:
            return launch(arguments, cwd=cwd, environment=environment, stdin=input_file,
                          memory_limit_bytes=memory_limit_bytes)
    if memory_limit_bytes is not None:
        raise ValueError("POSIX trusted memory limits must be installed by the isolated child")
    return subprocess.Popen(list(argv), cwd=cwd, env=environment,
                            stdin=stdin if stdin is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True, pass_fds=tuple(pass_fds))


def terminate_tree(process, *, cleanup_seconds: float = 5.0) -> None:
    """Terminate the owned containment boundary, including an exited leader's children."""
    if os.name == "nt":
        process.terminate_tree(timeout=cleanup_seconds)
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=cleanup_seconds)


def capture_started_process(process, *, timeout: float | None,
                            max_output_bytes: int = 1024 * 1024,
                            on_chunk: Callable[[str, bytes], None] | None = None,
                            cleanup_seconds: float = 5.0) -> ProcessCapture:
    """Drain both pipes concurrently with bounded memory and optional caller deadline.

The callback receives the full stream. The result retains only each stream's
bounded tail. Pipe reads use threads because Windows selectors do not support
anonymous process pipes. A full queue applies backpressure rather than growing.
"""
    if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("capture timeout must be positive and finite when provided")
    if type(max_output_bytes) is not int or max_output_bytes < 0:
        raise ValueError("output limit must be a nonnegative integer")
    events: queue.Queue[tuple[str, bytes | BaseException | None]] = queue.Queue(maxsize=16)
    stop = threading.Event()

    def offer(value):
        while not stop.is_set():
            try:
                events.put(value, timeout=0.05)
                return
            except queue.Full:
                pass

    def read_pipe(name, pipe):
        try:
            while not stop.is_set():
                data = os.read(pipe.fileno(), 65536)
                if not data:
                    break
                offer((name, data))
        except BaseException as exc:
            if not stop.is_set():
                offer((name, exc))
        finally:
            offer((name, None))

    threads = [threading.Thread(target=read_pipe, args=(name, pipe), daemon=True,
                                name="modport-pipe-" + name)
               for name, pipe in (("stdout", process.stdout), ("stderr", process.stderr))]
    tails = {"stdout": bytearray(), "stderr": bytearray()}
    sizes = {"stdout": 0, "stderr": 0}
    finished = set()
    deadline = math.inf if timeout is None else time.monotonic() + timeout
    timed_out = False
    drain_incomplete = False
    killed = False
    for thread in threads:
        thread.start()
    try:
        while len(finished) < 2 or process.poll() is None:
            now = time.monotonic()
            if not killed and (now >= deadline or process.poll() is not None):
                timed_out = now >= deadline and process.poll() is None
                terminate_tree(process, cleanup_seconds=cleanup_seconds)
                killed = True
                deadline = time.monotonic() + cleanup_seconds
            if killed and now >= deadline:
                drain_incomplete = len(finished) < 2
                break
            try:
                name, data = events.get(timeout=min(0.05, max(0.001, deadline - now)))
            except queue.Empty:
                continue
            if data is None:
                finished.add(name)
                continue
            if isinstance(data, BaseException):
                raise data
            sizes[name] += len(data)
            if on_chunk is not None:
                on_chunk(name, data)
            if max_output_bytes:
                tails[name].extend(data)
                if len(tails[name]) > max_output_bytes:
                    del tails[name][:-max_output_bytes]
        returncode = process.poll()
        return ProcessCapture(returncode, bytes(tails["stdout"]), bytes(tails["stderr"]),
                              sizes["stdout"], sizes["stderr"], timed_out, drain_incomplete)
    finally:
        stop.set()
        try:
            terminate_tree(process, cleanup_seconds=cleanup_seconds)
        finally:
            # On Windows close also verifies Job quiescence and closes handles.
            if os.name == "nt":
                process.close()
            else:
                for pipe in (process.stdout, process.stderr):
                    pipe.close()
            for thread in threads:
                thread.join(timeout=0.1)


def capture_process(argv: Sequence[str], *, cwd: Path | str,
                    timeout: float | None, environment: Mapping[str, str] | None = None,
                    input_bytes: bytes | None = None, pass_fds: Sequence[int] = (),
                    max_output_bytes: int = 1024 * 1024,
                    on_chunk: Callable[[str, bytes], None] | None = None,
                    memory_limit_bytes: int | None = None) -> ProcessCapture:
    # File-backed stdin avoids a pipe deadlock with large prompts and early output.
    with tempfile.TemporaryFile() as input_file:
        if input_bytes:
            input_file.write(input_bytes)
            input_file.seek(0)
        process = spawn_trusted(argv, cwd=cwd, environment=environment,
                                stdin=input_file, pass_fds=pass_fds,
                                memory_limit_bytes=memory_limit_bytes)
        return capture_started_process(process, timeout=timeout,
                                       max_output_bytes=max_output_bytes, on_chunk=on_chunk)


def windows_memory_snapshot() -> tuple[int | None, int | None, str]:
    """Observe physical memory constrained by the caller's Windows Job."""
    from .windows_process import BOOL, EXTENDED_LIMITS, check, kernel32
    import ctypes

    vm = psutil.virtual_memory()
    available, ceiling = int(vm.available), int(vm.total)
    api = kernel32()
    in_job = BOOL()
    check(api.IsProcessInJob(api.GetCurrentProcess(), None, ctypes.byref(in_job)), "IsProcessInJob")
    if in_job.value:
        limits = EXTENDED_LIMITS()
        if not api.QueryInformationJobObject(None, 9, ctypes.byref(limits), ctypes.sizeof(limits), None):
            return None, None, "windows_job_metrics_unavailable"
        if limits.basic.flags & (0x100 | 0x200):
            return None, None, "windows_job_memory_usage_unavailable"
    return available, ceiling, "windows_physical_memory"


def require_windows_job_memory_limit(maximum_bytes: int) -> int:
    """Verify the isolated child's actual Job memory ceiling before reading data."""
    from .windows_process import kernel32, check, EXTENDED_LIMITS, BOOL
    import ctypes
    api = kernel32()
    in_job = BOOL()
    check(api.IsProcessInJob(api.GetCurrentProcess(), None, ctypes.byref(in_job)), "IsProcessInJob")
    if not in_job.value:
        raise RuntimeError("isolated reader requires an enforced Windows Job memory ceiling")
    limits = EXTENDED_LIMITS()
    check(api.QueryInformationJobObject(None, 9, ctypes.byref(limits), ctypes.sizeof(limits), None),
          "QueryInformationJobObject(memory ceiling)")
    if not limits.basic.flags & 0x200 or not 0 < limits.job_memory <= maximum_bytes:
        raise RuntimeError("isolated reader Windows Job memory ceiling is absent or too large")
    return int(limits.job_memory)


def trusted_mcp_argv(module: str, source_root: Path | str, session: Path | str) -> list[str]:
    if module != "modport.opencode_shell_mcp":
        raise ValueError("unsupported trusted MCP module")
    source_root = Path(source_root).absolute()
    code = (
        "import sys; "
        + f"sys.path.insert(0, {str(source_root)!r}); "
        + f"from {module} import main; raise SystemExit(main())"
    )
    return [sys.executable, "-I", "-c", code, "--session", os.fspath(session)]


def trusted_mcp_environment() -> dict[str, str]:
    """Explicit transport environment; never inherit credential-bearing variables."""
    environment = {"PATH": os.defpath}
    if os.name == "nt":
        for name in ("SystemRoot", "WINDIR"):
            if name in os.environ:
                environment[name] = os.environ[name]
    return environment
