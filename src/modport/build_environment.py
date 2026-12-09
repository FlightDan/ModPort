"""Build, sandbox, toolchain, and locked-environment (@step environment) helpers for ModPort 2.0.0."""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
from http.client import HTTPException
import json
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen
from uuid import uuid4
from xml.etree import ElementTree

from dispatcher_sdk.workflows import StepContext

from .atomic_resource import atomic_publish_file
from .author_contracts import characterization_evidence_schema
from .evidence import current_lock_fds, ensure_run_directory, file_digest
from .input_preparation import preparation_checkpoint
from .manifest import canonical_json, select_neoforge_candidate
from .models import LockedManifest, MigrationRequest, NeoForgeVersionCandidate
from .platform_files import assert_no_reparse, atomic_write, file_os as os, metadata_is_host_owned
from .sdk_compat import sdk_release
from .telemetry import extract_public_last_message, probe_process, redact, run_process
from .triad_contracts import run_dir_from_ctx, triad_step
from .workflow import DEFAULT_AGENT_MODEL, DEFAULT_REASONING_EFFORT, PARTIAL_TARGET_BUILD_STAGE, WORKFLOW_VERSION
from .workspace import project_path, project_relative, workspace_context

MAVEN_METADATA = "https://maven.neoforged.net/releases/net/neoforged/neoforge/maven-metadata.xml"
MAVEN_METADATA_MIRROR = "https://mirrors4.qlu.edu.cn/bmclapi/net/neoforged/neoforge/maven-metadata.xml"
MAX_NEOFORGE_METADATA_BYTES = 4 * 1024 * 1024
MIN_CLIENT_LAUNCH_SECONDS = 120.0
NEOFORGE_METADATA_CACHE_SCHEMA = "modport.neoforge-metadata-cache.v1"
NEOFORGE_UNPINNED_METADATA_CACHE_SCHEMA = "modport.neoforge-unpinned-metadata-cache.v1"
NEOFORGE_UNPINNED_METADATA_TTL_SECONDS = 24 * 60 * 60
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


def validate_baseline_gradle_tasks(tasks: Any) -> list[str]:
    if not isinstance(tasks, (list, tuple)) or not tasks:
        raise ValueError("Gradle tasks must be a non-empty array")
    validated: list[str] = []
    for raw in tasks:
        if not isinstance(raw, str):
            raise ValueError("Gradle task name must be a string")
        task = raw.strip()
        if (
            not task or task.startswith("-") or ".." in task or "/" in task or "\\" in task
            or any(ch.isspace() for ch in task) or _GRADLE_TASK_RE.fullmatch(task) is None
        ):
            raise ValueError(f"invalid Gradle task name: {raw!r}")
        validated.append(task)
    return validated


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


def _resolve_artifact_ref(root: Path, raw_ref: Any, artifact_id: str) -> tuple[Path, dict[str, Any]]:
    preparation_checkpoint(count="reference_checks")
    if not isinstance(raw_ref, Mapping):
        raise ValueError(f"required artifact ref is missing: {artifact_id}")
    relative = Path(str(raw_ref.get("path", "")))
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError(f"artifact ref {artifact_id!r} path must be relative and contained")
    path = project_path(root, relative)
    if path.is_symlink() or not path.is_file() or path.resolve() != path.absolute():
        raise ValueError(f"artifact ref {artifact_id!r} does not resolve to a regular run artifact")
    return path, dict(raw_ref)


