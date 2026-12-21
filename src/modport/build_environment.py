"""Build, sandbox, toolchain, and locked-environment (@step environment) helpers for ModPort 2.0.0."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any
from uuid import uuid4
from xml.etree import ElementTree

import httpx

from dispatcher_sdk.workflows import StepContext

from .atomic_resource import assert_host_entry, atomic_publish_file, hold_flock, remove_staging_path
from .environment_repair import (
    CENTRAL_MIRROR_INIT, GRADLE_OPTIONS, REPAIR_ACTIONS, EnvironmentAttempt, EnvironmentFailure, classify,
    windows_daemon_failure,
)
from .environment_build_cache import (
    MAVEN_METADATA,
    MAVEN_METADATA_MIRROR,
    MAX_NEOFORGE_METADATA_BYTES,
    NEOFORGE_METADATA_CACHE_SCHEMA,
    NEOFORGE_UNPINNED_METADATA_CACHE_SCHEMA,
    NEOFORGE_UNPINNED_METADATA_TTL_SECONDS,
    EnvironmentBuildCache,
    load_neoforge_metadata_cache_locked,
    neoforge_metadata_cache_location,
    publish_neoforge_metadata_cache,
    read_neoforge_metadata_cache,
)
from .http_transport import fetch_bounded_bytes
from .evidence import current_lock_fds, ensure_run_directory, file_digest
from .manifest import canonical_json, select_neoforge_candidate
from .models import LockedManifest, MigrationRequest, NeoForgeVersionCandidate
from .platform_files import assert_no_reparse, atomic_write, file_os as os, metadata_is_host_owned
from .platform_matrix import (
    extract_declared_java_version,
    gradle_supports_bootstrap_java,
    infer_gradle_for_target,
    infer_java_for_minecraft,
    normalize_java_major,
    normalize_loader,
    synthesize_target_mdk_skeleton,
)
from .sdk_compat import sdk_release
from .telemetry import extract_public_last_message, probe_process, redact, run_process
from .triad_contracts import run_dir_from_ctx, triad_step
from .workflow import DEFAULT_AGENT_MODEL, DEFAULT_REASONING_EFFORT, PARTIAL_TARGET_BUILD_STAGE, WORKFLOW_VERSION
from .workspace import project_path, project_relative, workspace_context

MIN_CLIENT_LAUNCH_SECONDS = 120.0
MDK_REPOSITORY_TEMPLATE = "https://github.com/NeoForgeMDKs/MDK-{minecraft}-ModDevGradle.git"
FORGE_BASELINE_INIT = (
    "// ModPort cold-cache compatibility overlay for legacy ForgeGradle.\n"
    "import org.gradle.api.tasks.compile.JavaCompile\n"
    "allprojects {\n    repositories {\n"
    "        maven { url = uri('https://maven.minecraftforge.net/') }\n"
    "        maven { url = uri('https://libraries.minecraft.net/') }\n"
    "        mavenCentral()\n    }\n"
    "    tasks.withType(JavaCompile).configureEach {\n"
    "        if (options.encoding == null) {\n"
    "            options.encoding = 'UTF-8'\n"
    "        }\n"
    "    }\n}\n"
)
_PARTIAL_TARGET_TASK_GUARD = """import org.gradle.api.tasks.testing.Test
def runtimeTasks = ['check', 'test', 'runData', 'runClient', 'runServer', 'runGameTestServer'] as Set
gradle.projectsEvaluated {
    def declared = gradle.rootProject.allprojects.collectMany { project ->
        def runs = project.extensions.findByName('neoForge')?.runs?.names ?: []
        def neoForgeTasks = runs.collect { 'run' + it.capitalize() }
        project.tasks.names.findAll { name ->
            runtimeTasks.contains(name) || neoForgeTasks.contains(name)
        }.collect { name -> project.path == ':' ? ':' + name : project.path + ':' + name }
    }
    gradle.startParameter.excludedTaskNames += declared
}
gradle.taskGraph.whenReady { graph ->
    graph.allTasks.each { task ->
        def taskType = task.class
        while (taskType != null && taskType.name != 'net.neoforged.moddevgradle.internal.RunGameTask') { taskType = taskType.superclass }
        if (runtimeTasks.contains(task.name) || task instanceof Test || taskType != null) task.enabled = false
    }
}
"""
_GRADLE_TASK_RE = re.compile(r":?[A-Za-z0-9_.:-]+")


def _unwrap_map(val: Any) -> dict[str, Any]:
    data = getattr(val, "data", val)
    return dict(data) if isinstance(data, Mapping) else {}


def business_gates_disabled(value: Any) -> bool:
    if isinstance(value, Mapping):
        opts = value.get("options") if isinstance(value.get("options"), Mapping) else value
        return bool(opts.get("business_gates_disabled", True))
    opts = getattr(value, "options", None)
    return bool(opts.get("business_gates_disabled", True)) if isinstance(opts, Mapping) else True


def compile_package_scope(value: Any) -> bool:
    def _has_cp(c: Any) -> bool:
        if not isinstance(c, Mapping):
            return False
        if c.get("validation_scope") == "compile_package":
            return True
        pol = c.get("validation_policy")
        return isinstance(pol, Mapping) and pol.get("scope") == "compile_package"

    if isinstance(value, Mapping):
        return any(_has_cp(c) for c in (value, value.get("request"), value.get("definition"), value.get("options")))
    return any(
        _has_cp(m := getattr(value, a, None)) or (isinstance(m, Mapping) and _has_cp(m.get("request")))
        for a in ("options", "payload")
    )


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, (canonical_json(value) + "\n").encode("utf-8"))


def _remaining_timeout(deadline_or_ctx: Any, maximum: float) -> float:
    monotonic_deadline = getattr(deadline_or_ctx, "_deadline", None)
    if isinstance(monotonic_deadline, (int, float)):
        maximum = min(maximum, monotonic_deadline - time.monotonic())
        if maximum <= 0:
            raise TimeoutError("environment step deadline exhausted")
    deadline = None
    if isinstance(deadline_or_ctx, (int, float)) and not isinstance(deadline_or_ctx, bool):
        deadline = float(deadline_or_ctx)
    elif isinstance(deadline_or_ctx, Mapping):
        deadline = deadline_or_ctx.get("deadline_epoch")
    else:
        opts = getattr(deadline_or_ctx, "options", None)
        if isinstance(opts, Mapping):
            deadline = opts.get("deadline_epoch")
    if deadline is None:
        return float(maximum)
    rem = float(deadline) - time.time()
    if rem <= 0:
        raise TimeoutError("run wall-clock budget exhausted")
    return min(float(maximum), rem)


def _exec(
    args: Sequence[str],
    *,
    cwd: Path,
    log: Path,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    combine_output: bool = True,
    input_text: str | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    if not args or any(not isinstance(item, str) or "\x00" in item for item in args):
        raise ValueError("invalid subprocess argument")
    run_root = log.parent.parent if log.parent.name == "logs" else None
    kw: dict[str, Any] = {
        "cwd": cwd,
        "log": log,
        "timeout": timeout,
        "env": env,
        "pass_fds": current_lock_fds(),
        "combine_output": combine_output,
        "input_text": input_text,
    }
    if cancel_check is not None:
        kw["cancel_check"] = cancel_check
    if run_root is not None:
        with workspace_context(run_root):
            try:
                return run_process(args, **kw)
            except TypeError:
                kw.pop("cancel_check", None)
                return run_process(args, **kw)
    try:
        return run_process(args, **kw)
    except TypeError:
        kw.pop("cancel_check", None)
        return run_process(args, **kw)


def preflight_opencode_host(
    root: Path,
    *,
    model: str = DEFAULT_AGENT_MODEL,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Verify the real SDK AgentApp + ModPortModelClient path before starting a Run."""
    root_p = Path(root)
    if root_p.is_symlink() or not root_p.is_dir() or root_p.resolve() != root_p.absolute():
        raise RuntimeError("OpenCode host preflight requires a regular Run directory")
    root_p = root_p.resolve()
    header_path = root_p / "run.json"
    if header_path.is_file():
        deadline = json.loads(header_path.read_text(encoding="utf-8")).get("deadline_epoch")
        if isinstance(deadline, (int, float)) and not isinstance(deadline, bool):
            timeout = min(timeout, float(deadline) - time.time())
            if timeout <= 0:
                raise TimeoutError("original Run deadline is exhausted before host preflight")

    from dispatcher_sdk.agents import AgentApp, ApplicationSpec
    from .opencode_provider import ModPortModelClient, resolve_model_id

    log_path = root_p / "artifacts" / "host-preflight" / "opencode.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    prompt = 'Do not use tools or read files. Return exactly one JSON object and no other text: {"modport_preflight":"ok"}'
    preflight_ws = ensure_run_directory(root_p, root_p / "artifacts" / "host-preflight" / "workspace")
    state_dir = ensure_run_directory(root_p, root_p / "artifacts" / "host-preflight" / "agent-state")
    spec = ApplicationSpec(
        {
            "preflight": {
                "prompt_text": prompt,
                "runtime": {"name": "durable", "model": resolve_model_id(model), "reasoning": reasoning_effort},
                "workspace": {"mode": "persistent", "path": str(preflight_ws)},
                "files": {"mode": "tools", "read": [], "write": []},
                "tools": {"shell": False},
                "lifetime": "task",
                "instance": {"mode": "per_task"},
                "session": {"mode": "keyed", "key": "scope_key"},
            }
        },
        defaults={"budget": {"seconds": max(1, int(timeout)), "tokens": None, "agent_calls": 8, "model_turns": 4}},
    )
    try:
        with AgentApp(
            spec,
            state_dir=state_dir,
            base_dir=root_p,
            workspace_roots=[preflight_ws],
            model_client=ModPortModelClient(),
            start_triggers=False,
        ) as app:
            call = app.invoke(
                "preflight",
                {"scope_key": "host-preflight", "instruction": prompt},
                request_id=f"host-preflight-{uuid4().hex[:8]}",
                session_key="host-preflight",
                workspace=preflight_ws,
                timeout=max(1.0, timeout),
            )
            raw_response = call.wait(timeout=max(1.0, timeout))
    except (TimeoutError, OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"OpenCode host preflight failed: {redact(str(exc))}") from exc
    response_text = raw_response if isinstance(raw_response, str) else json.dumps(raw_response, ensure_ascii=False)
    log_path.write_text(response_text + "\n", encoding="utf-8")
    message = extract_public_last_message(response_text) or redact(response_text)
    try:
        value = json.loads(message)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"OpenCode host preflight returned non-JSON output; inspect {log_path}") from exc
    if not isinstance(value, Mapping) or value.get("modport_preflight") != "ok":
        raise RuntimeError(f"OpenCode host preflight returned unexpected response; inspect {log_path}")
    res = {
        "schema_version": 1,
        "status": "passed",
        "model": model,
        "tools": "disabled",
        "session": "isolated",
        "exit_code": 0,
        "log": project_relative(root_p, log_path).as_posix(),
        "checked_at": time.time(),
    }
    _write_json(root_p / "artifacts" / "host-preflight" / "result.json", res)
    return res


