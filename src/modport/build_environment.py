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
import time
from typing import Any
from uuid import uuid4
from xml.etree import ElementTree

import httpx

from dispatcher_sdk.workflows import StepContext

from .atomic_resource import assert_host_entry, atomic_publish_file, hold_flock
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
from .sdk_compat import sdk_release
from .telemetry import extract_public_last_message, probe_process, redact, run_process
from .triad_contracts import run_dir_from_ctx, triad_step
from .workflow import DEFAULT_AGENT_MODEL, DEFAULT_REASONING_EFFORT, PARTIAL_TARGET_BUILD_STAGE, WORKFLOW_VERSION
from .workspace import project_path, project_relative, workspace_context

MIN_CLIENT_LAUNCH_SECONDS = 120.0
MDK_REPOSITORY_TEMPLATE = "https://github.com/NeoForgeMDKs/MDK-{minecraft}-ModDevGradle.git"
FORGE_BASELINE_INIT = (
    "// ModPort cold-cache compatibility overlay for legacy ForgeGradle.\n"
    "allprojects {\n    repositories {\n"
    "        maven { url = uri('https://maven.minecraftforge.net/') }\n"
    "        maven { url = uri('https://libraries.minecraft.net/') }\n"
    "        mavenCentral()\n    }\n}\n"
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
                "runtime": {"name": "bash", "model": resolve_model_id(model), "reasoning": reasoning_effort},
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


def _locked_java_executable(root: Path, manifest: LockedManifest) -> Path:
    from .shared_environment import shared_environment_layout

    relative = manifest.java_toolchain.get("executable", "")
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
    return _locked_java_executable(root, LockedManifest.from_mapping(data)).parent.parent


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

    del runtime_selection
    reject_runtime_override(environment)
    reject_nested_gradle_override(environment)
    if operation is not None or environment is not None:
        environment = normalize_sandbox_environment(operation, environment)
        args = wrap_headless_display(args, environment=environment)
    external = prepare_external_build(
        root,
        workspace,
        args,
        cache_name=cache_name,
        java_home=java_home,
        environment=environment,
        readonly_workspace=readonly_workspace,
        gradle_ro_cache=gradle_ro_cache,
        operation=operation,
        timeout_seconds=timeout_seconds,
        writable_workspace_paths=writable_workspace_paths,
    )
    if external is not None:
        return leased_build(root, workspace, external, operation) if not _defer_shared_lease else external
    shared = shared_layout(root, workspace, operation)
    storage_support = shared_support(root, shared) if shared is not None else None
    target_runtime, effective_environment = prepare_target_runtime(root, operation, environment=environment)
    try:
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
        command.extend([
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--dir", "/tmp/home",
            "--ro-bind" if readonly_workspace else "--bind", str(workspace), "/workspace",
            "--bind", str(cache), "/gradle-cache",
            "--clearenv", "--setenv", "PATH", path_value,
            "--setenv", "HOME", "/tmp/home", "--setenv", "GRADLE_USER_HOME", "/gradle-cache",
            "--setenv", "LANG", "C.UTF-8",
        ])
        for cache_mount_rel in (".modport/caches/gradle-build-cache", ".modport/caches/minecraft-artifacts"):
            link_p = workspace / cache_mount_rel
            if link_p.is_symlink():
                target_cache = link_p.resolve()
                if target_cache.is_dir():
                    command.extend(["--ro-bind", str(target_cache), f"/workspace/{cache_mount_rel}"])
        op_stage = operation.get("stage_id") if isinstance(operation, Mapping) else getattr(operation, "stage_id", None)
        if target_runtime is not None:
            rt_mode = "--ro-bind" if (operation is not None and (op_stage == "test_recover" or not cow_runtime_writable(operation))) else "--bind"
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
                for k, v in nested_gradle_environment("/gradle-cache", "/modport-support/gradle-launch.py", inits).items():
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
            ).items():
                command.extend(["--setenv", k, v])
            if tuple(args[:2]) == ("bash", "/workspace/gradlew"):
                args = ["python3", "/modport-storage-support/gradle-launch.py", "--", *args[1:]]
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
        return leased_build(root, workspace, command, operation, layout=shared)
    except BaseException:
        clear_pending_runtime_tx()
        raise