def _test_evidence_declarations(
    contract: Mapping[str, Any],
    rubric: Mapping[str, Any],
    *,
    gradle_tasks: Sequence[str] | None = None,
) -> dict[str, dict[str, Any]]:
    if not isinstance(contract, Mapping):
        raise ValueError("functional contract must be a JSON object")
    behaviors = contract.get("behaviors", contract.get("entries", ()))
    if not isinstance(behaviors, list) or not behaviors:
        raise ValueError("functional contract requires behaviors")
    owners: dict[str, str] = {}
    for behavior in behaviors:
        if not isinstance(behavior, Mapping):
            raise ValueError("functional contract behavior must be an object")
        side = str(behavior.get("side", "")).lower()
        mappings = behavior.get("test_mapping", ())
        if not isinstance(mappings, list) or not mappings:
            raise ValueError("each behavior requires a non-empty test_mapping array")
        for raw_tid in mappings:
            tid = str(raw_tid).strip()
            if not tid or tid in owners:
                raise ValueError("test_mapping ids must be non-empty and globally unique")
            owners[tid] = side
    declarations = contract.get("test_evidence")
    evidence_files = contract.get("baseline_evidence_files")
    if not isinstance(declarations, Mapping) or set(declarations) != set(owners):
        raise ValueError("test_evidence must map every behavior test id exactly once")
    if not isinstance(evidence_files, list) or not evidence_files or any(not isinstance(v, str) for v in evidence_files) or len(evidence_files) != len(set(evidence_files)):
        raise ValueError("baseline_evidence_files must be a non-empty unique array")
    schema = rubric.get("test_evidence_schema", {})
    required = set(schema.get("required_fields", ()))
    runtime_executors = set(schema.get("runtime_executors", ()))
    normalized: dict[str, dict[str, Any]] = {}
    paths: list[str] = []
    result_identities: set[tuple[str, str, str]] = set()
    declared_task_paths = {":" + t.lstrip(":") for t in gradle_tasks} if gradle_tasks is not None else None
    from .runtime_result_identity import validate_runtime_result_identity

    for tid, raw in declarations.items():
        if not isinstance(tid, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]+", tid):
            raise ValueError("test_evidence ids must be safe non-empty identifiers")
        if not isinstance(raw, Mapping) or not required.issubset(raw):
            raise ValueError(f"test_evidence {tid!r} does not satisfy the rubric schema")
        item = dict(raw)
        path, kind, executor, ops = item.get("path"), item.get("evidence_kind"), item.get("executor"), item.get("runtime_operations")
        if not isinstance(path, str) or path not in evidence_files:
            raise ValueError(f"test_evidence {tid!r} does not reference a declared evidence file")
        if not path.startswith(".modport/evidence/") or any(p in {"", ".", ".."} for p in path.split("/")) or "\\" in path:
            raise ValueError(f"test_evidence {tid!r}.path={path!r} must live under .modport/evidence/")
        if not isinstance(ops, list) or not ops or any(not isinstance(v, str) or not v.strip() for v in ops):
            raise ValueError(f"test_evidence {tid!r} requires concrete runtime_operations")
        if kind != "runtime" or executor not in runtime_executors:
            raise ValueError(f"test_evidence {tid!r} requires a supported runtime executor")
        test_sources = item.get("test_source_files")
        if not isinstance(test_sources, list) or not test_sources or len(test_sources) != len(set(test_sources)) or any(not isinstance(v, str) or not v.strip() for v in test_sources):
            raise ValueError(f"runtime evidence {tid!r} requires unique test_source_files")
        identity = item.get("result_identity")
        native = executor == "gametest"
        if (executor != "junit" and not native) or not isinstance(identity, Mapping) or identity.get("kind") != "junit_xml" or set(identity) != {"kind", "gradle_task", "classname", "name"}:
            raise ValueError(f"runtime evidence {tid!r} requires an exact JUnit XML result_identity")
        id_key = validate_runtime_result_identity(identity, native=native, gradle_tasks=declared_task_paths)
        if id_key in result_identities:
            raise ValueError("JUnit result_identity values must be unique across test IDs")
        result_identities.add(id_key)
        paths.append(path)
        normalized[str(tid)] = item
    if len(paths) != len(set(paths)) or set(paths) != set(evidence_files):
        raise ValueError("every test id must bind one distinct declared evidence file")
    return normalized