preflight_codex_host = preflight_opencode_host


def _host_environment_build_cache(request: Mapping[str, Any]):
    dep_store = request.get("dependency_cache")
    if dep_store is None:
        return None
    dep_path = Path(str(dep_store))
    if not dep_path.is_absolute() or ".." in dep_path.parts:
        raise ValueError("dependency_cache must be an absolute path without traversal")
    return EnvironmentBuildCache(Path(os.path.abspath(dep_path)).parent / "environment-cache")


def _locked_java_executable(root: Path, manifest: LockedManifest, *, launcher: bool = False) -> Path:
    from .shared_environment import shared_environment_layout

    relative = manifest.java_toolchain.get("executable", "")
    if launcher:
        relative = manifest.java_toolchain.get("launcher_executable", relative)
    path = Path(relative)
    if not relative or path.is_absolute() or ".." in path.parts:
        raise RuntimeError("locked Java executable escapes its verified cache")
    layout = shared_environment_layout(root)
    if layout.gradle_user_home is None:
        raise RuntimeError("locked Java requires its manifest Gradle version")
    cache = layout.gradle_user_home
    executable = cache / path
    current = cache
    if current.exists() or current.is_symlink():
        assert_no_reparse(current)
        for comp in path.parts:
            current /= comp
            if current.exists() or current.is_symlink():
                assert_no_reparse(current)
        if executable.is_file() and executable.resolve() == executable.absolute():
            return executable
    raise RuntimeError("locked Java executable is unavailable in its verified cache")


def _locked_java_home(root: Path) -> Path:
    data = json.loads((root / "artifacts" / "locked-manifest.json").read_text(encoding="utf-8"))
    return _locked_java_executable(root, LockedManifest.from_mapping(data), launcher=True).parent.parent


