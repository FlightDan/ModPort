"""Compile conventional Java sources in a separate authenticated MDK skeleton."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any

from .build_preparation import UnsupportedBuildLayout, locked_probe_files
from .models import LockedManifest


def probe_java_home(root: Path | str, manifest: LockedManifest | Mapping[str, Any]) -> Path:
    from .handlers import _locked_java_executable

    locked = manifest if isinstance(manifest, LockedManifest) else LockedManifest.from_mapping(manifest)
    executable = _locked_java_executable(Path(root).absolute(), locked)
    if executable.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("probe Java executable exceeds expected launcher size")
    return executable.parent.parent


def prepare_source_probe(
    root: Path | str,
    work: Path | str,
    manifest: LockedManifest | Mapping[str, Any],
) -> tuple[Path, tuple[tuple[str, str], ...], dict[str, Any]]:
    root_p, work_p = Path(root).resolve(), Path(work).absolute()
    if work_p.resolve() != work_p or not work_p.is_relative_to(root_p):
        raise ValueError("source probe input must be a contained regular workspace")
    files, properties = locked_probe_files(manifest, root_p / "toolchains/mdk")
    source = work_p / "src/main/java"
    if source.resolve() != source or not source.is_dir():
        raise UnsupportedBuildLayout(["conventional src/main/java is unavailable"])
    copied: dict[str, bytes] = {}
    total = 0
    for visited, path in enumerate(source.rglob("*")):
        if visited >= 20000:
            raise UnsupportedBuildLayout(["source probe directory traversal limit reached"])
        if path.is_symlink() or path.resolve() != path.absolute():
            raise ValueError("source probe rejects symlinked input")
        if path.is_dir():
            continue
        if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
            raise UnsupportedBuildLayout(["source probe input exceeds file limit"])
        data = path.read_bytes()
        total += len(data)
        if total > 32 * 1024 * 1024 or len(copied) >= 10000:
            raise UnsupportedBuildLayout(["source probe input exceeds aggregate limit"])
        copied[path.relative_to(work_p).as_posix()] = data
    if not any(name.endswith(".java") for name in copied):
        raise UnsupportedBuildLayout(["no conventional Java sources to compile"])
    parent = root_p / "workspaces" / "source-probes"
    if parent.resolve() != parent.absolute():
        raise ValueError("source probe output parent contains a symlink")
    parent.mkdir(parents=True, exist_ok=True)
    probe = Path(tempfile.mkdtemp(prefix="candidate-", dir=parent))
    for relative, (data, mode) in files.items():
        path = probe / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)
        path.chmod(mode)
    for relative, data in copied.items():
        path = probe / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)
    record = {
        "scope": "provisional_mdk_source_compile",
        "source_files": sorted(copied),
        "configuration_files": sorted(files),
        "required_properties": dict(properties),
        "original_build_preserved": True,
        "project_build_verified": False,
        "acceptance_evidence": False,
    }
    return probe, properties, record


def compile_source_probe(
    root: Path | str,
    workspace: Path | str,
    manifest: LockedManifest | Mapping[str, Any],
    *,
    timeout_seconds: float = 600.0,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run an isolated provisional MDK source compilation without mutating the ephemeral workspace."""
    from . import handlers

    root_p = Path(root).resolve()
    work_p = Path(workspace).resolve()
    try:
        probe, properties, record = prepare_source_probe(root_p, work_p, manifest)
    except UnsupportedBuildLayout as error:
        return {
            "status": "failed",
            "process_executed": False,
            "compile_scope": "unavailable",
            "diagnostic_code": "target_build_configuration_missing",
            "detail": str(error),
            "log_text": "",
            "record": None,
        }
    identity = (probe.stat().st_dev, probe.stat().st_ino)
    try:
        from dispatcher_sdk.core._shell_env import windows_needs_utf8_override

        java_home = probe_java_home(root_p, manifest)
        prop_args = [f"-P{k}={v}" for k, v in dict(properties).items()]
        needs_utf8 = bool(windows_needs_utf8_override())
        jvmargs = "-Xmx1536m -Dfile.encoding=UTF-8" if needs_utf8 else "-Xmx1536m"
        encoding_args = ["-Dfile.encoding=UTF-8"] if needs_utf8 else []
        args = handlers._sandboxed_build_command(
            root_p,
            probe,
            [
                "bash", "/workspace/gradlew", "--no-daemon", "--max-workers=1",
                f"-Dorg.gradle.jvmargs={jvmargs}", *encoding_args, *prop_args, "compileJava",
            ],
            java_home=java_home,
        )
        log = root_p / "logs" / "source-compile-probe.log"
        timed_out = False
        try:
            proc = handlers._exec(args, cwd=root_p, log=log, timeout=timeout_seconds, cancel_check=cancel_check)
            returncode, output = proc.returncode, proc.stdout or ""
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            returncode = 124
            raw_out = exc.stdout or ""
            output = raw_out.decode("utf-8", errors="replace") if isinstance(raw_out, bytes) else str(raw_out)
        compiler_error = any(
            m.group("source") in record["source_files"]
            for m in re.finditer(
                r"(?m)^[ \t]*(?:/workspace/)?(?P<source>src/main/java/[^\r\n]+?\.java):[1-9]\d*: error:",
                output,
            )
        )
        diagnostic_only = not timed_out and compiler_error
        ok = returncode == 0 or diagnostic_only
        diag_code = None if returncode == 0 else ("source_compile_probe_timeout" if timed_out else "provisional_source_compile_failed")
        return {
            "status": "completed" if ok else "failed",
            "process_executed": True,
            "probe_returncode": returncode,
            "compile_scope": record["scope"],
            "diagnostic_code": diag_code,
            "detail": "Provisional locked-MDK source compilation completed.",
            "log_text": output[:4 * 1024 * 1024],
            "record": record,
        }
    finally:
        parent = root_p / "workspaces/source-probes"
        if (
            probe.exists()
            and probe.parent == parent
            and probe.resolve() == probe.absolute()
            and (probe.stat().st_dev, probe.stat().st_ino) == identity
        ):
            shutil.rmtree(probe, ignore_errors=True)