def _validate_evidence_record(
    *,
    test_id: str,
    declaration: Mapping[str, Any],
    record: Mapping[str, Any],
    source_commit: str,
    execution_nonce: str,
    executor_fingerprint: str | None = None,
) -> str | None:
    del source_commit, executor_fingerprint
    schema = characterization_evidence_schema(workflow_version=WORKFLOW_VERSION)
    required = set(schema["runtime_required_record_fields"])
    if not (required - {"runtime_witnesses"}).issubset(record):
        missing = sorted((required - {"runtime_witnesses"}) - set(record))
        raise ValueError(f"evidence record {test_id!r} is missing runtime provenance fields: {missing}")
    if record.get("test_id") != test_id or record.get("status") != schema["record_shapes"]["status"]["const"]:
        raise ValueError(f"evidence record {test_id!r} is not a passing record for its mapping")
    for key in ("evidence_kind", "executor", "runtime_operations"):
        if canonical_json(record.get(key)) != canonical_json(declaration.get(key)):
            raise ValueError(f"evidence record {test_id!r} disagrees with its {key} declaration")
    if record.get("execution_nonce") != execution_nonce:
        raise ValueError(f"evidence record {test_id!r} is stale or not verifier-bound")
    ops = declaration.get("runtime_operations")
    witnesses = record.get("runtime_witnesses")
    if not isinstance(ops, list) or not isinstance(witnesses, list) or len(witnesses) != len(ops):
        raise ValueError(f"runtime evidence record {test_id!r} lacks operation-level witnesses")
    for idx, (op_name, wit) in enumerate(zip(ops, witnesses, strict=True)):
        if (
            not isinstance(wit, Mapping) or wit.get("operation") != op_name or wit.get("event_index") != idx
            or not isinstance(wit.get("invocation"), str) or not wit["invocation"].strip()
            or not isinstance(wit.get("observations"), (list, dict)) or not wit["observations"]
            or wit.get("execution_nonce") != execution_nonce
        ):
            raise ValueError(f"runtime evidence record {test_id!r} has an invalid witness")
    return f"MODPORT_RUNTIME_WITNESS {execution_nonce} {test_id}"