def _forge_baseline_init(root: Path, *, cache_name: str) -> str:
    init_path = root / "toolchains" / cache_name / "modport-forge-baseline.init.gradle"
    init_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(init_path, FORGE_BASELINE_INIT.encode("utf-8"))
    return "/gradle-cache/modport-forge-baseline.init.gradle"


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


@triad_step("environment")
def step_environment(ctx: StepContext, *, source: Any, prep: Any = None) -> dict[str, Any]:
    del prep
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_map = _unwrap_map(source)
    src_meta = json.loads((ws / ".modport/in/source.json").read_text(encoding="utf-8")) if (ws / ".modport/in/source.json").is_file() else {}
    req_raw = src_meta.get("request") if isinstance(src_meta, Mapping) and isinstance(src_meta.get("request"), Mapping) else src_meta
    request = dict(req_raw) if isinstance(req_raw, Mapping) else {}
    minecraft = str(request.get("target_minecraft") or src_map.get("target_minecraft") or "1.21.1")
    source_commit = str(src_meta.get("source_commit") or src_map.get("source_commit") or ("0" * 40))

    existing_locked = root / "artifacts" / "locked-manifest.json"
    handoff_locked = root / "artifacts" / "handoff" / "files" / "artifacts" / "locked-manifest.json"
    if handoff_locked.is_file() and not existing_locked.is_file():
        atomic_publish_file(existing_locked, handoff_locked.read_bytes())

    if existing_locked.is_file():
        locked_doc = json.loads(existing_locked.read_text(encoding="utf-8"))
        manifest = LockedManifest.from_mapping(locked_doc)
        atomic_publish_file(ws / ".modport/out/locked-manifest.json", json.dumps(locked_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
        atomic_publish_file(ws / ".modport/out/mdk-files.json", json.dumps({"files": list(manifest.files)}, indent=2) + "\n")
        return {
            "minecraft_version": str(manifest.minecraft_version or minecraft),
            "neoforge_version": str(manifest.neoforge_version),
            "java_version": int(manifest.java_version),
            "gradle_version": str(manifest.gradle_version or "8.8"),
        }

    metadata, _ = _resolve_neoforge_metadata(root, None, request)
    candidates = resolve_neoforge_versions(metadata, minecraft)
    if request.get("target_loader_version"):
        candidates = [c for c in candidates if c.version == request["target_loader_version"]]
    selected = select_neoforge_candidate(candidates, minecraft_version=minecraft)
    metadata_path = root / "toolchains" / "neoforge-maven-metadata.xml"
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_bytes(metadata)

    mdk_repository = MDK_REPOSITORY_TEMPLATE.format(minecraft=minecraft)
    mdk = root / "toolchains" / "mdk"
    build_cache = _host_environment_build_cache(request)
    mdk_seed = build_cache.try_materialize_mdk(mdk_repository, request["mdk_revision"], mdk) if (build_cache is not None and request.get("mdk_revision")) else None
    git_home = root / "toolchains" / "git-home"
    git_home.mkdir(parents=True, exist_ok=True)
    git_env = {"HOME": str(git_home), "XDG_CONFIG_HOME": str(git_home), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false"}
    if not mdk.exists():
        mdk.parent.mkdir(parents=True, exist_ok=True)
        if _exec(["git", "clone", "--depth", "1", mdk_repository, str(mdk)], cwd=root, log=root / "logs" / "mdk-clone.log", timeout=600, env=git_env, cancel_check=ctx._cancel_check).returncode:
            raise RuntimeError("mdk_clone_failed: official ModDevGradle MDK clone failed")
    if request.get("mdk_revision") and mdk_seed is None:
        rev = str(request["mdk_revision"])
        if _exec(["git", "fetch", "--depth", "1", "origin", rev], cwd=mdk, log=root / "logs" / "mdk-fetch.log", timeout=600, env=git_env, cancel_check=ctx._cancel_check).returncode:
            raise RuntimeError("mdk_ref_invalid: fixed MDK commit fetch failed")
        if _exec(["git", "checkout", "--detach", rev], cwd=mdk, log=root / "logs" / "mdk-checkout.log", timeout=60, env=git_env, cancel_check=ctx._cancel_check).returncode:
            raise RuntimeError("mdk_ref_invalid: fixed MDK commit checkout failed")
    resolved_mdk = _exec(["git", "rev-parse", "HEAD"], cwd=mdk, log=root / "logs" / "mdk-resolve.log", timeout=60)
    if resolved_mdk.returncode:
        raise RuntimeError("mdk_ref_invalid: official MDK commit resolution failed")
    mdk_commit = resolved_mdk.stdout.strip().splitlines()[-1]
    if build_cache is not None and request.get("mdk_revision") and mdk_seed is None:
        build_cache.publish_mdk_bundle(mdk, mdk_repository, mdk_commit)

    wrapper_props = mdk / "gradle" / "wrapper" / "gradle-wrapper.properties"
    g_match = re.search(r"gradle-([0-9.]+)-(?:bin|all)\.zip", wrapper_props.read_text(encoding="utf-8")) if wrapper_props.exists() else None
    gradle_version = g_match.group(1) if g_match else "8.8"
    j_match = re.search(r"JavaLanguageVersion\.of\((\d+)\)", (mdk / "build.gradle").read_text(encoding="utf-8"))
    if j_match is None:
        raise RuntimeError("java_toolchain_unlocked: official MDK does not declare a Java toolchain")
    required_java = j_match.group(1)
    if request.get("target_java") and str(request["target_java"]) != required_java:
        raise ValueError("java_toolchain_mismatch: requested Java conflicts with fixed MDK")

    from .shared_gradle import shared_layout

    prep_layout = shared_layout(root, mdk)
    if prep_layout is None:
        raise RuntimeError("gradle_toolchain_unlocked: official MDK does not resolve a shared Gradle cache")
    gradle_home = prep_layout.gradle_user_home
    boot_args = _sandboxed_build_command(root, mdk, ["bash", "/workspace/gradlew", "--no-daemon", f"-Pneo_version={selected.version}", "compileJava"])
    boot = _exec(boot_args, cwd=root, log=root / "logs" / "mdk-java-toolchain.log", timeout=3600, cancel_check=ctx._cancel_check)
    if boot.returncode:
        raise RuntimeError(f"java_toolchain_failed: official MDK did not build with Java {required_java}")
    java_execs = sorted((gradle_home / "jdks").glob("**/bin/java.exe" if os.name == "nt" else "**/bin/java"))
    verified_java: Path | None = None
    ver_out, ver_log = "", ""
    for idx, exe in enumerate(java_execs):
        try:
            rel = exe.relative_to(gradle_home)
            if not stat.S_ISREG(exe.lstat().st_mode):
                continue
        except (OSError, ValueError):
            continue
        p_log = root / "logs" / f"mdk-java-version-{idx}.log"
        p_args = _sandboxed_build_command(root, mdk, [f"/gradle-cache/{rel.as_posix()}", "-version"])
        probe = _exec(p_args, cwd=root, log=p_log, timeout=30, cancel_check=ctx._cancel_check)
        if probe.returncode == 0 and re.search(rf'\bversion "{re.escape(required_java)}(?:[.\"]|\b)', probe.stdout):
            verified_java, ver_out, ver_log = exe, probe.stdout.strip(), project_relative(root, p_log).as_posix()
            break
    if verified_java is None:
        raise RuntimeError(f"java_toolchain_unverified: Java {required_java} executable was not verified")
    java_digest = _hash_sandbox_java(gradle_home, verified_java.relative_to(gradle_home))

    mdk_rel_files = [
        rel for rel in (
            "build.gradle", "settings.gradle", "gradle.properties",
            "gradle/wrapper/gradle-wrapper.properties", "gradlew", "gradlew.bat",
            "src/main/templates/META-INF/neoforge.mods.toml", "src/main/resources/META-INF/neoforge.mods.toml",
        )
        if (mdk / rel).is_file()
    ]
    manifest = LockedManifest(
        request=MigrationRequest.from_mapping(request),
        neoforge_version=selected.version,
        neoforge_channel=selected.channel,
        minecraft_version=minecraft,
        source_commit=source_commit,
        java_version=required_java,
        java_toolchain={
            "executable": str(verified_java.relative_to(gradle_home)),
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
    atomic_publish_file(ws / ".modport/out/mdk-files.json", json.dumps({"mdk_commit": mdk_commit, "files": mdk_rel_files}, indent=2) + "\n")
    return {
        "minecraft_version": minecraft,
        "neoforge_version": selected.version,
        "java_version": int(required_java),
        "gradle_version": str(gradle_version),
    }