def _sandboxed_build_command(
    root: Path,
    workspace: Path,
    args: Sequence[str],
    *,
    cache_name: str = "gradle-cache",
    java_home: Path | None = None,
    environment: Mapping[str, str] | None = None,
    readonly_workspace: bool = False,
    gradle_ro_cache: Path | None = None,
    operation: Any = None,
    timeout_seconds: float | None = None,
    writable_workspace_paths: Sequence[str] = (),
    artifact_runtime_directory: Path | str | None = None,
    artifact_init_script: Path | str | None = None,
    runtime_selection: Mapping[str, Any] | None = None,
    _defer_shared_lease: bool = False,
) -> list[str]:
    """Build credential-free bubblewrap invocation for Gradle or Java commands."""
    from .dependency_cache import dependency_mounts
    from .local_workspace_sandbox import prepare_external_build
    from .sandbox_git import shared_git_command
    from .sandbox_launch import ephemeral_readonly_mounts, normalize_sandbox_environment, wrap_headless_display
    from .shared_gradle import leased_build, shared_jdk_installations, shared_layout, shared_support
    from .target_runtime import clear_pending_runtime_tx, cow_runtime_writable, prepare_target_runtime, reject_runtime_override
    from .target_session import harness_support_directory, nested_gradle_environment, reject_nested_gradle_override

    from .runtime_selection import validate_runtime_selection

    validated_sel = validate_runtime_selection(runtime_selection) if runtime_selection is not None else None
    locked_file = Path(root) / "artifacts/locked-manifest.json"
    if (len(args) >= 2 and args[1] == "/workspace/gradlew" and locked_file.is_file()
            and not locked_file.is_symlink()):
        locked = json.loads(locked_file.read_text(encoding="utf-8"))
        toolchain = locked.get("java_toolchain") or {}
        if toolchain.get("launcher_executable"):
            java_home = _locked_java_executable(Path(root), LockedManifest.from_mapping(locked), launcher=True).parent.parent
        if toolchain.get("gradle_options"):
            options = _gradle_repair_options(Path(root), toolchain["gradle_options"].split(","))
            args = [*args[:2], *options, *args[2:]]
    eff_operation = operation
    if validated_sel is not None and operation is not None:
        if isinstance(operation, Mapping):
            merged_opts = dict(operation.get("options") or {})
            merged_opts.setdefault("target_runtime_selection", dict(validated_sel))
            eff_operation = {**operation, "options": merged_opts}
        else:
            from dataclasses import replace as _dc_replace, is_dataclass as _is_dc
            cur_opts = dict(getattr(operation, "options", None) or {})
            cur_opts.setdefault("target_runtime_selection", dict(validated_sel))
            if _is_dc(operation):
                eff_operation = _dc_replace(operation, options=cur_opts)
    reject_runtime_override(environment)
    reject_nested_gradle_override(environment)
    if eff_operation is not None or environment is not None:
        environment = normalize_sandbox_environment(eff_operation, environment)
        args = wrap_headless_display(args, environment=environment)
    if os.name == "nt":
        from .windows_build import build_command as _windows_build_command

        return _windows_build_command(
            root,
            workspace,
            args,
            cache_name=cache_name,
            java_home=java_home,
            environment=environment,
            readonly_workspace=readonly_workspace,
            gradle_ro_cache=gradle_ro_cache,
            operation=eff_operation,
            timeout_seconds=timeout_seconds,
            writable_workspace_paths=writable_workspace_paths,
            artifact_runtime_directory=artifact_runtime_directory,
            artifact_init_script=artifact_init_script,
            runtime_selection=validated_sel,
            _defer_shared_lease=_defer_shared_lease,
        )
    if sys.platform == "darwin":
        from .macos_build import build_command as _macos_build_command

        return _macos_build_command(
            root,
            workspace,
            args,
            cache_name=cache_name,
            java_home=java_home,
            environment=environment,
            readonly_workspace=readonly_workspace,
            gradle_ro_cache=gradle_ro_cache,
            operation=eff_operation,
            timeout_seconds=timeout_seconds,
            writable_workspace_paths=writable_workspace_paths,
            artifact_runtime_directory=artifact_runtime_directory,
            artifact_init_script=artifact_init_script,
            runtime_selection=validated_sel,
            _defer_shared_lease=_defer_shared_lease,
        )
    external = prepare_external_build(
        root,
        workspace,
        args,
        cache_name=cache_name,
        java_home=java_home,
        environment=environment,
        readonly_workspace=readonly_workspace,
        gradle_ro_cache=gradle_ro_cache,
        operation=eff_operation,
        timeout_seconds=timeout_seconds,
        writable_workspace_paths=writable_workspace_paths,
    )
    if external is not None:
        if _defer_shared_lease:
            return external
        ext_layout = shared_layout(root, workspace, eff_operation, runtime_selection=validated_sel)
        return leased_build(root, workspace, external, eff_operation, layout=ext_layout)
    shared = shared_layout(root, workspace, eff_operation, runtime_selection=validated_sel)
    storage_support = shared_support(root, shared) if shared is not None else None
    target_runtime, effective_environment = prepare_target_runtime(root, eff_operation, environment=environment)
    try:
        if sys.platform in {"msys", "cygwin"}:
            raise RuntimeError(
                "MSYS2/Cygwin Python cannot run Windows AppContainer or Linux bubblewrap; "
                "use native Windows CPython (AppContainer) or WSL2 Linux with bubblewrap installed"
            )
        if shutil.which("bwrap") is None:
            raise RuntimeError("bubblewrap is required for untrusted Gradle execution")
        if not re.fullmatch(r"[a-z][a-z0-9-]*", cache_name):
            raise ValueError("invalid isolated Gradle cache name")
        cache = shared.gradle_user_home if shared is not None else root / "toolchains" / cache_name
        cache.mkdir(parents=True, exist_ok=True)
        if (cache / "init.gradle").exists() or (cache / "init.gradle.kts").exists() or (cache / "init.d").exists():
            raise RuntimeError("isolated Gradle cache contains an untrusted automatic init script")
        seed_mounts, args = dependency_mounts(root, args)
        command = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid"]
        for path in ("/usr", "/bin", "/lib", "/lib64"):
            if Path(path).exists():
                command.extend(["--ro-bind", path, path])
        command.extend(["--dir", "/etc"])
        public_etc = [
            "/etc/alternatives", "/etc/ssl/certs", "/etc/ssl/openssl.cnf", "/etc/fonts", "/etc/X11",
            "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/passwd", "/etc/group", "/etc/localtime",
            *(str(p) for p in Path("/etc").glob("java-*-openjdk")),
        ]
        for path in public_etc:
            if Path(path).exists():
                command.extend(["--ro-bind", path, path])
        path_value = "/usr/local/bin:/usr/bin:/bin"
        if java_home is not None:
            resolved_jh = java_home.resolve()
            if not (resolved_jh / "bin" / "java").is_file():
                raise RuntimeError("locked Java home is invalid")
            command.extend(["--ro-bind", str(resolved_jh), "/java-home"])
            path_value = "/java-home/bin:" + path_value
        from .git_installer import discover_git_runtime

        discovered_git = discover_git_runtime(root, which_fn=shutil.which)
        if discovered_git is not None:
            resolved_git_exe = discovered_git.git_executable.resolve()
            resolved_git_home = discovered_git.git_home.resolve()
            if not any(
                resolved_git_exe == Path(prefix) or Path(prefix) in resolved_git_exe.parents
                for prefix in ("/usr", "/bin", "/lib", "/lib64")
            ) and resolved_git_home not in {Path("/"), Path("/tmp"), Path("/workspace")}:
                command.extend(["--ro-bind", str(resolved_git_home), str(resolved_git_home)])
                path_value = str(resolved_git_exe.parent) + ":" + path_value
        command.extend([
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--dir", "/tmp/home",
            "--ro-bind" if readonly_workspace else "--bind", str(workspace), "/workspace",
            "--bind", str(cache), "/gradle-cache",
            "--clearenv", "--setenv", "PATH", path_value,
            "--setenv", "HOME", "/tmp/home", "--setenv", "GRADLE_USER_HOME", "/gradle-cache",
            "--setenv", "LANG", "C.UTF-8",
        ])
        from .shared_environment import storage_root as _active_storage_root

        auth_storage = (
            Path(shared.storage_root).resolve()
            if (shared is not None and getattr(shared, "storage_root", None) is not None)
            else Path(_active_storage_root()).resolve()
        )
        allowed_cache_mounts = {
            ".modport/caches/gradle-build-cache": auth_storage / "toolchains" / "gradle-cache" / "build-cache-v1",
            ".modport/caches/minecraft-artifacts": auth_storage / "toolchains" / "gradle-cache" / "minecraft-artifacts",
        }
        cache_mounts_to_bind: list[tuple[Path, str]] = []
        for cache_mount_rel, expected_host_dir in allowed_cache_mounts.items():
            link_p = workspace / cache_mount_rel
            if link_p.is_symlink():
                if expected_host_dir.is_symlink():
                    raise PermissionError(f"host cache mount target must not be a symlink: {cache_mount_rel}")
                target_cache = link_p.resolve()
                if target_cache != expected_host_dir.resolve():
                    raise PermissionError(f"unauthorized workspace cache symlink target for {cache_mount_rel}")
                if target_cache.is_dir():
                    cache_mounts_to_bind.append((target_cache, f"/workspace/{cache_mount_rel}"))
        caches_parent = workspace / ".modport/caches"
        if (
            cache_mounts_to_bind
            and caches_parent.is_dir()
            and not caches_parent.is_symlink()
            and not caches_parent.parent.is_symlink()
        ):
            # Overlay the real .modport/caches dir with tmpfs so Linux mount(2) does not
            # dereference dangling host symlinks inside bwrap's minimal rootfs.
            command.extend(["--tmpfs", "/workspace/.modport/caches"])
            for target_cache, sandbox_dest in cache_mounts_to_bind:
                command.extend(["--ro-bind", str(target_cache), sandbox_dest])
        op_stage = operation.get("stage_id") if isinstance(operation, Mapping) else getattr(operation, "stage_id", None)
        if target_runtime is not None:
            rt_mode = "--ro-bind" if (operation is not None and not cow_runtime_writable(operation)) else "--bind"
            command.extend([rt_mode, str(target_runtime), "/modport-runtime"])
        if gradle_ro_cache is not None:
            dep_seed = Path(gradle_ro_cache)
            if not dep_seed.is_absolute() or dep_seed.is_symlink() or not dep_seed.is_dir() or not (dep_seed / "modules-2").is_dir():
                raise RuntimeError("verified read-only Gradle cache is unavailable")
            command.extend(["--ro-bind", str(dep_seed), "/gradle-ro-cache", "--setenv", "GRADLE_RO_DEP_CACHE", "/gradle-ro-cache"])
        ro_diag = bool(readonly_workspace and op_stage == "supervisor")
        if shared is not None:
            command.extend([
                "--ro-bind", str(storage_support), "/modport-storage-support",
                "--ro-bind" if ro_diag else "--bind", str(shared.gradle_build_cache), "/modport-build-cache",
            ])
            for src, dst in ((shared.project_build_root, "/modport-build"), (shared.project_cache_root, "/modport-project-cache"), (shared.minecraft_artifacts_root, "/modport-minecraft-artifacts")):
                if src is not None:
                    if ro_diag and dst in {"/modport-build", "/modport-project-cache"}:
                        command.extend(["--tmpfs", dst])
                    else:
                        command.extend(["--ro-bind" if ro_diag else "--bind", str(src), dst])
            if ro_diag:
                command.extend(["--setenv", "MODPORT_READONLY_DIAGNOSTIC", "true"])
            if shared.minecraft_artifacts_root is not None:
                command.extend(["--setenv", "MODPORT_MINECRAFT_ARTIFACTS", "/modport-minecraft-artifacts"])
        support = harness_support_directory(root, operation)
        if support.is_dir():
            if support.is_symlink() or support.resolve() != support.absolute():
                raise RuntimeError("unsafe client harness support directory")
            command.extend(["--ro-bind", str(support), "/modport-support"])
            launcher = support / "gradle-launch.py"
            if shared is None and launcher.is_file() and not launcher.is_symlink():
                inits = ["/modport-dependency.init.gradle"] if "/modport-dependency.init.gradle" in seed_mounts else []
                for k, v in nested_gradle_environment("/gradle-cache", "/modport-support/gradle-launch.py", inits, readonly_workspace=readonly_workspace).items():
                    command.extend(["--setenv", k, v])
        if shared is not None:
            scripts = ["/modport-storage-support/shared.init.gradle"]
            if "/modport-dependency.init.gradle" in seed_mounts:
                scripts.insert(0, "/modport-dependency.init.gradle")
            for k, v in nested_gradle_environment(
                "/gradle-cache", "/modport-storage-support/gradle-launch.py", scripts,
                build_root="/modport-build" if shared.project_build_root else None,
                project_cache_root="/modport-project-cache" if shared.project_cache_root else None,
                build_cache="/modport-build-cache", world_reset=shared.reset_world,
                readonly_workspace=readonly_workspace,
            ).items():
                command.extend(["--setenv", k, v])
            if tuple(args[:2]) == ("bash", "/workspace/gradlew"):
                args = ["python3", "/modport-storage-support/gradle-launch.py", "--", *args[1:]]
            elif "--" in args:
                sep = args.index("--")
                if tuple(args[sep + 1 : sep + 3]) == ("bash", "/workspace/gradlew"):
                    args = [*args[: sep + 1], "python3", "/modport-storage-support/gradle-launch.py", "--", *args[sep + 2 :]]
        wiring_support = root / "artifacts" / "harness-wiring"
        if wiring_support.exists():
            if not wiring_support.is_dir() or wiring_support.is_symlink() or wiring_support.resolve() != wiring_support.absolute() or any(p.is_symlink() for p in wiring_support.rglob("*")):
                raise RuntimeError("unsafe characterization wiring support directory")
            command.extend(["--ro-bind", str(wiring_support), "/modport-wiring"])
        op_opts = operation.get("options") if isinstance(operation, Mapping) else getattr(operation, "options", None)
        eff_art_rt = artifact_runtime_directory or (op_opts.get("artifact_runtime_directory") if isinstance(op_opts, Mapping) else None)
        eff_art_init = artifact_init_script or (op_opts.get("artifact_init_script") if isinstance(op_opts, Mapping) else None)
        if eff_art_rt is not None:
            rt_dir = Path(eff_art_rt)
            if not (rt_dir / "classes").is_dir() or any(p.is_symlink() for p in rt_dir.rglob("*")):
                raise RuntimeError("unsafe delivered artifact runtime directory")
            command.extend(["--ro-bind", str(rt_dir), "/modport-artifact"])
            if eff_art_init is not None:
                art_script = Path(eff_art_init)
                if art_script.parent != root / "artifacts" / "harness-wiring" or art_script.is_symlink() or not art_script.is_file():
                    raise RuntimeError("unsafe delivered artifact Gradle wiring")
                command.extend(["--setenv", "MODPORT_ARTIFACT_INIT_SCRIPT", "/modport-wiring/" + art_script.name])
        if java_home is not None:
            command.extend(["--setenv", "JAVA_HOME", "/java-home"])
        inst_paths = shared_jdk_installations(shared)
        if inst_paths:
            command.extend(["--setenv", "MODPORT_GRADLE_JDK_PATHS", ",".join(inst_paths)])
        reserved = {"PATH", "HOME", "GRADLE_USER_HOME", "GRADLE_RO_DEP_CACHE", "JAVA_HOME"}
        for k, v in sorted(effective_environment.items()):
            if not isinstance(k, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", k) or k in reserved or not isinstance(v, str) or "\x00" in v or "\n" in v:
                raise ValueError("invalid sandbox environment override")
            command.extend(["--setenv", k, v])
        command.extend(seed_mounts)
        command.extend(ephemeral_readonly_mounts(workspace, readonly_workspace=readonly_workspace, writable_workspace_paths=writable_workspace_paths))
        command.extend(["--chdir", "/workspace", *args])
        command = shared_git_command(root, workspace, command, readonly=readonly_workspace)
        if _defer_shared_lease:
            return command
        if shared is None:
            clear_pending_runtime_tx()
            return command
        return leased_build(root, workspace, command, eff_operation, layout=shared)
    except BaseException:
        clear_pending_runtime_tx()
        raise


def _forge_baseline_init(root: Path, *, cache_name: str = "gradle-cache") -> str:
    del cache_name
    init_path = root / "artifacts" / "harness-wiring" / "modport-forge-baseline.init.gradle"
    init_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(init_path, FORGE_BASELINE_INIT.encode("utf-8"))
    return str(init_path.resolve()) if (os.name == "nt" or sys.platform == "darwin") else "/modport-wiring/modport-forge-baseline.init.gradle"


def _java_version_output_matches(version_output: str, required_java: str) -> bool:
    req = str(required_java).strip()
    if not req:
        return False
    if req == "8":
        return bool(re.search(r'\bversion "(?:1\.8\.|8(?:[."]|$))', version_output))
    return bool(re.search(rf'\bversion "{re.escape(req)}(?:[."]|$|\b)', version_output))


def resolve_neoforge_versions(xml: bytes, minecraft_version: str) -> list[NeoForgeVersionCandidate]:
    root_el = ElementTree.fromstring(xml)
    candidates: list[NeoForgeVersionCandidate] = []
    parts = minecraft_version.split(".")
    coord = ".".join(parts[1:]) if len(parts) >= 3 and parts[0] == "1" else minecraft_version
    prefix = coord + "."
    for node in root_el.findall("./versioning/versions/version"):
        ver = (node.text or "").strip()
        if not ver.startswith(prefix):
            continue
        low = ver.lower()
        channel = "beta" if "beta" in low else ("stable" if not re.search(r"-(alpha|snapshot|rc|pr)", low) else "other")
        candidates.append(NeoForgeVersionCandidate(ver, channel, minecraft_version))
    return candidates


def _pinned_neoforge_candidate(metadata: bytes, request: Mapping[str, Any]) -> NeoForgeVersionCandidate:
    mc = str(request.get("target_minecraft", ""))
    ver = request.get("target_loader_version")
    if not isinstance(ver, str) or not ver.strip():
        raise ValueError("exact target NeoForge version is not pinned")
    cands = [c for c in resolve_neoforge_versions(metadata, mc) if c.version == ver]
    if len(cands) != 1:
        raise ValueError("metadata XML does not contain exactly one requested NeoForge version")
    return select_neoforge_candidate(cands, minecraft_version=mc)


def _metadata_cache_candidate(metadata: bytes, identity: Mapping[str, Any]) -> NeoForgeVersionCandidate:
    if identity.get("target_loader_version"):
        return _pinned_neoforge_candidate(metadata, identity)
    mc = str(identity.get("target_minecraft", ""))
    return select_neoforge_candidate(resolve_neoforge_versions(metadata, mc), minecraft_version=mc)


def _fetch_neoforge_metadata(url: str, source_kind: str, timeout_ctx: Any, request: Mapping[str, Any]):
    try:
        metadata, _, _, final_url = fetch_bounded_bytes(
            url,
            max_bytes=MAX_NEOFORGE_METADATA_BYTES,
            timeout=_remaining_timeout(timeout_ctx, 60),
            max_redirects=0,
            overflow_message="NeoForge metadata XML exceeds its size limit",
        )
    except httpx.TooManyRedirects as exc:
        raise ValueError("NeoForge metadata request redirected outside its allowlisted URL") from exc
    if final_url != url:
        raise ValueError("NeoForge metadata request redirected outside its allowlisted URL")
    if request.get("target_loader_version"):
        cand = _pinned_neoforge_candidate(metadata, request)
    else:
        mc = str(request.get("target_minecraft", ""))
        cand = select_neoforge_candidate(resolve_neoforge_versions(metadata, mc), minecraft_version=mc)
    return metadata, cand, {"kind": source_kind, "source_url": url, "verified_at_epoch": time.time()}


def _resolve_neoforge_metadata(root: Path, timeout_ctx: Any, request: Mapping[str, Any]) -> tuple[bytes, dict[str, Any]]:
    handoff_xml = root / "artifacts" / "handoff" / "files" / "toolchains" / "neoforge-maven-metadata.xml"
    handoff_lock = root / "artifacts" / "handoff" / "files" / "artifacts" / "locked-manifest.json"
    handoff_meta = None
    if request.get("target_loader_version") and handoff_xml.is_file() and handoff_lock.is_file():
        xml_bytes = handoff_xml.read_bytes()
        old_m = LockedManifest.from_mapping(json.loads(handoff_lock.read_text(encoding="utf-8")))
        handoff_meta = (xml_bytes, {
            "kind": "authenticated_artifact_only_handoff",
            "source_run_id": "handoff",
            "handoff_manifest_sha256": "",
            "locked_manifest_source_path": "artifacts/locked-manifest.json",
            "locked_manifest_sha256": file_digest(handoff_lock),
            "locked_manifest_digest": str(old_m.manifest_sha256 or ""),
            "metadata_source_path": "toolchains/neoforge-maven-metadata.xml",
            "metadata_sha256": sha256(xml_bytes).hexdigest(),
        })

    cache_loc = neoforge_metadata_cache_location(request)
    if cache_loc is not None:
        cached = read_neoforge_metadata_cache(*cache_loc, _metadata_cache_candidate)
        if request.get("target_loader_version") and handoff_meta is not None:
            _, mprov = publish_neoforge_metadata_cache(*cache_loc, handoff_meta[0], handoff_meta[1], _metadata_cache_candidate)
            return handoff_meta[0], {**handoff_meta[1], "cache_key": mprov["cache_key"], "cache_path": mprov["cache_path"], "cache_state": mprov.get("cache_state", "hit")}
        if cached is not None:
            return cached
    if handoff_meta is not None:
        return handoff_meta[0], {**handoff_meta[1], "cache_state": "disabled"}

    def _fetch_verified():
        errors: list[str] = []
        for url, kind in ((MAVEN_METADATA, "official_maven_metadata"), (MAVEN_METADATA_MIRROR, "qlu_maven_mirror")):
            try:
                meta, _, prov = _fetch_neoforge_metadata(url, kind, timeout_ctx, request)
            except Exception as exc:
                st = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else getattr(exc, "code", None)
                lbl = f"HTTP {st}" if type(st) is int else (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
                errors.append(f"{kind}: {lbl}")
                continue
            prov["metadata_sha256"] = sha256(meta).hexdigest()
            return (meta, {**prov, "cache_state": "disabled"}) if cache_loc is None else publish_neoforge_metadata_cache(*cache_loc, meta, prov, _metadata_cache_candidate)
        raise ValueError(f"no NeoForge metadata source succeeded ({'; '.join(errors)})")

    if cache_loc is None:
        return _fetch_verified()
    c_root, c_entry, key, ident = cache_loc
    lock_path = c_root / ".locks" / f"neoforge-metadata-fetch-{key}.lock"
    with hold_flock(lock_path, blocking=True, timeout=_remaining_timeout(timeout_ctx, 130)):
        if c_root.exists():
            assert_host_entry(c_root)
        assert_host_entry(lock_path.parent)
        assert_host_entry(lock_path)
        cached = load_neoforge_metadata_cache_locked(c_root, c_entry, key, ident, _metadata_cache_candidate)
        return cached if cached is not None else _fetch_verified()


def _hash_sandbox_java(gradle_home: Path, relative: Path) -> str:
    expected_name = "java.exe" if os.name == "nt" else "java"
    if relative.is_absolute() or ".." in relative.parts or len(relative.parts) < 4 or relative.parts[0] != "jdks" or relative.parts[-2:] != ("bin", expected_name):
        raise ValueError("invalid Java launcher path")
    max_bytes = 64 * 1024 * 1024
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory = os.open(gradle_home, flags | os.O_DIRECTORY)
    try:
        for part in relative.parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        desc = os.open(relative.name, flags | os.O_NONBLOCK, dir_fd=directory)
        try:
            before = os.fstat(desc)
            if not stat.S_ISREG(before.st_mode) or not metadata_is_host_owned(before) or not 0 < before.st_size <= max_bytes:
                raise ValueError("Java launcher is not a bounded host-owned regular file")
            digest = sha256()
            total = 0
            while chunk := os.read(desc, min(1024 * 1024, max_bytes + 1 - total)):
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("Java launcher exceeds the size limit")
                digest.update(chunk)
            after = os.fstat(desc)
            current = os.stat(relative.name, dir_fd=directory, follow_symlinks=False)
            ident = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            if total != before.st_size or ident(before) != ident(after) or ident(before) != ident(current):
                raise ValueError("Java launcher changed while being hashed")
            return digest.hexdigest()
        finally:
            os.close(desc)
    finally:
        os.close(directory)


def discover_package_jars(worktree: Path) -> list[Path]:
    """Recursively discover deliverable regular JARs across root and subproject build/libs trees."""
    excluded = {".git", ".gradle", ".modport", "build", "toolchains", "node_modules", "run", "runs", "logs"}
    jars: list[Path] = []
    for parent, directories, _ in os.walk(worktree, followlinks=False):
        directory = Path(parent)
        libs = directory / "build" / "libs"
        if "build" in directories and libs.resolve() == libs.absolute() and libs.is_dir():
            jars.extend(
                p for p in libs.glob("*.jar")
                if p.is_file() and not p.is_symlink() and p.stat().st_size
                and not p.name.lower().endswith(("-sources.jar", "-javadoc.jar", "-dev.jar", "-slim.jar"))
            )
        directories[:] = [d for d in directories if d not in excluded and not (directory / d).is_symlink()]
    return sorted(jars, key=lambda p: (p.name.lower().endswith("-all.jar"), p))


_MDK_ALL_CANDIDATES: tuple[str, ...] = (
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
    "gradle.properties",
    "gradle/libs.versions.toml",
    "gradle/wrapper/gradle-wrapper.properties",
    "gradle/wrapper/gradle-wrapper.jar",
    "gradlew",
    "gradlew.bat",
    "src/main/templates/META-INF/neoforge.mods.toml",
    "src/main/resources/META-INF/neoforge.mods.toml",
    "src/main/templates/META-INF/mods.toml",
    "src/main/resources/META-INF/mods.toml",
    "src/main/resources/fabric.mod.json",
)


def _read_java_release_major(home: Path) -> int | None:
    from .java_installer import read_java_release_major
    return read_java_release_major(home)


def _discover_bootstrap_java_home(root: Path, gradle_version: str) -> Path | None:
    """Return a compatible JDK home only when the default system java cannot bootstrap Gradle."""
    default_java = shutil.which("java")
    if default_java:
        resolved = Path(default_java).resolve()
        home_cand = resolved.parent.parent
        default_major = _read_java_release_major(home_cand)
        if default_major is not None and gradle_supports_bootstrap_java(gradle_version, default_major):
            if os.name == "nt" or str(resolved).startswith(("/usr/", "/bin/", "/lib/", "/lib64/")):
                return None
            return home_cand

    from .java_installer import discover_compatible_bootstrap_java_home

    found = discover_compatible_bootstrap_java_home(root, gradle_version, which_fn=shutil.which)
    if found is not None:
        return found

    from .shared_environment import shared_environment_layout

    try:
        cache_gradle = shared_environment_layout(root).cache_root / "gradle"
        if cache_gradle.is_dir():
            java_bin_name = "java.exe" if os.name == "nt" else "java"
            for exe in sorted(cache_gradle.glob(f"*/jdks/**/bin/{java_bin_name}")):
                cand = exe.parent.parent
                major = _read_java_release_major(cand)
                if major is not None and gradle_supports_bootstrap_java(gradle_version, major):
                    return cand.resolve()
    except Exception:
        pass
    return None


def _collect_mdk_files_and_templates(mdk: Path) -> tuple[list[str], dict[str, str]]:
    files: list[str] = []
    templates: dict[str, str] = {}
    if not mdk.is_dir():
        return files, templates
    for rel in _MDK_ALL_CANDIDATES:
        target = mdk / rel
        if not target.is_file() or target.is_symlink():
            continue
        files.append(rel)
        if rel != "gradle/wrapper/gradle-wrapper.jar":
            try:
                templates[rel] = target.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                pass
    return files, templates


def _safe_rmtree(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    try:
        remove_staging_path(path)
    except OSError:
        shutil.rmtree(path, ignore_errors=True)


def _jdk_usable(home: Path, major: int) -> bool:
    suffix = ".exe" if os.name == "nt" else ""
    return (_read_java_release_major(home) == major
            and all((home / "bin" / (name + suffix)).is_file()
                    for name in ("java", "javac")))


def _launcher_major(gradle: str, target: int, *, alternate: bool = False) -> int:
    choices = list(dict.fromkeys((target, 21, 17, 11, 8)))
    compatible = [major for major in choices if gradle_supports_bootstrap_java(gradle, major)]
    if len(compatible) <= int(alternate):
        raise RuntimeError(f"no compatible Gradle {gradle} launcher available")
    return compatible[int(alternate)]


class _InstallCancellation:
    def __init__(self, ctx: StepContext):
        self.ctx = ctx

    def is_set(self) -> bool:
        _remaining_timeout(self.ctx, 1)
        check = self.ctx._cancel_check
        return bool(check and check())


def _prepare_jdks(ctx: StepContext, attempt: EnvironmentAttempt, gradle_home: Path,
                  gradle: str, target: int) -> tuple[Path, Path]:
    from .java_installer import install_java_runtime, list_java_runtimes
    from .shared_environment import storage_root

    attempt.phase = "java_preparation"
    launcher = _launcher_major(gradle, target, alternate="alternate_launcher" in attempt.actions)
    attempt.versions.update(target_java=str(target), gradle=gradle, launcher_java=str(launcher))
    installed = list_java_runtimes(attempt.root)
    paths = {}
    for major in dict.fromkeys((target, launcher)):
        force_private = "private_jdk" in attempt.actions
        candidate = next((jdk.java_home for jdk in installed
                          if jdk.major == major and jdk.has_javac and not force_private
                          and not jdk.java_home.name.startswith(".")
                          and _jdk_usable(jdk.java_home, major)), None)
        if candidate is None:
            candidate = install_java_runtime(
                storage_root(), scope="modport", feature_version=major, managed_only=True,
                update_os_user_env=False, cancel_event=_InstallCancellation(ctx),
            ).runtime.java_home
        if not _jdk_usable(candidate, major):
            raise RuntimeError(f"Java {major} JDK has no matching release, java and javac")
        if (candidate.parent == gradle_home / "jdks" and not candidate.name.startswith(".")
                and candidate.resolve() == candidate and not force_private):
            paths[major] = candidate
        else:
            exe = _seed_local_jdk_into_gradle_home(gradle_home, major, candidate, private=force_private)
            paths[major] = exe.parent.parent
    return paths[target], paths[launcher]


def _gradle_repair_options(root: Path, actions: Sequence[str]) -> list[str]:
    options = [option for action in actions for option in GRADLE_OPTIONS.get(action, ())]
    if "central_mirror" in actions:
        path = root / "artifacts/harness-wiring/modport-central.init.gradle"
        atomic_publish_file(path, CENTRAL_MIRROR_INIT)
        ref = str(path.resolve()) if (os.name == "nt" or sys.platform == "darwin") else "/modport-wiring/" + path.name
        options.extend(("--init-script", ref))
    return options


def _seed_local_jdk_into_gradle_home(
    gradle_home: Path, req_major: int, chosen: Path, *, private: bool = False,
) -> Path:
    """Publish one complete JDK for the wrapper under a cross-instance lock."""
    from .platform_files import make_private_directory
    from .shared_environment import storage_root

    chosen = chosen.resolve()
    if not _jdk_usable(chosen, req_major) or gradle_home.resolve().is_relative_to(chosen):
        raise ValueError("invalid JDK import source")
    from_cache = chosen.is_relative_to(storage_root() / "cache")
    bin_name = "java.exe" if os.name == "nt" else "java"
    jdks_dir = make_private_directory(gradle_home / "jdks")
    dest = jdks_dir / (f"imported-private-{req_major}" if private else f"imported-{req_major}")
    with hold_flock(jdks_dir / ".import-jdk.lock", timeout=120.0):
        if dest.is_symlink() or dest.resolve() != dest.absolute():
            raise ValueError("invalid imported JDK directory")
        if _jdk_usable(dest, req_major):
            return dest / "bin" / bin_name
        if dest.exists() or dest.is_symlink():
            raise RuntimeError(f"invalid existing Java {req_major} cache entry")

        staging = jdks_dir / f".stage-imported-{req_major}-{uuid4().hex[:8]}"

        def _copy_jdk_tree(src_dir: Path, dst_dir: Path) -> None:
            if os.name == "nt":
                assert_no_reparse(src_dir)
            dst_dir.mkdir(mode=0o700)
            for entry in src_dir.iterdir():
                if os.name == "nt":
                    assert_no_reparse(entry)
                if from_cache and entry.is_symlink():
                    raise ValueError("cached JDK import contains a symbolic link")
                if entry.is_dir() and not entry.is_symlink():
                    _copy_jdk_tree(entry, dst_dir / entry.name)
                elif entry.is_file():
                    target_file = dst_dir / entry.name
                    shutil.copyfile(entry, target_file)
                    if os.name != "nt":
                        src_mode = entry.stat().st_mode
                        target_file.chmod(0o700 if (src_mode & 0o111) else 0o600)

        try:
            _copy_jdk_tree(chosen, staging)
            os.replace(staging, dest)
        except BaseException:
            _safe_rmtree(staging)
            raise
    return dest / "bin" / bin_name


def _is_valid_materialized_mdk(mdk: Path, *, require_git: bool = False) -> bool:
    if not mdk.is_dir() or mdk.is_symlink():
        return False
    has_marker = any((mdk / name).is_file() for name in ("build.gradle", "build.gradle.kts", "gradlew", "settings.gradle", "settings.gradle.kts"))
    if not has_marker:
        return False
    has_git = (mdk / ".git").exists()
    if require_git and not has_git:
        return False
    if has_git:
        try:
            run_extra = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
            res = subprocess.run(
                ["git", "-C", str(mdk), "rev-parse", "--verify", "HEAD^{commit}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=15,
                **run_extra,
            )
            return res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    return True


def ensure_locked_mdk_materialized(
    root: Path,
    manifest: LockedManifest | Mapping[str, Any],
    *,
    request: Mapping[str, Any] | None = None,
    allow_synthesize_fallback: bool = False,
    cancel_check: Callable[[], bool] | None = None,
) -> Path:
    """Ensure ``root/toolchains/mdk`` exists for a locked manifest (including handoff runs)."""
    mdk = root / "toolchains" / "mdk"
    if _is_valid_materialized_mdk(mdk):
        return mdk
    if mdk.is_symlink():
        raise FileNotFoundError("locked MDK directory is missing")

    req_obj = getattr(manifest, "request", None)
    if request is not None:
        eff_req: dict[str, Any] = dict(request)
    elif hasattr(req_obj, "to_dict"):
        eff_req = dict(req_obj.to_dict())
    elif isinstance(req_obj, Mapping):
        eff_req = dict(req_obj)
    elif isinstance(manifest, Mapping) and isinstance(manifest.get("request"), Mapping):
        eff_req = dict(manifest["request"])
    else:
        eff_req = {}

    target_loader = normalize_loader(
        getattr(manifest, "effective_target_loader", None)
        or (manifest.get("target_loader") if isinstance(manifest, Mapping) else None)
        or eff_req.get("target_loader"),
        default="neoforge",
    )
    minecraft = str(
        getattr(manifest, "minecraft_version", None)
        or (manifest.get("minecraft_version") if isinstance(manifest, Mapping) else None)
        or eff_req.get("target_minecraft")
        or ""
    ).strip()
    loader_version = str(
        getattr(manifest, "effective_loader_version", None)
        or getattr(manifest, "neoforge_version", None)
        or (manifest.get("loader_version") if isinstance(manifest, Mapping) else None)
        or (manifest.get("neoforge_version") if isinstance(manifest, Mapping) else None)
        or eff_req.get("target_loader_version")
        or ""
    ).strip()
    mdk_repo = str(
        getattr(manifest, "mdk_repository", None)
        or (manifest.get("mdk_repository") if isinstance(manifest, Mapping) else None)
        or ""
    ).strip()
    mdk_rev = str(
        getattr(manifest, "mdk_commit", None)
        or (manifest.get("mdk_commit") if isinstance(manifest, Mapping) else None)
        or eff_req.get("mdk_revision")
        or ""
    ).strip()
    if not mdk_repo and target_loader == "neoforge" and minecraft and re.fullmatch(r"[0-9a-f]{40}", mdk_rev):
        mdk_repo = MDK_REPOSITORY_TEMPLATE.format(minecraft=minecraft)

    required_java = (
        normalize_java_major(
            getattr(manifest, "java_version", None)
            or (manifest.get("java_version") if isinstance(manifest, Mapping) else None)
            or eff_req.get("target_java")
        )
        or infer_java_for_minecraft(minecraft or "1.21")
    )
    gradle_version = str(
        getattr(manifest, "gradle_version", None)
        or (manifest.get("gradle_version") if isinstance(manifest, Mapping) else None)
        or infer_gradle_for_target(required_java, target_loader)
    ).strip()

    mdk.parent.mkdir(parents=True, exist_ok=True)
    lock_path = mdk.parent / ".mdk-materialize.lock"
    with hold_flock(lock_path, timeout=300.0):
        if _is_valid_materialized_mdk(mdk):
            return mdk
        if mdk.exists():
            _safe_rmtree(mdk)

        build_cache = _host_environment_build_cache(eff_req)
        if (
            build_cache is not None
            and mdk_repo
            and re.fullmatch(r"[0-9a-f]{40}", mdk_rev)
            and not mdk_repo.startswith("synthesized://")
        ):
            seeded = build_cache.try_materialize_mdk(mdk_repo, mdk_rev, mdk)
            if seeded is not None and mdk.is_dir() and not mdk.is_symlink():
                return mdk

        git_home = root / "toolchains" / "git-home"
        git_home.mkdir(parents=True, exist_ok=True)
        git_env = {
            "HOME": str(git_home),
            "XDG_CONFIG_HOME": str(git_home),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "" if os.name == "nt" else "/bin/false",
        }
        logs_dir = root / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)

        if mdk_repo.startswith(("https://", "http://")) and ".invalid" not in mdk_repo:
            staging_root = Path(tempfile.mkdtemp(prefix=".mdk-materialize-", dir=mdk.parent))
            staging = staging_root / "mdk"
            try:
                cloned = _exec(
                    ["git", "-c", "core.longpaths=true", "clone", "--depth", "1", mdk_repo, str(staging)],
                    cwd=root,
                    log=logs_dir / "mdk-materialize-clone.log",
                    timeout=300,
                    env=git_env,
                    cancel_check=cancel_check,
                )
                if cloned.returncode == 0:
                    commit_ok = True
                    if re.fullmatch(r"[0-9a-f]{40}", mdk_rev):
                        head_res = _exec(
                            ["git", "rev-parse", "HEAD"],
                            cwd=staging,
                            log=logs_dir / "mdk-materialize-resolve.log",
                            timeout=60,
                            env=git_env,
                            cancel_check=cancel_check,
                        )
                        cur_head = (
                            head_res.stdout.strip().splitlines()[-1].lower()
                            if head_res.returncode == 0 and head_res.stdout.strip()
                            else ""
                        )
                        if cur_head != mdk_rev.lower():
                            fetched = _exec(
                                ["git", "fetch", "--depth", "1", "origin", mdk_rev],
                                cwd=staging,
                                log=logs_dir / "mdk-materialize-fetch.log",
                                timeout=300,
                                env=git_env,
                                cancel_check=cancel_check,
                            )
                            checked = (
                                _exec(
                                    ["git", "checkout", "--detach", mdk_rev],
                                    cwd=staging,
                                    log=logs_dir / "mdk-materialize-checkout.log",
                                    timeout=60,
                                    env=git_env,
                                    cancel_check=cancel_check,
                                )
                                if fetched.returncode == 0
                                else None
                            )
                            commit_ok = bool(checked is not None and checked.returncode == 0)
                    if commit_ok:
                        if build_cache is not None and re.fullmatch(r"[0-9a-f]{40}", mdk_rev):
                            try:
                                build_cache.publish_mdk_bundle(staging, mdk_repo, mdk_rev)
                            except Exception:
                                pass
                        os.replace(staging, mdk)
                        return mdk
            finally:
                if staging_root.exists():
                    _safe_rmtree(staging_root)

        can_synthesize = bool(minecraft and loader_version) and (
            mdk_repo.startswith("synthesized://") or allow_synthesize_fallback
        )
        if can_synthesize:
            staging_root = Path(tempfile.mkdtemp(prefix=".mdk-materialize-", dir=mdk.parent))
            staging = staging_root / "mdk"
            try:
                staging.mkdir(parents=True, exist_ok=True)
                skeleton = synthesize_target_mdk_skeleton(
                    target_loader=target_loader,
                    minecraft_version=minecraft,
                    loader_version=loader_version,
                    java_version=required_java,
                    gradle_version=gradle_version,
                )
                for rel, text in skeleton.items():
                    dest = staging / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(text, encoding="utf-8")
                _provision_gradle_wrapper_files(staging)
                os.replace(staging, mdk)
                return mdk
            finally:
                if staging_root.exists():
                    _safe_rmtree(staging_root)

    raise FileNotFoundError("locked MDK directory is missing")


def _ensure_cached_target_jars_for_locked_manifest(
    ctx: StepContext,
    *,
    root: Path,
    ws: Path,
    manifest: LockedManifest,
    request: Mapping[str, Any],
) -> str | None:
    """Warm up shared MC/loader target JAR caches when a locked-manifest handoff starts on a cold storage root."""
    from .mixin_target_check import extract_workspace_mixins, resolve_target_platform_jars
    from .shared_gradle import shared_layout

    try:
        extracted = extract_workspace_mixins(ws)
        if not extracted["mixin_classes"]:
            return None
        existing_jars = resolve_target_platform_jars(root, ws, manifest, request)
        if existing_jars["mc_jars"]:
            return None

        target_loader = manifest.effective_target_loader
        selected_version = str(manifest.effective_loader_version or "").strip()
        minecraft = str(manifest.minecraft_version or request.get("target_minecraft") or "").strip()
        required_java = normalize_java_major(manifest.java_version) or infer_java_for_minecraft(minecraft or "1.21")
        gradle_version = str(manifest.gradle_version or infer_gradle_for_target(required_java, target_loader))
        if not minecraft or not selected_version:
            return "cold_cache_warmup_unavailable: missing_target_versions"

        mdk = ensure_locked_mdk_materialized(
            root,
            manifest,
            request=request,
            allow_synthesize_fallback=True,
            cancel_check=ctx._cancel_check,
        )

        if not (mdk / "gradle" / "wrapper" / "gradle-wrapper.jar").is_file() or not (mdk / "gradlew").is_file():
            return "cold_cache_warmup_unavailable: missing_gradle_wrapper"

        prep_layout = shared_layout(
            root,
            mdk,
            payload={"request": {**dict(request), "target_loader": target_loader, "target_loader_version": selected_version}},
        )
        if prep_layout is None:
            return "cold_cache_warmup_unavailable: layout_unavailable"

        boot_jh = (_locked_java_home(root) if manifest.java_toolchain.get("launcher_executable")
                   else _discover_bootstrap_java_home(root, gradle_version))
        if boot_jh is None and shutil.which("java") is None:
            return "cold_cache_warmup_unavailable: java_unavailable"

        if target_loader == "neoforge":
            boot_props = [f"-Pneo_version={selected_version}"]
        elif target_loader == "fabric":
            boot_props = [f"-Ploader_version={selected_version}"]
        elif target_loader == "forge":
            boot_props = [f"-Pforge_version={selected_version}"]
        else:
            return f"cold_cache_warmup_unavailable: unsupported_loader_{target_loader}"

        boot_gradle_cmd = ["bash", "/workspace/gradlew", "--no-daemon", *boot_props, "compileJava"]
        if target_loader == "forge":
            init_ref = _forge_baseline_init(root, cache_name="gradle-cache")
            boot_gradle_cmd = ["bash", "/workspace/gradlew", "--no-daemon", "--init-script", init_ref, *boot_props, "compileJava"]
        boot_args = _sandboxed_build_command(root, mdk, boot_gradle_cmd, java_home=boot_jh)
        boot = _exec(
            boot_args,
            cwd=root,
            log=root / "logs" / "mdk-mixin-preflight-warmup.log",
            timeout=_remaining_timeout(ctx, 1800.0),
            cancel_check=ctx._cancel_check,
        )
        return None if boot.returncode == 0 else "cold_cache_warmup_build_failed"
    except Exception as exc:
        return f"cold_cache_warmup_unavailable: {type(exc).__name__}"


def run_environment_deterministic_preflight(
    ctx: StepContext,
    *,
    root: Path,
    ws: Path,
    src_map: Mapping[str, Any],
    request: Mapping[str, Any],
    manifest: LockedManifest,
    from_existing_locked: bool,
) -> dict[str, Any]:
    """Run read-only rule scan and @Mixin target bytecode verification during @step environment."""
    from .deterministic_stages import build_deterministic_hints_doc, collect_mod_scan_doc
    from .mixin_target_check import verify_mixin_targets
    from .skill_runtime import resolve_skills_doc

    mode = str(request.get("workflow_mode") or src_map.get("workflow_mode") or "migration")
    if mode != "migration":
        skipped_doc = {
            "schema_version": 1,
            "workflow_mode": mode,
            "skipped": True,
            "scan_complete": True,
            "missing_skill_kinds": [],
            "scan_finding_count": 0,
            "scan_findings": [],
            "scan_findings_truncated": False,
            "manual_checks": [],
            "known_gaps": [],
            "mixin_target_check": {
                "schema_version": 1,
                "mixin_check_complete": True,
                "reason": f"skipped_for_{mode}",
                "checked_mixins": 0,
                "config_count": 0,
                "mismatch_count": 0,
                "mismatches": [],
                "mismatches_truncated": False,
                "unindexed_external_targets": [],
                "indexed_jars": [],
                "acceptance_evidence": False,
            },
            "acceptance_evidence": False,
        }
        atomic_publish_file(
            ws / ".modport/out/deterministic-hints.json",
            json.dumps(skipped_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        )
        return {}

    env_summary = {
        "minecraft_version": str(manifest.minecraft_version or request.get("target_minecraft") or "1.21.1"),
        "neoforge_version": str(manifest.neoforge_version),
        "target_loader": manifest.effective_target_loader,
        "loader_version": manifest.effective_loader_version,
        "java_version": int(manifest.java_version),
        "gradle_version": str(manifest.gradle_version or "8.8"),
    }
    resolved_doc, _ = resolve_skills_doc(
        ctx,
        source=src_map,
        env=env_summary,
        env_manifest=manifest.to_dict(),
        write_output=False,
    )
    scan_doc, _ = collect_mod_scan_doc(ctx, source=src_map, resolved_doc=resolved_doc)
    warmup_diag = (
        _ensure_cached_target_jars_for_locked_manifest(
            ctx, root=root, ws=ws, manifest=manifest, request=request,
        )
        if from_existing_locked
        else None
    )
    mixin_doc = verify_mixin_targets(ws, run_root=root, manifest=manifest, request=request)
    if warmup_diag and mixin_doc.get("reason") == "target_jars_unavailable":
        mixin_doc["warmup_diagnostic"] = warmup_diag
    candidate_sha = ctx.base_sha or str(src_map.get("source_commit") or manifest.source_commit or ("0" * 40))
    hints_doc = build_deterministic_hints_doc(
        workflow_mode=mode,
        candidate_sha=candidate_sha,
        resolved_doc=resolved_doc,
        scan_doc=scan_doc,
        mixin_doc=mixin_doc,
    )
    rendered = json.dumps(hints_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_publish_file(ws / ".modport/out/deterministic-hints.json", rendered)
    if root.is_dir():
        atomic_publish_file(root / "artifacts" / "deterministic-hints.json", rendered)
    return {
        "scan_complete": bool(hints_doc["scan_complete"]),
        "missing_skill_kinds": list(hints_doc["missing_skill_kinds"]),
        "scan_finding_count": int(hints_doc["scan_finding_count"]),
        "mixin_check_complete": bool(mixin_doc.get("mixin_check_complete", False)),
        "mixin_checked_count": int(mixin_doc.get("checked_mixins") or 0),
        "mixin_mismatch_count": int(mixin_doc.get("mismatch_count") or 0),
    }


def _provision_gradle_wrapper_files(mdk: Path) -> None:
    """Ensure synthesized Fabric/Forge/fallback MDK trees have a trusted host Gradle wrapper script and jar."""
    from .shared_environment import storage_root

    search_roots: list[Path] = []
    env_storage = storage_root()
    for base in (env_storage / "toolchains", env_storage / "cache"):
        if base.is_dir() and not base.is_symlink():
            for cand in sorted(base.glob("**/gradle/wrapper/gradle-wrapper.jar")):
                if cand.is_file() and not cand.is_symlink():
                    search_roots.append(cand.parents[2])
                    break
    seed_root = search_roots[0] if search_roots else None

    jar_dest = mdk / "gradle/wrapper/gradle-wrapper.jar"
    if not jar_dest.is_file() and seed_root is not None:
        jar_dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(seed_root / "gradle/wrapper/gradle-wrapper.jar", jar_dest)
    for script_name, mode in (("gradlew", 0o755), ("gradlew.bat", 0o644)):
        dest = mdk / script_name
        if dest.is_file():
            continue
        if seed_root is not None and (seed_root / script_name).is_file():
            shutil.copyfile(seed_root / script_name, dest)
            dest.chmod(mode)
        elif script_name == "gradlew":
            dest.write_text(
                "#!/bin/sh\n"
                "APP_HOME=$(cd \"$(dirname \"$0\")\" && pwd -P)\n"
                "exec \"${JAVACMD:-java}\" -classpath \"$APP_HOME/gradle/wrapper/gradle-wrapper.jar\" "
                "org.gradle.wrapper.GradleWrapperMain \"$@\"\n",
                encoding="utf-8",
            )
            dest.chmod(0o755)
        else:
            dest.write_text(
                "@echo off\r\n"
                "java -classpath \"%~dp0\\gradle\\wrapper\\gradle-wrapper.jar\" "
                "org.gradle.wrapper.GradleWrapperMain %*\r\n",
                encoding="utf-8",
            )


def _resolve_fabric_loader_version(request: Mapping[str, Any], minecraft: str) -> str:
    pinned = request.get("target_loader_version")
    if isinstance(pinned, str) and pinned.strip():
        return pinned.strip()
    meta_url = f"https://meta.fabricmc.net/v2/versions/loader/{minecraft}"
    try:
        raw, status, _, _ = fetch_bounded_bytes(meta_url, max_bytes=2 * 1024 * 1024, timeout=30)
        if status == 200:
            rows = json.loads(raw.decode("utf-8"))
            if isinstance(rows, list) and rows:
                stable = [r["loader"]["version"] for r in rows if isinstance(r, Mapping) and isinstance(r.get("loader"), Mapping) and r["loader"].get("stable")]
                chosen = stable[0] if stable else rows[0]["loader"]["version"]
                return str(chosen).strip()
    except Exception:
        pass
    maven_url = "https://maven.fabricmc.net/net/fabricmc/fabric-loader/maven-metadata.xml"
    raw, _, _, _ = fetch_bounded_bytes(maven_url, max_bytes=2 * 1024 * 1024, timeout=30)
    root_el = ElementTree.fromstring(raw)
    release_el = root_el.find("./versioning/release")
    if release_el is not None and (release_el.text or "").strip():
        return (release_el.text or "").strip()
    versions = [((n.text or "").strip()) for n in root_el.findall("./versioning/versions/version") if (n.text or "").strip()]
    if not versions:
        raise ValueError("no Fabric Loader version found in Fabric metadata")
    return versions[-1]


def _resolve_forge_version(request: Mapping[str, Any], minecraft: str) -> str:
    pinned = request.get("target_loader_version")
    if isinstance(pinned, str) and pinned.strip():
        text = pinned.strip()
        return text.removeprefix(f"{minecraft}-")
    url = "https://maven.minecraftforge.net/net/minecraftforge/forge/maven-metadata.xml"
    raw, _, _, _ = fetch_bounded_bytes(url, max_bytes=4 * 1024 * 1024, timeout=30)
    root_el = ElementTree.fromstring(raw)
    prefix = f"{minecraft}-"
    matches = [
        (node.text or "").strip()[len(prefix):]
        for node in root_el.findall("./versioning/versions/version")
        if (node.text or "").strip().startswith(prefix)
    ]
    if not matches:
        raise ValueError(f"no Forge version found for Minecraft {minecraft}")
    return matches[-1]


@triad_step("environment")
def step_environment(ctx: StepContext, *, source: Any, repairs: list[str] | None = None) -> dict[str, Any]:
    from .java_installer import JavaInstallCancelled

    actions = tuple(repairs or ())
    if (len(actions) > 2 or any(a not in REPAIR_ACTIONS for a in actions)
            or len(set(actions)) != len(actions)):
        raise ValueError("invalid environment repair action")
    attempt = EnvironmentAttempt(run_dir_from_ctx(ctx), actions)
    try:
        return _prepare_environment(ctx, source, attempt)
    except (EnvironmentFailure, JavaInstallCancelled, TimeoutError):
        raise
    except subprocess.TimeoutExpired as exc:
        attempt.record("timeout", str(exc.output or exc))
        raise
    except (RuntimeError, ValueError, OSError, httpx.HTTPError) as exc:
        if str(exc).startswith("Subprocess aborted") or (ctx._cancel_check and ctx._cancel_check()):
            raise
        message = f"{type(exc).__name__}: {exc}"
        category = classify(message)
        if category == "mdk_build":
            category = attempt.phase
        # Gradle switches cannot repair a failed host download or an invalid request.
        if attempt.phase == "java_preparation" and category in ("network", "tls"):
            category = "jdk_download"
        elif attempt.phase == "preparation" and category in ("network", "dependency", "tls"):
            category = "metadata_download"
        raise attempt.failure(category, message) from exc


def _prepare_environment(ctx: StepContext, source: Any, attempt: EnvironmentAttempt) -> dict[str, Any]:
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_map = _unwrap_map(source)
    src_meta = json.loads((ws / ".modport/in/source.json").read_text(encoding="utf-8")) if (ws / ".modport/in/source.json").is_file() else {}
    req_raw = src_meta.get("request") if isinstance(src_meta, Mapping) and isinstance(src_meta.get("request"), Mapping) else src_meta
    request = dict(req_raw) if isinstance(req_raw, Mapping) else {}
    minecraft = str(request.get("target_minecraft") or src_map.get("target_minecraft") or "1.21.1")
    target_loader = normalize_loader(request.get("target_loader") or src_map.get("target_loader"), default="neoforge")
    source_commit = str(src_meta.get("source_commit") or src_map.get("source_commit") or ("0" * 40))

    source_java = (normalize_java_major(src_meta.get("source_java") or src_map.get("source_java")
                                        or request.get("source_java"))
                   or infer_java_for_minecraft(request.get("source_minecraft")))
    source_gradle = str(src_meta.get("source_gradle") or "")
    attempt.versions["source_java"] = source_java
    if source_gradle and re.fullmatch(r"[0-9][0-9a-zA-Z.+-]{0,63}", source_gradle):
        attempt.versions["source_gradle"] = source_gradle
        try:
            attempt.versions["source_launcher_java"] = str(_launcher_major(source_gradle, int(source_java)))
        except RuntimeError:
            # Source inspection never executes the old wrapper.
            attempt.versions["source_launcher_java"] = "unsupported"

    existing_locked = root / "artifacts" / "locked-manifest.json"
    handoff_locked = root / "artifacts" / "handoff" / "files" / "artifacts" / "locked-manifest.json"
    if handoff_locked.is_file() and not existing_locked.is_file():
        atomic_publish_file(existing_locked, handoff_locked.read_bytes())
    existing_metadata = root / "toolchains" / "neoforge-maven-metadata.xml"
    handoff_metadata = root / "artifacts" / "handoff" / "files" / "toolchains" / "neoforge-maven-metadata.xml"
    if handoff_metadata.is_file() and not existing_metadata.is_file():
        atomic_publish_file(existing_metadata, handoff_metadata.read_bytes())

    if existing_locked.is_file():
        locked_doc = json.loads(existing_locked.read_text(encoding="utf-8"))
        manifest = LockedManifest.from_mapping(locked_doc)
        atomic_publish_file(ws / ".modport/out/locked-manifest.json", json.dumps(locked_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
        if not (root / "toolchains" / "mdk").is_dir() and (manifest.mdk_repository or manifest.mdk_commit or request.get("mdk_revision")):
            try:
                ensure_locked_mdk_materialized(
                    root,
                    manifest,
                    request=request,
                    allow_synthesize_fallback=False,
                    cancel_check=ctx._cancel_check,
                )
            except FileNotFoundError:
                pass
        _files, existing_templates = _collect_mdk_files_and_templates(root / "toolchains" / "mdk")
        bundle_out = {
            "files": list(manifest.files),
            "target_loader": manifest.effective_target_loader,
            **({"templates": existing_templates} if existing_templates else {}),
        }
        atomic_publish_file(ws / ".modport/out/mdk-files.json", json.dumps(bundle_out, indent=2) + "\n")
        preflight_stats = run_environment_deterministic_preflight(
            ctx,
            root=root,
            ws=ws,
            src_map=src_map,
            request=request,
            manifest=manifest,
            from_existing_locked=True,
        )
        return {
            "minecraft_version": str(manifest.minecraft_version or minecraft),
            "neoforge_version": str(manifest.neoforge_version),
            "target_loader": manifest.effective_target_loader,
            "loader_version": manifest.effective_loader_version,
            "java_version": int(manifest.java_version),
            "gradle_version": str(manifest.gradle_version or "8.8"),
            **preflight_stats,
        }

    mdk = root / "toolchains" / "mdk"
    git_home = root / "toolchains" / "git-home"
    git_home.mkdir(parents=True, exist_ok=True)
    git_env = {"HOME": str(git_home), "XDG_CONFIG_HOME": str(git_home), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "" if os.name == "nt" else "/bin/false"}

    if target_loader == "neoforge":
        metadata, _ = _resolve_neoforge_metadata(root, ctx, request)
        candidates = resolve_neoforge_versions(metadata, minecraft)
        if request.get("target_loader_version"):
            candidates = [c for c in candidates if c.version == request["target_loader_version"]]
        selected = select_neoforge_candidate(candidates, minecraft_version=minecraft)
        metadata_path = root / "toolchains" / "neoforge-maven-metadata.xml"
        metadata_path.parent.mkdir(parents=True, exist_ok=True)
        metadata_path.write_bytes(metadata)

        mdk_repository = MDK_REPOSITORY_TEMPLATE.format(minecraft=minecraft)
        provenance = root / "toolchains/mdk-origin.json"
        build_cache = _host_environment_build_cache(request)
        if mdk.exists() and not _is_valid_materialized_mdk(mdk):
            _safe_rmtree(mdk)
        mdk_seed = (
            build_cache.try_materialize_mdk(mdk_repository, request["mdk_revision"], mdk)
            if (not mdk.exists() and build_cache is not None and request.get("mdk_revision"))
            else None
        )
        if not mdk.exists():
            mdk.parent.mkdir(parents=True, exist_ok=True)
            staging_root = Path(tempfile.mkdtemp(prefix=".mdk-stage-", dir=mdk.parent))
            stage_mdk = staging_root / "mdk"
            try:
                clone_candidates = [mdk_repository]
                if not request.get("mdk_revision") and minecraft.count(".") == 2:
                    clone_candidates.append(MDK_REPOSITORY_TEMPLATE.format(minecraft=minecraft.rsplit(".", 1)[0]))
                cloned = False
                for repo_url in clone_candidates:
                    if _exec(
                        ["git", "-c", "core.longpaths=true", "clone", "--depth", "1", repo_url, str(stage_mdk)],
                        cwd=root,
                        log=root / "logs" / "mdk-clone.log",
                        timeout=600,
                        env=git_env,
                        cancel_check=ctx._cancel_check,
                    ).returncode == 0 and stage_mdk.is_dir():
                        mdk_repository = repo_url
                        cloned = True
                        break
                    if stage_mdk.exists():
                        _safe_rmtree(stage_mdk)
                if not cloned:
                    if request.get("mdk_revision"):
                        raise RuntimeError("mdk_clone_failed: official ModDevGradle MDK clone failed")
                    java_hint = normalize_java_major(request.get("target_java")) or infer_java_for_minecraft(minecraft)
                    gradle_hint = infer_gradle_for_target(java_hint, "neoforge")
                    skeleton = synthesize_target_mdk_skeleton(
                        target_loader="neoforge", minecraft_version=minecraft,
                        loader_version=selected.version, java_version=java_hint, gradle_version=gradle_hint,
                    )
                    stage_mdk.mkdir(parents=True, exist_ok=True)
                    for rel, text in skeleton.items():
                        dest = stage_mdk / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_text(text, encoding="utf-8")
                    _provision_gradle_wrapper_files(stage_mdk)
                    _exec(["git", "init"], cwd=stage_mdk, log=root / "logs" / "mdk-init.log", timeout=60, env=git_env)
                    _exec(["git", "add", "."], cwd=stage_mdk, log=root / "logs" / "mdk-init.log", timeout=60, env=git_env)
                    _exec(["git", "-c", "user.name=ModPort", "-c", "user.email=modport@invalid", "commit", "-m", "synthesized MDK"], cwd=stage_mdk, log=root / "logs" / "mdk-init.log", timeout=60, env=git_env)
                    mdk_repository = "synthesized://neoforge-mdk"
                if request.get("mdk_revision"):
                    rev = str(request["mdk_revision"])
                    if _exec(["git", "fetch", "--depth", "1", "origin", rev], cwd=stage_mdk, log=root / "logs" / "mdk-fetch.log", timeout=600, env=git_env, cancel_check=ctx._cancel_check).returncode:
                        raise RuntimeError("mdk_ref_invalid: fixed MDK commit fetch failed")
                    if _exec(["git", "checkout", "--detach", rev], cwd=stage_mdk, log=root / "logs" / "mdk-checkout.log", timeout=60, env=git_env, cancel_check=ctx._cancel_check).returncode:
                        raise RuntimeError("mdk_ref_invalid: fixed MDK commit checkout failed")
                resolved_stage = _exec(["git", "rev-parse", "HEAD"], cwd=stage_mdk, log=root / "logs" / "mdk-resolve.log", timeout=60)
                if resolved_stage.returncode:
                    raise RuntimeError("mdk_ref_invalid: official MDK commit resolution failed")
                os.replace(stage_mdk, mdk)
            finally:
                _safe_rmtree(staging_root)
        resolved_mdk = _exec(["git", "rev-parse", "HEAD"], cwd=mdk, log=root / "logs" / "mdk-resolve.log", timeout=60)
        if resolved_mdk.returncode:
            raise RuntimeError("mdk_ref_invalid: official MDK commit resolution failed")
        mdk_commit = resolved_mdk.stdout.strip().splitlines()[-1]
        allowed_origins = {MDK_REPOSITORY_TEMPLATE.format(minecraft=v)
                           for v in (minecraft, minecraft.rsplit(".", 1)[0])}
        if provenance.is_file() and not provenance.is_symlink():
            origin = json.loads(provenance.read_text(encoding="utf-8"))
            if (origin.get("commit") == mdk_commit
                    and origin.get("repository") in allowed_origins | {"synthesized://neoforge-mdk"}):
                mdk_repository = origin["repository"]
        elif (mdk / ".git").is_dir() and mdk_repository in allowed_origins:
            remote = _exec(["git", "config", "--local", "--get", "remote.origin.url"], cwd=mdk,
                           log=root / "logs/mdk-origin.log", timeout=30, env=git_env)
            if remote.returncode == 0 and remote.stdout.strip() in allowed_origins:
                mdk_repository = remote.stdout.strip()
        atomic_publish_file(provenance, json.dumps({"commit": mdk_commit, "repository": mdk_repository}))
        if build_cache is not None and request.get("mdk_revision") and mdk_seed is None:
            build_cache.publish_mdk_bundle(mdk, mdk_repository, mdk_commit)

        wrapper_props = mdk / "gradle" / "wrapper" / "gradle-wrapper.properties"
        from .shared_environment import parse_wrapper_gradle_version

        gradle_version = parse_wrapper_gradle_version(wrapper_props)
        if not gradle_version:
            raise RuntimeError("gradle_toolchain_unlocked: MDK wrapper has no Gradle version")
        required_java = extract_declared_java_version(mdk)
        if required_java is None:
            raise RuntimeError("java_toolchain_unlocked: official MDK does not declare a Java toolchain")
        req_java_norm = normalize_java_major(request.get("target_java")) if request.get("target_java") else None
        if req_java_norm and req_java_norm != required_java:
            raise ValueError("java_toolchain_mismatch: requested Java conflicts with fixed MDK")
        selected_version, selected_channel = selected.version, selected.channel
        boot_props = [f"-Pneo_version={selected_version}"]
        build_system = None
        locked_target_loader = None
        locked_loader_ver = None
    else:
        if target_loader == "fabric":
            selected_version = _resolve_fabric_loader_version(request, minecraft)
            build_system = "fabric-loom"
        elif target_loader == "forge":
            selected_version = _resolve_forge_version(request, minecraft)
            build_system = "forgegradle"
        else:
            raise ValueError(f"unsupported target_loader: {target_loader!r}")
        selected_channel = "stable"
        required_java = normalize_java_major(request.get("target_java")) or infer_java_for_minecraft(minecraft)
        gradle_version = infer_gradle_for_target(required_java, target_loader)
        mdk_repository = f"synthesized://{target_loader}-{minecraft}"
        if mdk.exists() and not _is_valid_materialized_mdk(mdk):
            _safe_rmtree(mdk)
        if not mdk.exists():
            mdk.parent.mkdir(parents=True, exist_ok=True)
            staging_root = Path(tempfile.mkdtemp(prefix=".mdk-stage-", dir=mdk.parent))
            stage_mdk = staging_root / "mdk"
            try:
                stage_mdk.mkdir(parents=True, exist_ok=True)
                skeleton = synthesize_target_mdk_skeleton(
                    target_loader=target_loader, minecraft_version=minecraft,
                    loader_version=selected_version, java_version=required_java, gradle_version=gradle_version,
                )
                for rel, text in skeleton.items():
                    dest = stage_mdk / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(text, encoding="utf-8")
                _provision_gradle_wrapper_files(stage_mdk)
                _exec(["git", "init"], cwd=stage_mdk, log=root / "logs" / "mdk-init.log", timeout=60, env=git_env)
                _exec(["git", "add", "."], cwd=stage_mdk, log=root / "logs" / "mdk-init.log", timeout=60, env=git_env)
                _exec(["git", "-c", "user.name=ModPort", "-c", "user.email=modport@invalid", "commit", "-m", f"synthesized {target_loader} MDK"], cwd=stage_mdk, log=root / "logs" / "mdk-init.log", timeout=60, env=git_env)
                os.replace(stage_mdk, mdk)
            finally:
                _safe_rmtree(staging_root)
        resolved_mdk = _exec(["git", "rev-parse", "HEAD"], cwd=mdk, log=root / "logs" / "mdk-resolve.log", timeout=60)
        mdk_commit = resolved_mdk.stdout.strip().splitlines()[-1] if resolved_mdk.returncode == 0 else ("0" * 40)
        boot_props = [f"-P{'loader_version' if target_loader == 'fabric' else 'forge_version'}={selected_version}"]
        locked_target_loader = target_loader
        locked_loader_ver = selected_version

    from .shared_gradle import shared_layout

    prep_layout = shared_layout(root, mdk, payload={"request": {**request, "target_loader": target_loader, "target_loader_version": selected_version}})
    if prep_layout is None:
        raise RuntimeError("gradle_toolchain_unlocked: official MDK does not resolve a shared Gradle cache")
    gradle_home = prep_layout.gradle_user_home
    target_jh, boot_jh = _prepare_jdks(ctx, attempt, gradle_home, gradle_version, int(required_java))
    attempt.phase = "mdk_build"
    options = _gradle_repair_options(root, attempt.actions)
    if target_loader == "forge":
        options.extend(["--init-script", _forge_baseline_init(root)])
    boot_gradle_cmd = ["bash", "/workspace/gradlew", "--no-daemon", "--stacktrace", "--console=plain",
                       *options, *boot_props, "compileJava"]
    boot_args = _sandboxed_build_command(root, mdk, boot_gradle_cmd, java_home=boot_jh)
    started_ns = time.time_ns()
    boot = _exec(boot_args, cwd=root, log=attempt.log, timeout=_remaining_timeout(ctx, 3600),
                 cancel_check=ctx._cancel_check)
    attempt.returncode = boot.returncode
    if boot.returncode:
        output = boot.stdout or boot.stderr or ""
        category = "timeout" if boot.returncode == 124 else classify(output)
        if os.name == "nt" and category in ("missing_output", "mdk_build") and "* What went wrong:" not in output:
            fallback = windows_daemon_failure(gradle_home, gradle_version, mdk, started_ns)
            if fallback:
                attempt.output_source = "gradle_daemon"
                output, category = fallback, classify(fallback)
        raise attempt.failure(category, output)

    attempt.phase = "jdk_verification"
    bin_name = "java.exe" if os.name == "nt" else "java"
    verified_java = target_jh / "bin" / bin_name
    rel = verified_java.relative_to(gradle_home)
    if (verified_java.resolve() != verified_java.absolute()
            or not stat.S_ISREG(verified_java.lstat().st_mode)
            or not _jdk_usable(target_jh, int(required_java))):
        raise attempt.failure("jdk_missing", f"Java {required_java} cache entry unavailable after MDK build")
    p_log = root / "logs" / f"mdk-java-version-{attempt.attempt_id}.log"
    p_args = _sandboxed_build_command(root, mdk, [f"/gradle-cache/{rel.as_posix()}", "-version"], java_home=boot_jh)
    probe = _exec(p_args, cwd=root, log=p_log, timeout=_remaining_timeout(ctx, 30), cancel_check=ctx._cancel_check)
    attempt.returncode = probe.returncode
    ver_out = (probe.stdout or probe.stderr or "").strip()
    if probe.returncode or not _java_version_output_matches(ver_out, str(required_java)):
        category = classify(ver_out)
        raise attempt.failure("jdk_missing" if category in ("mdk_build", "missing_output") else category,
                              f"Java {required_java} verification failed. {ver_out}")
    ver_log = project_relative(root, p_log).as_posix()
    attempt.phase = "manifest"
    java_digest = _hash_sandbox_java(gradle_home, verified_java.relative_to(gradle_home))

    mdk_rel_files, mdk_templates = _collect_mdk_files_and_templates(mdk)
    manifest = LockedManifest(
        request=MigrationRequest.from_mapping(request),
        neoforge_version=selected_version,
        neoforge_channel=selected_channel,
        minecraft_version=minecraft,
        target_loader=locked_target_loader,
        loader_version=locked_loader_ver,
        build_system=build_system,
        source_commit=source_commit,
        java_version=required_java,
        java_toolchain={
            **attempt.versions,
            "executable": rel.as_posix(),
            "launcher_executable": (boot_jh / "bin" / bin_name).relative_to(gradle_home).as_posix(),
            "gradle_options": ",".join(a for a in attempt.actions if a in ("central_mirror", "conservative_gradle", "extend_http_timeout")),
            "java_sha256": java_digest,
            "version_output": ver_out,
            "verification_log": ver_log,
        },
        gradle_version=gradle_version,
        mdk_repository=mdk_repository,
        mdk_commit=mdk_commit,
        sdk_version=sdk_release(),
        workflow_version=WORKFLOW_VERSION,
        files=tuple(mdk_rel_files),
    )
    payload = manifest.to_dict()
    _write_json(root / "artifacts" / "locked-manifest.json", payload)
    atomic_publish_file(ws / ".modport/out/locked-manifest.json", json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    bundle_out = {
        "mdk_commit": mdk_commit,
        "target_loader": target_loader,
        "files": mdk_rel_files,
        "templates": mdk_templates,
    }
    atomic_publish_file(ws / ".modport/out/mdk-files.json", json.dumps(bundle_out, indent=2) + "\n")
    preflight_stats = run_environment_deterministic_preflight(
        ctx,
        root=root,
        ws=ws,
        src_map=src_map,
        request=request,
        manifest=manifest,
        from_existing_locked=False,
    )
    attempt.record("verified")
    return {
        "minecraft_version": minecraft,
        "neoforge_version": selected_version,
        "target_loader": target_loader,
        "loader_version": selected_version,
        "java_version": int(required_java),
        "gradle_version": str(gradle_version),
        **preflight_stats,
    }