def _verify_locked_artifacts(
    root: Path,
    locked_artifacts: Any = None,
    *,
    rubric: Mapping[str, Any] | None = None,
    contract_ref: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    del locked_artifacts
    manifest_path = root / "artifacts" / "locked-manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("locked manifest or functional contract lock is missing")
    manifest = LockedManifest.from_mapping(json.loads(manifest_path.read_text(encoding="utf-8")))
    manifest.validate()
    if rubric is not None and (not isinstance(rubric, Mapping) or not isinstance(rubric.get("rubric_id"), str) or type(rubric.get("rubric_version")) is not int):
        raise ValueError("acceptance rubric identity or version is invalid")
    if contract_ref is not None:
        contract_path, _ = _resolve_artifact_ref(root, contract_ref, "functional_contract_lock")
    else:
        contract_path = root / "artifacts" / "functional-contract.lock.json"
        if contract_path.is_symlink():
            raise ValueError("locked manifest or functional contract lock is missing")
        if not contract_path.exists():
            return {"manifest_sha256": str(manifest.manifest_sha256 or "")}
    lock_data = json.loads(contract_path.read_text(encoding="utf-8"))
    if lock_data.get("verification_basis") == "source_reading":
        from .behavior_requirements import read_requirements
        from .target_contract import validate_target_contract

        reqs = read_requirements(root, lock_data["behavior_requirements_ref"])
        validate_target_contract(reqs, lock_data.get("contract", {}))
    else:
        contract = lock_data.get("contract", {})
        behaviors = contract.get("behaviors", contract.get("entries", [])) if isinstance(contract, Mapping) else []
        if not isinstance(behaviors, list) or not behaviors:
            raise ValueError("frozen functional contract has no behavior entries")
    lock_sha = str(contract_ref.get("sha256", "")) if contract_ref is not None else file_digest(contract_path)
    return {"manifest_sha256": str(manifest.manifest_sha256 or ""), "contract_lock_sha256": lock_sha}


def _host_environment_build_cache(request: Mapping[str, Any]):
    dep_store = request.get("dependency_cache")
    if dep_store is None:
        return None
    dep_path = Path(str(dep_store))
    if not dep_path.is_absolute() or ".." in dep_path.parts:
        raise ValueError("dependency_cache must be an absolute path without traversal")
    from .environment_build_cache import EnvironmentBuildCache

    return EnvironmentBuildCache(Path(os.path.abspath(dep_path)).parent / "environment-cache")


def _seed_gradle_wrapper_from_request(
    request: Mapping[str, Any],
    root: Path,
    workspace: Path,
    cache_name: str,
    *,
    timeout_seconds: float,
    deadline_operation: Any = None,
) -> dict[str, Any]:
    diagnostic: dict[str, Any] = {"state": "disabled", "reason": "no_persistent_cache"}
    gradle_home = root / "toolchains" / cache_name
    try:
        build_cache = _host_environment_build_cache(request)
        if build_cache is None:
            return diagnostic
        from .environment_wrapper_cache import (
            EnvironmentWrapperDistributionCache,
            UnsafeWrapperDistributionPath,
            load_wrapper_distribution,
        )

        distribution = load_wrapper_distribution(workspace / "gradle" / "wrapper" / "gradle-wrapper.properties")
        if distribution is None:
            return {"state": "bypassed", "reason": "unsupported_wrapper_layout"}
        suffix = "-all.zip" if distribution.filename.endswith("-all.zip") else "-bin.zip"
        version = distribution.filename[len("gradle-") : -len(suffix)]
        timeout = _remaining_timeout(deadline_operation, timeout_seconds) if deadline_operation is not None else timeout_seconds
        res = EnvironmentWrapperDistributionCache(build_cache.root).seed(distribution, gradle_home, timeout_seconds=timeout)
        if res is None:
            return {"state": "miss", "reason": "trusted_distribution_unavailable", "gradle_version": version}
        return {**res, "gradle_version": version}
    except TimeoutError:
        return {"state": "miss", "reason": "deadline_or_download_timeout"}
    except (OSError, ValueError, HTTPException, URLError) as exc:
        from .environment_wrapper_cache import UnsafeWrapperDistributionPath

        if isinstance(exc, UnsafeWrapperDistributionPath):
            raise RuntimeError("unsafe Gradle Wrapper installation path") from exc
        return {"state": "miss", "reason": "cache_or_distribution_validation_failed"}


def _seed_gradle_wrapper_distribution(request_or_ctx: Any, root: Path, workspace: Path, cache_name: str) -> dict[str, Any]:
    req = dict(request_or_ctx) if isinstance(request_or_ctx, Mapping) else {}
    if not req and (root / "run.json").is_file():
        req = dict(json.loads((root / "run.json").read_text(encoding="utf-8")).get("request") or {})
    return _seed_gradle_wrapper_from_request(req, root, workspace, cache_name, timeout_seconds=300.0)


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


def _wrapper_cache_diagnostic(context_or_flag: Any, info: Mapping[str, Any] | None) -> dict[str, Any]:
    del context_or_flag
    return {"wrapper_distribution_cache": dict(info)} if isinstance(info, Mapping) and info else {}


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
    wrapper_cache_info: dict[str, Any] | None = None,
    timeout_seconds: float | None = None,
    writable_workspace_paths: Sequence[str] = (),
    artifact_runtime_directory: Path | str | None = None,
    artifact_init_script: Path | str | None = None,
    runtime_selection: Mapping[str, Any] | None = None,
    _defer_shared_lease: bool = False,
) -> list[str]:
    """Build credential-free bubblewrap invocation for Gradle or Java commands."""
    from .dependency_build import dependency_mounts
    from .local_workspace_sandbox import prepare_external_build
    from .phase_asset_cache import phase_asset_seed_for_cache
    from .phase_dependency_cache import phase_dependency_seed_for_workspace
    from .phase_toolchain_cache import phase_jdk_seed_support
    from .sandbox_git import shared_git_command
    from .sandbox_launch import ephemeral_readonly_mounts, normalize_sandbox_environment, wrap_headless_display
    from .shared_gradle import leased_build, shared_jdk_installations, shared_layout, shared_support
    from .target_runtime import clear_pending_runtime_tx, cow_runtime_writable, prepare_target_runtime, reject_runtime_override
    from .target_session import add_shared_jdk_arguments, harness_support_directory, nested_gradle_environment, reject_nested_gradle_override

    del runtime_selection
    reject_runtime_override(environment)
    reject_nested_gradle_override(environment)
    if operation is not None or environment is not None:
        environment = normalize_sandbox_environment(operation, environment)
        args = wrap_headless_display(args, environment=environment)
    if gradle_ro_cache is None:
        gradle_ro_cache = phase_dependency_seed_for_workspace(root, workspace)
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
        wrapper_cache_info=wrapper_cache_info,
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
        if shared is None and tuple(args[:2]) == ("bash", "/workspace/gradlew"):
            cinfo = _seed_gradle_wrapper_distribution(operation, root, workspace, cache_name)
            if wrapper_cache_info is not None:
                wrapper_cache_info.clear()
                wrapper_cache_info.update(cinfo)
        seed_mounts, args = dependency_mounts(root, args)
        java_seed = phase_jdk_seed_support(root)
        if java_seed is not None:
            seed_mounts.extend(["--ro-bind", str(java_seed["seed_root"]), "/modport-shared-jdks"])
            if tuple(args[:2]) == ("bash", "/workspace/gradlew"):
                args = [*args[:2], *add_shared_jdk_arguments(args[2:], java_seed["installation_paths"])]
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
        if asset_seed := phase_asset_seed_for_cache(root, cache):
            command.extend(["--ro-bind", str(asset_seed["objects_root"]), "/gradle-cache/caches/neoformruntime/assets/objects"])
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
        if java_seed is not None:
            inst_paths.extend(java_seed["installation_paths"])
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


