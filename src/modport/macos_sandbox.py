"""Native macOS Seatbelt (`sandbox-exec`) execution for untrusted project code.

Each execution receives a fresh private HOME/TMPDIR, a credential-free
environment, explicit Seatbelt read/write subpath grants, and process-group
termination with descendant verification. Input mounts use native host paths:
Seatbelt restricts filesystem access in place rather than emulating Linux bind
mounts.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Mapping, Sequence

import psutil

from .platform_files import assert_no_reparse, atomic_write, safe_open
from .platform_runtime import ProcessCapture, capture_started_process, spawn_trusted, terminate_tree
from .windows_sandbox import NETWORK_POLICIES, SandboxMount, translate_sandbox_paths

_RESERVED_ENVIRONMENT = frozenset({
    "PATH", "HOME", "TMPDIR", "TEMP", "TMP", "GRADLE_USER_HOME", "JAVA_HOME",
})
_DEFAULT_SANDBOX_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


class SandboxUnavailableError(RuntimeError):
    """macOS Seatbelt (`sandbox-exec`) or its required grants could not be established."""


class SandboxCleanupError(RuntimeError):
    """Process-group cleanup remains unconfirmed."""


@dataclass(frozen=True)
class MacOSSandboxSpec:
    argv: Sequence[str]
    cwd: Path
    private_root: Path
    mounts: Sequence[SandboxMount]
    environment: Mapping[str, str] = field(default_factory=dict)
    network_policy: str = "internet-and-private"
    java_home: Path | None = None
    memory_limit_bytes: int | None = None

    def __post_init__(self):
        object.__setattr__(self, "argv", tuple(os.fspath(item) for item in self.argv))
        object.__setattr__(self, "cwd", Path(self.cwd))
        object.__setattr__(self, "private_root", Path(self.private_root))
        object.__setattr__(self, "mounts", tuple(self.mounts))
        object.__setattr__(self, "environment", dict(self.environment))
        if (
            not self.argv
            or any("\x00" in item for item in self.argv)
            or not self.cwd.is_absolute()
            or not self.private_root.is_absolute()
        ):
            raise ValueError("sandbox requires argv and absolute native directories")
        if self.network_policy not in NETWORK_POLICIES:
            raise ValueError("unsupported native sandbox network policy")
        aliases = [mount.target for mount in self.mounts]
        if len(aliases) != len(set(aliases)):
            raise ValueError("duplicate sandbox mount alias")
        for key, value in self.environment.items():
            if (
                not isinstance(key, str)
                or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key)
                or key.upper() in _RESERVED_ENVIRONMENT
                or not isinstance(value, str)
                or "\x00" in value
                or "\n" in value
                or "\r" in value
            ):
                raise ValueError("invalid sandbox environment override")
        if not any(self.cwd == mount.source or self.cwd.is_relative_to(mount.source) for mount in self.mounts):
            raise ValueError("sandbox working directory is outside its explicit grants")
        for left in self.mounts:
            if self.private_root == left.source or self.private_root.is_relative_to(left.source):
                raise ValueError("host sandbox records must be outside project grants")
            for right in self.mounts:
                if (
                    left is not right
                    and left.source != right.source
                    and right.source.is_relative_to(left.source)
                    and not left.readonly
                    and right.readonly
                ):
                    raise ValueError("writable sandbox mount contains a read-only mount")
                if left.source == right.source and left.readonly != right.readonly:
                    raise ValueError("conflicting sandbox access modes")


def _sbpl_quote(path: Path | str) -> str:
    text = os.fspath(path)
    if any(ch in text for ch in ("\x00", "\n", "\r")):
        raise ValueError("sandbox path contains unsupported control characters")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _path_variants(path: Path) -> list[str]:
    """Return logical and canonical paths so macOS /var -> /private/var symlinks match."""
    variants: list[str] = []
    for candidate in (path.absolute(), path.resolve()):
        text = str(candidate)
        if text not in variants:
            variants.append(text)
    return variants


def _subpath_clauses(paths: Sequence[Path]) -> list[str]:
    clauses: list[str] = []
    seen: set[str] = set()
    for path in paths:
        for variant in _path_variants(path):
            if variant not in seen:
                seen.add(variant)
                clauses.append(f"(subpath {_sbpl_quote(variant)})")
    return clauses


def build_seatbelt_profile(
    spec: MacOSSandboxSpec,
    *,
    host_home: Path,
    private_home: Path,
    private_tmp: Path,
) -> str:
    """Compile an SBPL (v1) Seatbelt profile enforcing write isolation and home credential denial.

    In macOS SBPL, later matching rules override earlier ones (last-match-wins).
    We deny all writes and deny reading the host user's home directory data, then
    re-allow only the explicitly declared read/write mount subpaths and the
    sandbox's private HOME/TMPDIR.
    """
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
    ]
    home_clauses = _subpath_clauses([host_home])
    if home_clauses:
        lines.append(f"(deny file-read-data {' '.join(home_clauses)})")
    private_root_clauses = _subpath_clauses([spec.private_root])
    if private_root_clauses:
        lines.append(f"(deny file-read* {' '.join(private_root_clauses)})")

    sorted_mounts = sorted(spec.mounts, key=lambda item: len(item.source.parts))
    for mount in sorted_mounts:
        clauses = _subpath_clauses([mount.source])
        lines.append(f"(allow file-read* {' '.join(clauses)})")
        if not mount.readonly:
            lines.append(f"(allow file-write* {' '.join(clauses)})")

    private_rw_clauses = _subpath_clauses([private_home, private_tmp])
    if private_rw_clauses:
        lines.append(f"(allow file-read* {' '.join(private_rw_clauses)})")
        lines.append(f"(allow file-write* {' '.join(private_rw_clauses)})")

    lines.append(
        '(allow file-write* '
        '(literal "/dev/null") '
        '(literal "/dev/zero") '
        '(literal "/dev/tty") '
        '(literal "/dev/dtracehelper") '
        '(literal "/dev/random") '
        '(literal "/dev/urandom") '
        '(subpath "/dev/fd"))'
    )

    if spec.network_policy == "none":
        lines.extend([
            "(deny network-outbound (remote ip))",
            '(allow network-outbound (remote ip "localhost:*"))',
            "(deny network-inbound (local ip))",
            '(allow network-inbound (local ip "localhost:*"))',
        ])

    return "\n".join(lines) + "\n"


def _find_sandbox_exec() -> str:
    for candidate in ("/usr/bin/sandbox-exec", shutil.which("sandbox-exec")):
        if candidate and Path(candidate).is_file():
            return candidate
    raise SandboxUnavailableError("macOS sandbox-exec is unavailable")


def _verify_descendants_gone(pid: int, *, wait_seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + wait_seconds
    empty = 0
    while time.monotonic() < deadline:
        try:
            proc = psutil.Process(pid)
            children = proc.children(recursive=True)
            alive = proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
        except (psutil.NoSuchProcess, psutil.Error, OSError):
            children = []
            alive = False
        for child in children:
            try:
                child.kill()
            except (psutil.NoSuchProcess, psutil.Error, OSError):
                pass
        if not alive and not children:
            empty += 1
            if empty >= 2:
                return True
        else:
            empty = 0
        time.sleep(0.05)
    return False


def run_macos_sandbox(
    spec: MacOSSandboxSpec,
    *,
    timeout: float,
    max_output_bytes: int = 1024 * 1024,
    on_chunk=None,
) -> ProcessCapture:
    """Run the command inside macOS Seatbelt with clean environment and lifecycle receipts."""
    if sys.platform != "darwin":
        raise SandboxUnavailableError("macOS Seatbelt sandbox requires macOS")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("sandbox requires a positive finite deadline")

    sandbox_exec = _find_sandbox_exec()
    spec.private_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    assert_no_reparse(spec.private_root)

    for mount in spec.mounts:
        assert_no_reparse(mount.source)
        if mount.credential_filtered:
            from .local_workspace_sandbox import workspace_inventory

            _, excluded = workspace_inventory(mount.source)
            if excluded:
                raise SandboxUnavailableError("credential-filtered workspace contains excluded entries")

    private_home = spec.private_root / "home"
    private_tmp = spec.private_root / "tmp"
    private_home.mkdir(exist_ok=True, mode=0o700)
    private_tmp.mkdir(exist_ok=True, mode=0o700)

    host_home = Path.home()
    profile_text = build_seatbelt_profile(
        spec,
        host_home=host_home,
        private_home=private_home,
        private_tmp=private_tmp,
    )
    profile_path = spec.private_root / "seatbelt.sb"
    atomic_write(profile_path, profile_text.encode("utf-8"))

    gradle = next(
        (mount.source for mount in spec.mounts if mount.target == "/gradle-cache"),
        private_home / ".gradle",
    )
    gradle.mkdir(parents=True, exist_ok=True)

    path_entries: list[str] = []
    if spec.java_home is not None:
        java = Path(spec.java_home)
        if not any(
            mount.readonly and (java == mount.source or java.is_relative_to(mount.source))
            for mount in spec.mounts
        ):
            raise ValueError("Java home must have an explicit read-only sandbox grant")
        path_entries.append(str(java / "bin"))
    git_home = spec.environment.get("MODPORT_GIT_HOME")
    if git_home:
        git_dir = Path(git_home)
        if not any(
            mount.target == "/git-home" and mount.readonly and (git_dir == mount.source or git_dir.is_relative_to(mount.source))
            for mount in spec.mounts
        ):
            raise ValueError("Git executable directory needs an explicit read-only runtime grant")
        path_entries.append(str(git_dir))
    path_entries.append(_DEFAULT_SANDBOX_PATH)

    environment = {
        "HOME": str(private_home),
        "TMPDIR": str(private_tmp),
        "TEMP": str(private_tmp),
        "TMP": str(private_tmp),
        "GRADLE_USER_HOME": str(gradle),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": os.pathsep.join(path_entries),
    }
    if spec.java_home is not None:
        environment["JAVA_HOME"] = str(spec.java_home)
    environment.update(spec.environment)

    translated = translate_sandbox_paths(spec.argv, spec.mounts)
    if not Path(translated[0]).is_absolute():
        raise ValueError("native sandbox executable must be absolute")

    record: dict[str, object] = {
        "schema_version": 1,
        "sandbox_kind": "macos_seatbelt",
        "network_policy": spec.network_policy,
        "mounts": [{"source": str(m.source), "readonly": m.readonly} for m in spec.mounts],
        "state": "preparing",
        "process_cleanup_confirmed": False,
        "permissions_cleanup_confirmed": False,
    }

    def publish() -> None:
        atomic_write(
            spec.private_root / "sandbox-lifecycle.json",
            (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"),
        )

    process = None
    cleanup_errors: list[str] = []
    try:
        publish()
        with open(os.devnull, "rb") as devnull:
            process = spawn_trusted(
                [sandbox_exec, "-f", str(profile_path), "--", *translated],
                cwd=spec.cwd,
                environment=environment,
                stdin=devnull,
                memory_limit_bytes=spec.memory_limit_bytes,
            )
        record.update(state="running", pid=process.pid)
        publish()
        return capture_started_process(
            process,
            timeout=timeout,
            max_output_bytes=max_output_bytes,
            on_chunk=on_chunk,
        )
    finally:
        if process is not None:
            try:
                terminate_tree(process)
            except Exception as exc:
                cleanup_errors.append(str(exc))
            confirmed = _verify_descendants_gone(process.pid)
            record["process_cleanup_confirmed"] = confirmed
            if not confirmed:
                cleanup_errors.append("process cleanup unconfirmed after Seatbelt execution")
        else:
            record["process_cleanup_confirmed"] = True
        # Seatbelt policies are process-scoped and do not mutate host ACLs.
        record["permissions_cleanup_confirmed"] = not cleanup_errors
        record["state"] = "cleanup_pending" if cleanup_errors else "closed"
        if cleanup_errors:
            record["cleanup_errors"] = cleanup_errors
        publish()
        if cleanup_errors:
            raise SandboxCleanupError("; ".join(cleanup_errors))


def main(argv: Sequence[str] | None = None) -> int:
    """Host launcher entrypoint for audited macOS Seatbelt execution."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--timeout", type=float, required=True)
    arguments = parser.parse_args(argv)
    path = arguments.spec.absolute()
    descriptor = safe_open(path.parent, path.name)
    with os.fdopen(descriptor, "r", encoding="utf-8") as source:
        value = json.load(source)
    mounts = [
        SandboxMount(
            Path(item["source"]),
            item["target"],
            item["readonly"],
            item.get("credential_filtered", False),
        )
        for item in value.pop("mounts")
    ]
    if value.get("java_home"):
        value["java_home"] = Path(value["java_home"])
    spec = MacOSSandboxSpec(mounts=mounts, **value)

    def output(name: str, data: bytes) -> None:
        stream = sys.stdout.buffer if name == "stdout" else sys.stderr.buffer
        stream.write(data)
        stream.flush()

    try:
        result = run_macos_sandbox(spec, timeout=arguments.timeout, on_chunk=output)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"native sandbox unavailable: {exc}", file=sys.stderr)
        return 69
    return 124 if result.timed_out else (result.returncode or 0)


if __name__ == "__main__":
    raise SystemExit(main())
