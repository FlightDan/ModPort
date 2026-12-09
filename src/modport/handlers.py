"""Native @step deterministic stages: source, target_build, acceptance_preflight, acceptance_build, client_smoke, and delivery."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit

from dispatcher_sdk.workflows import ArtifactHandle, StepContext

from .atomic_resource import atomic_publish_file
from .author_contracts import target_build_requirements
from .build_environment import (
    DEFAULT_AGENT_MODEL, DEFAULT_REASONING_EFFORT, FORGE_BASELINE_INIT, MAVEN_METADATA,
    MAVEN_METADATA_MIRROR, MAX_NEOFORGE_METADATA_BYTES, MDK_REPOSITORY_TEMPLATE,
    MIN_CLIENT_LAUNCH_SECONDS, WORKFLOW_VERSION, _PARTIAL_TARGET_TASK_GUARD, _exec,
    _forge_baseline_init, _hash_sandbox_java, _host_environment_build_cache,
    _locked_java_executable, _locked_java_home, _remaining_timeout, _resolve_artifact_ref,
    _resolve_neoforge_metadata, _sandboxed_build_command, _seed_gradle_wrapper_distribution,
    _seed_gradle_wrapper_from_request, _test_evidence_declarations, _validate_evidence_record,
    _verify_locked_artifacts, _wrapper_cache_diagnostic, _write_json, business_gates_disabled,
    compile_package_scope, discover_package_jars, preflight_codex_host, preflight_opencode_host,
    resolve_neoforge_versions, validate_baseline_gradle_tasks,
)
from .evidence import verified_path
from .models import LockedManifest
from .triad_contracts import run_dir_from_ctx, triad_step

PENDING_VERIFICATION_SCOPES: tuple[str, ...] = (
    "custom_gameplay_semantics",
    "gui_visual_layout_and_interaction",
    "multiplayer_and_edge_case_interactions",
)


def _unwrap_map(val: Any) -> dict[str, Any]:
    data = getattr(val, "data", val)
    return dict(data) if isinstance(data, Mapping) else {}


def _read_in_json(ws: Path, rel: str) -> dict[str, Any]:
    p = ws / rel
    if not p.is_file():
        return {}
    doc = json.loads(p.read_text(encoding="utf-8"))
    return dict(doc) if isinstance(doc, Mapping) else {}


def _write_out_json(ws: Path, rel: str, payload: Mapping[str, Any]) -> Path:
    return atomic_publish_file(ws / rel, json.dumps(dict(payload), indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def _combined_gate(reports: list[dict[str, Any]]) -> dict[str, Any]:
    if not reports:
        return {"status": "failed", "errors": ["No deliverable JAR"]}
    if len(reports) == 1:
        return reports[0]
    failed = next((r for r in reports if r.get("status") != "passed"), None)
    return {
        **(failed or reports[0]),
        "packages": reports,
        "errors": [err for r in reports for err in r.get("errors", [])],
    }


def _has_run_data_task(workspace: Path) -> bool:
    for fname in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"):
        cand = workspace / fname
        if cand.is_file() and not cand.is_symlink():
            if re.search(r"\b(?:runData|clientData|serverData|data\s*\()\b", cand.read_text(encoding="utf-8", errors="replace")):
                return True
    return False


def _copy_clean_checkout(checkout_dir: Path, dest_ws: Path) -> None:
    from .local_workspace_sandbox import is_sensitive_name

    for item in sorted(checkout_dir.iterdir()):
        if item.name in {".git", ".modport", ".sdk-workspace-id", ".AgentAppinfo"} or is_sensitive_name(item.name):
            continue
        if item.is_symlink():
            raise ValueError(f"source checkout contains forbidden symlink: {item.name}")
        target = dest_ws / item.name
        if item.is_dir():
            shutil.copytree(
                item,
                target,
                symlinks=False,
                ignore=lambda _d, names: [n for n in names if n == ".git" or is_sensitive_name(n)],
            )
        elif item.is_file():
            shutil.copy2(item, target)


@triad_step("source")
def step_source(ctx: StepContext, request_envelope: Mapping[str, Any]) -> dict[str, Any]:
    from .manifest_alignment import extract_tree_manifest

    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    env_doc = dict(request_envelope or {})
    req_raw = env_doc.get("request")
    if isinstance(req_raw, Mapping):
        request = dict(req_raw)
    elif (root / "run.json").is_file():
        hdr = json.loads((root / "run.json").read_text(encoding="utf-8"))
        request = {**(dict(hdr["request"]) if isinstance(hdr.get("request"), Mapping) else {}), **env_doc}
    else:
        request = dict(env_doc)
    mode = str(env_doc.get("workflow_mode") or request.get("workflow_mode") or "migration")
    mod_id = str(request.get("mod_id") or "mod").strip() or "mod"
    src_mc = str(request.get("source_minecraft") or "1.20.1")
    tgt_mc = str(request.get("target_minecraft") or "1.21.1")
    src_loader = str(request.get("source_loader") or "forge")
    tgt_loader = str(request.get("target_loader") or "neoforge")

    if mode == "skill_generation":
        empty_sha = ctx.base_sha or ctx.git.ensure_empty_root_commit()
        src_meta = {
            "source_commit": empty_sha,
            "workflow_mode": mode,
            "request": request,
        }
        _write_out_json(ws, ".modport/out/source.json", src_meta)
        _write_out_json(ws, ".modport/out/source-manifest.json", {"declared_mod_ids": [mod_id]})
        return {
            "mod_id": mod_id,
            "source_commit": empty_sha,
            "source_minecraft": src_mc,
            "target_minecraft": tgt_mc,
            "source_loader": src_loader,
            "target_loader": tgt_loader,
            "workflow_mode": mode,
        }

    from .artifact_handoff import validate_handoff

    handoff_manifest_path = root / "artifacts" / "handoff" / "manifest.json"
    handoff = validate_handoff(root / "artifacts" / "handoff") if handoff_manifest_path.is_file() else None
    repository = str(request.get("source_repository") or "").strip()
    revision = str(request.get("source_revision") or "HEAD").strip()
    clone_source = repository if handoff is None else str(root / "artifacts" / "handoff" / handoff["repository_bundle"]["path"])
    if not clone_source:
        raise ValueError("invalid_request: source_repository is required")
    if handoff is None:
        parsed = urlsplit(repository)
        if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
            raise ValueError("unsafe_repository_url: source_repository must not embed credentials, query strings, or fragments")

    git_home = root / "toolchains" / "git-home"
    git_home.mkdir(parents=True, exist_ok=True)
    git_env = {
        "HOME": str(git_home), "XDG_CONFIG_HOME": str(git_home),
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
    }
    with TemporaryDirectory(prefix="modport-src-import-") as tmp:
        stage_repo = Path(tmp) / "checkout"
        clone_cmd = ["git", "clone", *(["--no-checkout"] if request.get("source_snapshot") is True else []), clone_source, str(stage_repo)]
        clone_res = _exec(
            clone_cmd,
            cwd=root, log=root / "logs" / "source-clone.log", timeout=900, env=git_env, cancel_check=ctx._cancel_check,
        )
        if clone_res.returncode:
            raise RuntimeError("source_clone_failed: source repository clone failed")
        if request.get("source_snapshot") is True:
            (stage_repo / ".git" / "info").mkdir(parents=True, exist_ok=True)
            (stage_repo / ".git" / "info" / "attributes").write_text(
                "* -text -filter -ident -working-tree-encoding\n", encoding="utf-8"
            )
        checkout_rev = str(handoff["source"]["target_commit"]) if handoff is not None else revision
        rev_res = _exec(
            ["git", "-C", str(stage_repo), "rev-parse", f"{checkout_rev}^{{commit}}"],
            cwd=root, log=root / "logs" / "source-resolve.log", timeout=60, env=git_env,
        )
        if rev_res.returncode:
            raise ValueError(f"source_ref_invalid: cannot resolve source revision {checkout_rev}")
        commit = rev_res.stdout.strip().splitlines()[-1]
        co_res = _exec(
            ["git", "-C", str(stage_repo), "checkout", "--detach", commit],
            cwd=root, log=root / "logs" / "source-checkout.log", timeout=120, env=git_env,
        )
        if co_res.returncode:
            raise RuntimeError(f"source_checkout_failed: could not checkout {commit}")
        if handoff is not None and handoff["source"].get("source_commit"):
            ctx.git.import_repo(stage_repo, ref=str(handoff["source"]["source_commit"]), dest_ref="refs/sdk/handoff-origin")
        imported = ctx.git.import_repo(stage_repo, ref=commit, dest_ref="refs/sdk/source")
        ctx.base_sha = imported.head_sha
        _copy_clean_checkout(stage_repo, ws)

    if mode == "artifact_verification":
        input_desc_p = root / "artifacts" / "artifact-input.json"
        if input_desc_p.is_file():
            desc = json.loads(input_desc_p.read_text(encoding="utf-8"))
            jar_src = verified_path(root, desc["jar_ref"])
            out_jar = ws / ".modport/out/handoff.jar"
            out_jar.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(jar_src, out_jar)
        elif request.get("handoff_jar") and Path(str(request["handoff_jar"])).is_file():
            out_jar = ws / ".modport/out/handoff.jar"
            out_jar.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(str(request["handoff_jar"])), out_jar)

    source_manifest = extract_tree_manifest(ws, fallback_mod_id=mod_id)
    source_commit = str(handoff["source"]["source_commit"]) if handoff is not None else commit
    evidence: dict[str, Any] = {
        "source_repository": repository,
        "requested_revision": revision,
        "source_commit": source_commit,
        "imported_commit": commit,
        "workflow_mode": mode,
        "request": request,
    }
    if request.get("source_snapshot") is True:
        evidence["source_snapshot"] = True
    if handoff is not None:
        evidence["artifact_handoff"] = {
            "source_run_id": handoff["source"]["run_id"],
            "target_commit": handoff["source"]["target_commit"],
            "acceptance_status": "unverified",
            "scheduler_history_imported": False,
        }
    _write_out_json(ws, ".modport/out/source.json", evidence)
    _write_out_json(ws, ".modport/out/source-manifest.json", source_manifest)
    _write_json(root / "artifacts" / "source.json", {k: v for k, v in evidence.items() if k != "request"})
    _write_json(root / "request.json", request)
    return {
        "mod_id": mod_id,
        "source_commit": source_commit,
        "source_minecraft": src_mc,
        "target_minecraft": tgt_mc,
        "source_loader": src_loader,
        "target_loader": tgt_loader,
        "workflow_mode": mode,
    }


def _materialize_sealed_jars(ctx: StepContext, ws: Path) -> list[tuple[str, Path]]:
    """Materialize every sealed subproject JAR from BlobStore handles in packaged-jars.json."""
    pkg_doc = _read_in_json(ws, ".modport/in/packaged-jars.json")
    entries = pkg_doc.get("jars") if isinstance(pkg_doc.get("jars"), list) else []
    materialized: list[tuple[str, Path]] = []
    stage_dir = ws / ".modport" / "sealed-jars"
    stage_dir.mkdir(parents=True, exist_ok=True)
    for idx, row in enumerate(entries):
        if not isinstance(row, Mapping):
            continue
        rel = str(row.get("relative_path") or row.get("name") or f"mod-{idx}.jar")
        dest = stage_dir / f"{idx:02d}-{Path(rel).name}"
        raw_handle = row.get("blob_handle") or row.get("handle")
        if isinstance(raw_handle, Mapping):
            handle = ArtifactHandle.from_dict(raw_handle, blob_store=ctx.blobs)
            ctx.blobs.materialize(handle, dest, workspace_root=ws, read_only=True)
            materialized.append((rel, dest))
        elif idx == 0 and (ws / ".modport/in/primary-mod.jar").is_file():
            materialized.append((rel, ws / ".modport/in/primary-mod.jar"))
    if not materialized and (ws / ".modport/in/primary-mod.jar").is_file():
        materialized.append(("build/libs/primary-mod.jar", ws / ".modport/in/primary-mod.jar"))
    if not materialized:
        raise RuntimeError("jar_missing: no sealed packaged JAR handle available")
    return materialized


@triad_step("target_build")
def step_target_build(
    ctx: StepContext,
    *,
    candidate: Any,
    env: Any,
    source: Any,
    base_commit: Any = None,
) -> dict[str, Any]:
    from .lifecycle import read_run_config_readonly
    from .manifest_alignment import align_manifests, extract_jar_manifest, extract_tree_manifest

    del candidate, base_commit
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_map = _unwrap_map(source)
    env_map = _unwrap_map(env)
    mod_id = str(src_map.get("mod_id") or "").strip() or None
    target_mc = str(env_map.get("minecraft_version") or src_map.get("target_minecraft") or "").strip() or None

    source_manifest = _read_in_json(ws, ".modport/in/source-manifest.json") or extract_tree_manifest(ws, fallback_mod_id=mod_id)
    target_manifest = extract_tree_manifest(ws, fallback_mod_id=mod_id)
    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    manifest_obj = LockedManifest.from_mapping(locked_doc) if (locked_doc and "sdk_version" in locked_doc) else None
    defer_runtime = bool(manifest_obj and manifest_obj.request.validation_scope == "compile_package")

    if not (ws / "gradlew").is_file():
        raise RuntimeError("gradle_wrapper_missing: gradlew is missing in ephemeral workspace")
    run_datagen = bool(target_manifest.get("has_datagen_providers")) and not defer_runtime and _has_run_data_task(ws)
    tasks = ("clean", "runData", "build") if run_datagen else ("clean", "build")
    gradle_argv = ["bash", "/workspace/gradlew", "--no-daemon", *tasks, "-x", "check", "-x", "test", "-x", "runGameTestServer"]

    java_home = _locked_java_executable(root, manifest_obj).parent.parent if manifest_obj is not None else _locked_java_home(root)
    rt_sel = read_run_config_readonly(root).get("target_runtime_selection")
    cmd = _sandboxed_build_command(
        root,
        ws,
        gradle_argv,
        cache_name="target-gradle-cache",
        java_home=java_home,
        runtime_selection=rt_sel,
    )
    log_path = root / "logs" / "target-build.log"
    completed = _exec(cmd, cwd=root, log=log_path, timeout=7200.0, cancel_check=ctx._cancel_check)
    atomic_publish_file(ws / ".modport/out/target-build.log", (completed.stdout or "") + "\n")
    if completed.returncode != 0:
        raise RuntimeError(f"target_build_failed: Gradle exited with {completed.returncode}")

    jars = discover_package_jars(ws)
    if not jars:
        raise RuntimeError("jar_missing: no deliverable JAR found in build/libs")

    align_reports: list[dict[str, Any]] = []
    jar_entries: list[dict[str, Any]] = []
    for idx, jar_p in enumerate(jars):
        rel = jar_p.relative_to(ws).as_posix()
        size = jar_p.stat().st_size
        blob_handle = ctx.blobs.put_file(jar_p, name=f"packaged_jar_{idx}", source_path=rel)
        jar_entries.append({
            "name": jar_p.name,
            "relative_path": rel,
            "size_bytes": size,
            "blob_handle": blob_handle.to_dict(),
        })
        j_man = extract_jar_manifest(jar_p, fallback_mod_id=mod_id)
        align_reports.append(align_manifests(source_manifest, target_manifest, j_man, mod_id=mod_id, target_minecraft=target_mc))

    primary_jar = jars[0]
    primary_rel = primary_jar.relative_to(ws).as_posix()
    out_primary = ws / ".modport/out/primary-mod.jar"
    out_primary.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(primary_jar, out_primary)

    alignment = _combined_gate(align_reports)
    _write_out_json(ws, ".modport/out/packaged-jars.json", {
        "schema_version": 1,
        "candidate_commit": ctx.base_sha,
        "primary_jar_rel": primary_rel,
        "jars": jar_entries,
    })
    _write_out_json(ws, ".modport/out/manifest-alignment-report.json", alignment)
    if alignment.get("status") != "passed":
        raise RuntimeError(f"manifest_alignment_failed: {'; '.join(alignment.get('errors', ())) or 'alignment mismatch'}")
    return {
        "status": "passed",
        "primary_jar_rel": primary_rel,
        "jar_count": len(jars),
        "alignment_status": "passed",
    }


@triad_step("acceptance_preflight")
def step_acceptance_preflight(
    ctx: StepContext,
    *,
    dev: Any,
    env: Any,
    base_commit: Any = None,
) -> dict[str, Any]:
    del dev, base_commit
    ws = ctx.workspace
    env_map = _unwrap_map(env)
    excluded = {".git", ".gradle", ".modport", "build", "run", "runs", ".sdk-workspace-id", ".AgentAppinfo"}
    forbidden = [
        p.relative_to(ws).as_posix()
        for p in sorted(ws.rglob("*"))
        if p.is_file() and not p.is_symlink()
        and not any(part in excluded for part in p.relative_to(ws).parts)
        and p.stat().st_size <= 4 * 1024 * 1024
        and "net.minecraftforge" in p.read_text(encoding="utf-8", errors="replace").lower()
    ]
    if forbidden:
        raise RuntimeError(f"forbidden_dependency: Forge imports remain in {forbidden[:5]!r}")

    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    java_ver = int(env_map.get("java_version") or 21)
    if locked_doc and "sdk_version" in locked_doc:
        manifest = LockedManifest.from_mapping(locked_doc)
        java_ver = int(manifest.java_version)
        reqs = target_build_requirements(manifest)
        props_p, build_p = ws / reqs["properties_file"], ws / reqs["build_file"]
        if props_p.is_file() and build_p.is_file():
            prop_txt = props_p.read_text(encoding="utf-8", errors="replace")
            build_txt = build_p.read_text(encoding="utf-8", errors="replace")
            for k, expected_v in reqs["properties"].items():
                aliases = reqs.get("property_aliases", {}).get(k, [k])
                observed = [
                    m.group(1).strip()
                    for alias in aliases
                    for m in re.finditer(rf"(?m)^\s*{re.escape(alias)}\s*=\s*([^\r\n]*)$", prop_txt)
                ]
                if not observed or any(actual != expected_v for actual in observed):
                    raise RuntimeError(f"target_toolchain_mismatch: {k} does not match locked manifest")
            if re.search(rf"JavaLanguageVersion\s*\.\s*of\s*\(\s*{re.escape(reqs['java_version'])}\s*\)", build_txt) is None:
                raise RuntimeError("target_toolchain_mismatch: Java toolchain does not match locked manifest")

    align_doc = _read_in_json(ws, ".modport/in/manifest-alignment-report.json")
    if align_doc and align_doc.get("status") != "passed":
        raise RuntimeError("manifest_alignment_failed: sealed manifest alignment report did not pass")
    preflight_doc = {"schema_version": 1, "status": "passed", "java_version": java_ver, "forbidden_imports": []}
    _write_out_json(ws, ".modport/out/acceptance-preflight.json", preflight_doc)
    return {"status": "passed", "java_version": java_ver, "forbidden_imports": []}


@triad_step("acceptance_build")
def step_acceptance_build(
    ctx: StepContext,
    *,
    preflight: Any,
    build: Any,
    env: Any,
    source: Any,
    base_commit: Any = None,
) -> dict[str, Any]:
    from .artifact_verification import extract_binary
    from .lifecycle import read_run_config_readonly
    from .manifest_alignment import align_manifests, extract_jar_manifest, extract_tree_manifest
    from .neoforge_probe import run_server_probe

    del preflight, build, base_commit
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_map, env_map = _unwrap_map(source), _unwrap_map(env)
    mod_id = str(src_map.get("mod_id") or "").strip() or None
    target_mc = str(env_map.get("minecraft_version") or src_map.get("target_minecraft") or "").strip() or None
    source_manifest = _read_in_json(ws, ".modport/in/source-manifest.json") or extract_tree_manifest(ws, fallback_mod_id=mod_id)
    target_manifest = extract_tree_manifest(ws, fallback_mod_id=mod_id)
    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    manifest_obj = LockedManifest.from_mapping(locked_doc) if (locked_doc and "sdk_version" in locked_doc) else None
    expected_mods = list(target_manifest.get("declared_mod_ids") or ([mod_id] if mod_id else []))
    rt_sel = read_run_config_readonly(root).get("target_runtime_selection")

    sealed_jars = _materialize_sealed_jars(ctx, ws)
    probes: list[dict[str, Any]] = []
    alignments: list[dict[str, Any]] = []
    rt_parent = root / "artifacts" / "artifact-runtime"
    rt_parent.mkdir(parents=True, exist_ok=True)
    for idx, (_rel, jar_p) in enumerate(sealed_jars):
        with TemporaryDirectory(dir=rt_parent) as tmp:
            classes = Path(tmp) / "classes"
            extract_binary(jar_p, classes)
            raw = run_server_probe(
                root,
                ws,
                execution_id=f"{ctx.ticket_id}-srv-{idx}",
                manifest=manifest_obj,
                mod_ids=expected_mods,
                cache_name="acceptance-probe-gradle-cache",
                binary_classes_dir=classes,
                run_gametest=bool(target_manifest.get("has_native_gametests")),
                package_index=(idx if len(sealed_jars) > 1 else None),
                runtime_selection=rt_sel,
                cancel_check=ctx._cancel_check,
            )
            probes.append(raw)
            alignments.append(
                align_manifests(
                    source_manifest,
                    target_manifest,
                    extract_jar_manifest(jar_p, fallback_mod_id=mod_id),
                    mod_id=mod_id,
                    runtime_registries=raw.get("runtime_registries") or None,
                    target_minecraft=target_mc,
                )
            )

    probe = _combined_gate(probes)
    rt_align = _combined_gate(alignments)
    exec_ok = probe.get("process_executed") is True
    ok = probe.get("status") == "passed" and exec_ok and rt_align.get("status") == "passed"
    errors = list(probe.get("errors", [])) + ([] if exec_ok else ["server_probe_not_executed"]) + list(rt_align.get("errors", []))
    report_doc = {
        "schema_version": 1,
        "kind": "neoforge_server_probe_gate",
        "status": "passed" if ok else "failed",
        "probe": probe,
        "runtime_alignment": rt_align,
        "errors": errors,
        "acceptance_status": "unverified",
        "pending_verification": list(PENDING_VERIFICATION_SCOPES),
    }
    _write_out_json(ws, ".modport/out/neoforge-server-probe-report.json", report_doc)
    if not ok:
        raise RuntimeError(f"neoforge_server_probe_failed: {'; '.join(errors) or 'server probe failed'}")
    return {
        "status": "passed",
        "process_executed": bool(probe.get("process_executed", True)),
        "loaded_mods": [str(m) for m in (probe.get("loaded_mods") or ())],
        "errors": [],
    }


@triad_step("client_smoke")
def step_client_smoke(
    ctx: StepContext,
    *,
    server_probe: Any,
    build: Any,
    env: Any,
    source: Any,
    base_commit: Any = None,
) -> dict[str, Any]:
    from .artifact_verification import extract_binary
    from .lifecycle import read_run_config_readonly
    from .manifest_alignment import extract_tree_manifest
    from .neoforge_probe import run_client_probe

    del server_probe, build, env, base_commit
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_map = _unwrap_map(source)
    mod_id = str(src_map.get("mod_id") or "").strip() or None
    target_manifest = extract_tree_manifest(ws, fallback_mod_id=mod_id)
    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    manifest_obj = LockedManifest.from_mapping(locked_doc) if (locked_doc and "sdk_version" in locked_doc) else None
    expected_mods = list(target_manifest.get("declared_mod_ids") or ([mod_id] if mod_id else []))
    rt_sel = read_run_config_readonly(root).get("target_runtime_selection")

    sealed_jars = _materialize_sealed_jars(ctx, ws)
    probes: list[dict[str, Any]] = []
    rt_parent = root / "artifacts" / "artifact-runtime"
    rt_parent.mkdir(parents=True, exist_ok=True)
    for idx, (_rel, jar_p) in enumerate(sealed_jars):
        with TemporaryDirectory(dir=rt_parent) as tmp:
            classes = Path(tmp) / "classes"
            extract_binary(jar_p, classes)
            probes.append(
                run_client_probe(
                    root,
                    ws,
                    execution_id=f"{ctx.ticket_id}-cli-{idx}",
                    manifest=manifest_obj,
                    mod_ids=expected_mods,
                    cache_name="acceptance-client-gradle-cache",
                    binary_classes_dir=classes,
                    package_index=(idx if len(sealed_jars) > 1 else None),
                    runtime_selection=rt_sel,
                    cancel_check=ctx._cancel_check,
                )
            )

    probe = _combined_gate(probes)
    reached_title = bool(probe.get("reached_title"))
    exec_ok = probe.get("process_executed") is True
    ok = probe.get("status") == "passed" and exec_ok and reached_title
    errors = list(probe.get("errors", [])) + ([] if exec_ok else ["client_probe_not_executed"])
    report_doc = {
        "schema_version": 1,
        "kind": "neoforge_client_probe_gate",
        "status": "passed" if ok else "failed",
        "probe": probe,
        "reached_title": reached_title,
        "errors": errors,
        "acceptance_status": "unverified",
        "pending_verification": list(PENDING_VERIFICATION_SCOPES),
    }
    _write_out_json(ws, ".modport/out/neoforge-client-probe-report.json", report_doc)
    if not ok:
        raise RuntimeError(f"neoforge_client_probe_failed: {'; '.join(errors) or 'client TitleScreen probe failed'}")
    return {
        "status": "passed",
        "process_executed": bool(probe.get("process_executed", True)),
        "reached_title": True,
        "loaded_mods": [str(m) for m in (probe.get("loaded_mods") or ())],
    }


@triad_step("delivery")
def step_delivery(
    ctx: StepContext,
    *,
    source: Any,
    env: Any,
    build: Any,
    preflight: Any,
    server_probe: Any = None,
    client_probe: Any = None,
    final_cleanup: Any = None,
    base_commit: Any = None,
) -> dict[str, Any]:
    from .desktop_local_source import export_verified_tree_to_local_workspace
    from .manifest_alignment import align_manifests, extract_jar_manifest, extract_tree_manifest
    from .workspace import workspace_spec

    del build, final_cleanup, base_commit
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_map, env_map, pref_map = _unwrap_map(source), _unwrap_map(env), _unwrap_map(preflight)
    if pref_map.get("status") != "passed":
        raise RuntimeError("preflight_failed: acceptance preflight did not pass")

    sealed_align = _read_in_json(ws, ".modport/in/manifest-alignment-report.json")
    if sealed_align.get("status") != "passed":
        raise RuntimeError("manifest_alignment_failed: sealed manifest-alignment-report.json did not pass")

    mod_id = str(src_map.get("mod_id") or "").strip() or None
    target_mc = str(env_map.get("minecraft_version") or src_map.get("target_minecraft") or "").strip() or None
    source_manifest = _read_in_json(ws, ".modport/in/source-manifest.json") or extract_tree_manifest(ws, fallback_mod_id=mod_id)
    target_manifest = extract_tree_manifest(ws, fallback_mod_id=mod_id)

    sealed_jars = _materialize_sealed_jars(ctx, ws)
    rechecks = [
        align_manifests(
            source_manifest,
            target_manifest,
            extract_jar_manifest(jar_p, fallback_mod_id=mod_id),
            mod_id=mod_id,
            target_minecraft=target_mc,
        )
        for _rel, jar_p in sealed_jars
    ]
    recheck_gate = _combined_gate(rechecks)
    if recheck_gate.get("status") != "passed":
        raise RuntimeError(f"manifest_alignment_failed: sealed JARs disagree with terminal workspace ({recheck_gate.get('errors')})")

    full_scope = server_probe is not None or client_probe is not None
    if full_scope:
        srv_map, cli_map = _unwrap_map(server_probe), _unwrap_map(client_probe)
        if srv_map.get("status") != "passed" or srv_map.get("process_executed") is False:
            raise RuntimeError("neoforge_server_probe_failed: server probe did not execute and pass")
        if cli_map.get("status") != "passed" or cli_map.get("process_executed") is False or not cli_map.get("reached_title", True):
            raise RuntimeError("neoforge_client_probe_failed: client smoke probe did not execute and pass")
        for snap_in, art_key, out_name in (
            (server_probe, "neoforge_server_probe_report", "neoforge-server-probe-report.json"),
            (client_probe, "neoforge_client_probe_report", "neoforge-client-probe-report.json"),
        ):
            handle = (getattr(snap_in, "artifacts", None) or {}).get(art_key)
            if handle is not None and callable(getattr(handle, "read_json", None)):
                pdoc = handle.read_json()
                if not isinstance(pdoc, Mapping) or pdoc.get("status") != "passed" or ((pdoc.get("probe") or {}).get("process_executed") is False):
                    raise RuntimeError(f"{art_key}_failed: sealed probe report did not execute and pass")
                atomic_publish_file(root / "artifacts" / out_name, json.dumps(dict(pdoc), indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    atomic_publish_file(root / "artifacts" / "manifest-alignment-report.json", json.dumps(sealed_align, indent=2, sort_keys=True, ensure_ascii=False) + "\n")

    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    req_doc = locked_doc.get("request") if isinstance(locked_doc.get("request"), Mapping) else {}
    user_output_dir = Path(str(req_doc["output_dir"])).resolve() if isinstance(req_doc, Mapping) and req_doc.get("output_dir") else None

    exported_jars: list[dict[str, Any]] = []
    pkg_export_root = root / "artifacts" / "packages"
    for rel, jar_p in sealed_jars:
        safe_rel = Path(rel)
        if safe_rel.is_absolute() or ".." in safe_rel.parts:
            safe_rel = Path(jar_p.name)
        dest_run_jar = pkg_export_root / safe_rel
        atomic_publish_file(dest_run_jar, jar_p.read_bytes(), mode=0o644)
        if user_output_dir is not None:
            atomic_publish_file(user_output_dir / safe_rel.name, jar_p.read_bytes(), mode=0o644)
        exported_jars.append({
            "name": jar_p.name,
            "relative_path": f"artifacts/packages/{safe_rel.as_posix()}",
            "size_bytes": dest_run_jar.stat().st_size,
        })

    local_sync = None
    if (ws_spec := workspace_spec(root)) is not None:
        local_sync = export_verified_tree_to_local_workspace(ws, ws_spec)

    terminal_status = "succeeded" if full_scope else "unverified"
    report = {
        "schema_version": 1, "status": terminal_status, "hard_gates_status": "passed",
        "acceptance_status": "unverified", "pending_verification": list(PENDING_VERIFICATION_SCOPES),
        "candidate_commit": ctx.base_sha, "target_commit": ctx.base_sha,
        "jars": exported_jars, "local_workspace_sync": local_sync, "events": ".modport/sdk/state.sqlite3",
    }
    encoded = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_publish_file(ws / ".modport/out/delivery-report.json", encoded)
    atomic_publish_file(root / "artifacts" / "delivery-report.json", encoded)
    return {
        "status": terminal_status,
        "hard_gates_status": "passed",
        "acceptance_status": "unverified",
        "jars": exported_jars,
    }