def _neoforge_metadata_cache_location(request: Mapping[str, Any]):
    dep_store = request.get("dependency_cache")
    if dep_store is None:
        return None
    dep_path = Path(str(dep_store))
    if not dep_path.is_absolute() or ".." in dep_path.parts:
        raise ValueError("dependency_cache must be absolute and contained")
    pinned = bool(request.get("target_loader_version"))
    identity = {
        "schema": NEOFORGE_METADATA_CACHE_SCHEMA if pinned else NEOFORGE_UNPINNED_METADATA_CACHE_SCHEMA,
        "target_loader": str(request.get("target_loader", "")),
        "target_minecraft": str(request.get("target_minecraft", "")),
        "target_loader_version": str(request.get("target_loader_version") or ""),
    }
    if identity["target_loader"] != "neoforge" or not identity["target_minecraft"]:
        return None
    key = sha256(canonical_json(identity).encode("utf-8")).hexdigest()
    cache_root = Path(os.path.abspath(dep_path)).parent / "environment-cache"
    directory = "neoforge-metadata-v1" if pinned else "neoforge-unpinned-metadata-v1"
    return cache_root, cache_root / directory / f"{key}.json", key, identity


def _metadata_cache_candidate(metadata: bytes, identity: Mapping[str, Any]) -> NeoForgeVersionCandidate:
    if identity.get("target_loader_version"):
        return _pinned_neoforge_candidate(metadata, identity)
    mc = str(identity.get("target_minecraft", ""))
    return select_neoforge_candidate(resolve_neoforge_versions(metadata, mc), minecraft_version=mc)


def _validate_environment_cache_directory(path: Path) -> None:
    from .dependency_cache import _path as safe_path

    safe_path(path)
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or not metadata_is_host_owned(info):
        raise ValueError("environment metadata cache directory is not host-owned and private")


def _validate_environment_cache_lock(lock_path: Path) -> None:
    from .dependency_cache import _path as safe_path

    safe_path(lock_path)
    info = os.stat(lock_path, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or not metadata_is_host_owned(info):
        raise ValueError("environment metadata cache lock is not host-owned and private")


def _validate_environment_cache_source(source: Any) -> dict[str, Any]:
    if not isinstance(source, Mapping):
        raise ValueError("environment metadata cache provenance is missing")
    res = dict(source)
    kind = res.get("kind")
    if kind in {"official_maven_metadata", "qlu_maven_mirror"}:
        exp_url = MAVEN_METADATA if kind == "official_maven_metadata" else MAVEN_METADATA_MIRROR
        vat = res.get("verified_at_epoch")
        if (
            set(res) != {"kind", "source_url", "verified_at_epoch", "metadata_sha256"}
            or res.get("source_url") != exp_url or isinstance(vat, bool)
            or not isinstance(vat, (int, float)) or not 0 < vat <= time.time() + 300
        ):
            raise ValueError("environment metadata cache source provenance is incomplete")
    elif kind == "authenticated_artifact_only_handoff":
        expected = {
            "kind", "source_run_id", "handoff_manifest_sha256", "locked_manifest_source_path",
            "locked_manifest_sha256", "locked_manifest_digest", "metadata_source_path", "metadata_sha256",
        }
        if not expected.issubset(res) or not res.get("source_run_id"):
            raise ValueError("environment metadata cache handoff provenance is incomplete")
    else:
        raise ValueError("environment metadata cache source kind is unsupported")
    return res


def _load_environment_metadata_cache_locked(cache_root: Path, cache_entry: Path, key: str, identity: Mapping[str, Any]):
    from .dependency_cache import _parent_fd, _path as safe_path

    _validate_environment_cache_directory(cache_root)
    _validate_environment_cache_directory(cache_entry.parent)
    safe_path(cache_entry)
    try:
        with _parent_fd(cache_entry) as parent:
            fd = os.open(cache_entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not metadata_is_host_owned(info) or info.st_size > MAX_NEOFORGE_METADATA_BYTES * 2:
            raise ValueError("environment metadata cache entry is unsafe or exceeds its size limit")
        raw = stream.read(MAX_NEOFORGE_METADATA_BYTES * 2 + 1)
    record = json.loads(raw)
    if not isinstance(record, Mapping) or record.get("cache_key") != key:
        raise ValueError("environment metadata cache record identity is invalid")
    created_at = record.get("created_at_epoch")
    if isinstance(created_at, bool) or not isinstance(created_at, (int, float)) or not 0 < created_at <= time.time() + 300:
        raise ValueError("environment metadata cache timestamp is invalid")
    metadata = base64.b64decode(record["metadata_base64"], validate=True)
    if len(metadata) > MAX_NEOFORGE_METADATA_BYTES:
        raise ValueError("environment metadata cache XML size is invalid")
    unpinned = not identity.get("target_loader_version")
    cand = _metadata_cache_candidate(metadata, identity)
    if unpinned and time.time() - created_at >= NEOFORGE_UNPINNED_METADATA_TTL_SECONDS:
        return None
    src = _validate_environment_cache_source(record.get("source"))
    return metadata, {
        "kind": "persistent_environment_cache",
        "cache_state": "hit",
        "cache_key": key,
        "cache_path": cache_entry.relative_to(cache_root).as_posix(),
        "metadata_sha256": str(record.get("metadata_sha256", "")),
        "resolved_channel": cand.channel,
        **({"resolved_version": cand.version} if unpinned else {}),
        "source": src,
        "created_at_epoch": created_at,
    }


def _read_environment_metadata_cache(cache_root: Path, cache_entry: Path, key: str, identity: Mapping[str, Any]):
    from .dependency_cache import _lock as cache_lock

    lock_root = cache_root / ".locks"
    lock_name = f"neoforge-metadata-{key}.lock"
    with cache_lock(lock_root, lock_name):
        _validate_environment_cache_directory(cache_root)
        _validate_environment_cache_directory(lock_root)
        _validate_environment_cache_lock(lock_root / lock_name)
        return _load_environment_metadata_cache_locked(cache_root, cache_entry, key, identity)


def _publish_environment_metadata_cache(cache_root: Path, cache_entry: Path, key: str, identity: Mapping[str, Any], metadata: bytes, source: Mapping[str, Any]):
    from .dependency_cache import _atomic as cache_atomic, _lock as cache_lock

    if len(metadata) > MAX_NEOFORGE_METADATA_BYTES:
        raise ValueError("environment metadata XML exceeds its size limit")
    cand = _metadata_cache_candidate(metadata, identity)
    verified_src = _validate_environment_cache_source(source)
    meta_digest = sha256(metadata).hexdigest()
    rec_payload: dict[str, Any] = {
        "schema": identity["schema"],
        "cache_key": key,
        "target_loader": identity["target_loader"],
        "target_minecraft": identity["target_minecraft"],
        "target_loader_version": identity["target_loader_version"],
        "metadata_base64": base64.b64encode(metadata).decode("ascii"),
        "metadata_sha256": meta_digest,
        "resolved_channel": cand.channel,
        "source": verified_src,
        "created_at_epoch": time.time(),
    }
    if not identity["target_loader_version"]:
        rec_payload["resolved_version"] = cand.version
    record = {**rec_payload, "record_sha256": sha256(canonical_json(rec_payload).encode("utf-8")).hexdigest()}
    lock_root = cache_root / ".locks"
    lock_name = f"neoforge-metadata-{key}.lock"
    with cache_lock(lock_root, lock_name):
        _validate_environment_cache_directory(cache_root)
        _validate_environment_cache_directory(lock_root)
        _validate_environment_cache_lock(lock_root / lock_name)
        if existing := _load_environment_metadata_cache_locked(cache_root, cache_entry, key, identity):
            return existing
        cache_entry.parent.mkdir(mode=0o755, exist_ok=True)
        cache_atomic(cache_entry, (canonical_json(record) + "\n").encode("utf-8"))
        published = _load_environment_metadata_cache_locked(cache_root, cache_entry, key, identity)
        if published is None:
            raise ValueError("environment metadata cache publication did not persist")
        return published[0], {**published[1], "cache_state": "stored"}


def _fetch_neoforge_metadata(url: str, source_kind: str, timeout_ctx: Any, request: Mapping[str, Any]):
    with urlopen(url, timeout=_remaining_timeout(timeout_ctx, 60)) as response:
        geturl = getattr(response, "geturl", None)
        if (geturl() if callable(geturl) else url) != url:
            raise ValueError("NeoForge metadata request redirected outside its allowlisted URL")
        metadata = response.read(MAX_NEOFORGE_METADATA_BYTES + 1)
    if len(metadata) > MAX_NEOFORGE_METADATA_BYTES:
        raise ValueError("NeoForge metadata XML exceeds its size limit")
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

    cache_loc = _neoforge_metadata_cache_location(request)
    if cache_loc is not None:
        cached = _read_environment_metadata_cache(*cache_loc)
        if request.get("target_loader_version") and handoff_meta is not None:
            _, mprov = _publish_environment_metadata_cache(*cache_loc, handoff_meta[0], handoff_meta[1])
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
                st = getattr(exc, "code", None)
                lbl = f"HTTP {st}" if type(st) is int else (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
                errors.append(f"{kind}: {lbl}")
                continue
            prov["metadata_sha256"] = sha256(meta).hexdigest()
            return (meta, {**prov, "cache_state": "disabled"}) if cache_loc is None else _publish_environment_metadata_cache(*cache_loc, meta, prov)
        raise ValueError(f"no NeoForge metadata source succeeded ({'; '.join(errors)})")

    if cache_loc is None:
        return _fetch_verified()
    from .dependency_cache import _lock as cache_lock

    c_root, c_entry, key, ident = cache_loc
    lock_root = c_root / ".locks"
    lock_name = f"neoforge-metadata-fetch-{key}.lock"
    with cache_lock(lock_root, lock_name, timeout_seconds=_remaining_timeout(timeout_ctx, 130)):
        _validate_environment_cache_directory(c_root)
        _validate_environment_cache_directory(lock_root)
        _validate_environment_cache_lock(lock_root / lock_name)
        cached = _load_environment_metadata_cache_locked(c_root, c_entry, key, ident)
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
