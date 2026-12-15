"""Native @step artifact verification stages consuming sealed BlobStore ArtifactHandles."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import ZipFile

from dispatcher_sdk.workflows import StepContext

from .atomic_resource import atomic_publish_file
from .evidence import atomic_json, verified_path
from .triad_contracts import run_dir_from_ctx, triad_step
from .workspace import project_relative


def _unwrap_map(val: Any) -> dict[str, Any]:
    data = getattr(val, "data", val)
    return dict(data) if isinstance(data, Mapping) else {}


def validate_submission(manifest: Any) -> None:
    if not isinstance(manifest, dict):
        raise ValueError("artifact verification requires an authenticated handoff")
    receipts = [
        row for row in manifest.get("artifacts", ())
        if isinstance(row, Mapping) and str(row.get("source_path", "")).endswith(("/target-package-receipt.json", "/packaged-jars.json", "/delivery-report.json"))
    ]
    if len(receipts) != 1:
        raise ValueError("select exactly one packaged artifact receipt for artifact verification")


def install_artifact_input(root: str | Path, manifest: Mapping[str, Any], refs: Mapping[str, Any]) -> dict[str, Any]:
    validate_submission(dict(manifest))
    root_p = Path(root)
    row = next(
        row for row in manifest["artifacts"]
        if str(row["source_path"]).endswith(("/target-package-receipt.json", "/packaged-jars.json", "/delivery-report.json"))
    )
    receipt_ref = refs["handoff:" + row["source_path"]]
    receipt = json.loads(verified_path(root_p, receipt_ref).read_text(encoding="utf-8"))
    source = manifest["source"]
    rec_status = receipt.get("status")
    status_ok = rec_status in {"passed", "succeeded", None} or (
        rec_status == "unverified" and receipt.get("hard_gates_status") == "passed"
    )
    if (
        not status_ok
        or (receipt.get("run_id") and receipt.get("run_id") != source["run_id"])
        or (receipt.get("target_commit") and receipt.get("target_commit") != source.get("target_commit"))
    ):
        raise ValueError("package receipt does not bind a clean delivered candidate")
    jar_entries = [
        item for item in (receipt.get("artifacts") or receipt.get("jars") or ())
        if isinstance(item, Mapping) and str(item.get("path") or item.get("relative_path") or "").endswith(".jar")
    ]
    if len(jar_entries) < 1:
        raise ValueError("artifact verification requires a delivered mod JAR")
    jar = jar_entries[0]
    jar_rel = str(jar.get("path") or jar.get("relative_path"))
    jar_ref = refs.get("handoff:" + jar_rel)
    if not isinstance(jar_ref, dict):
        raise ValueError("select the exact JAR authenticated by the package receipt")
    jar_path = verified_path(root_p, jar_ref)
    expected_size = jar.get("size", jar.get("size_bytes"))
    if expected_size is not None and jar_path.stat().st_size != expected_size:
        raise ValueError("delivered JAR size differs from its package receipt")
    descriptor = {
        "schema_version": 1,
        "source_run_id": source["run_id"],
        "target_commit": source["target_commit"],
        "jar_ref": jar_ref,
        "package_receipt_ref": receipt_ref,
    }
    target = root_p / "artifacts" / "artifact-input.json"
    atomic_json(target, descriptor)
    return {"artifact_input": {"path": project_relative(root_p, target).as_posix(), "media_type": "application/json"}}


def extract_binary(jar: Path, destination: Path) -> None:
    """Materialize immutable JAR entries into an isolated runtime classes directory."""
    destination.mkdir(parents=True, exist_ok=False)
    with ZipFile(jar) as archive:
        seen: set[str] = set()
        size = 0
        for item in archive.infolist():
            p = PurePosixPath(item.filename)
            if p.is_absolute() or ".." in p.parts or "\\" in item.filename or item.filename in seen or stat.S_ISLNK(item.external_attr >> 16):
                raise ValueError("unsafe or duplicate delivered JAR entry")
            seen.add(item.filename)
            size += item.file_size
            if size > 256 * 1024 * 1024:
                raise ValueError("expanded delivered JAR exceeds its size limit")
            target = destination / p
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as src, target.open("xb") as out:
                    shutil.copyfileobj(src, out)


def _protected_tree(workspace: Path) -> dict[str, tuple[int, int]]:
    excluded = {".git", ".modport", ".gradle", "build", "run", "runs", "logs", ".sdk-workspace-id", ".AgentAppinfo"}
    result: dict[str, tuple[int, int]] = {}
    from .local_workspace_sandbox import is_sensitive_name

    for directory, names, files in os.walk(workspace, followlinks=False):
        names[:] = [n for n in names if not is_sensitive_name(n)]
        files = [n for n in files if not is_sensitive_name(n)]
        parent = Path(directory)
        if parent == workspace:
            names[:] = [n for n in names if n not in excluded]
            files = [n for n in files if n not in excluded]
        for name in names + files:
            p = parent / name
            if p.is_symlink():
                raise ValueError("symlink in artifact verification candidate")
            if p.is_file():
                st = p.stat()
                result[p.relative_to(workspace).as_posix()] = (st.st_size, st.st_mtime_ns)
    return result


def execute_artifact_verification(ctx: StepContext, *, source: Any, env: Any, probe_meta: Mapping[str, Any] | None = None) -> dict[str, Any]:
    from .lifecycle import read_run_config_readonly
    from .manifest_alignment import align_manifests, extract_jar_manifest, extract_tree_manifest
    from .models import LockedManifest
    from .neoforge_probe import run_client_probe, run_server_probe
    from .probe_contract import validate_probe_report_against_contract

    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_map = _unwrap_map(source)
    env_map = _unwrap_map(env)
    jar_path = ws / ".modport/in/handoff.jar"
    if not jar_path.is_file():
        handoff_h = (getattr(source, "artifacts", None) or {}).get("handoff_jar")
        if handoff_h is not None and callable(getattr(handoff_h, "read_bytes", None)):
            jar_path.parent.mkdir(parents=True, exist_ok=True)
            jar_path.write_bytes(handoff_h.read_bytes())
        else:
            input_desc_path = root / "artifacts" / "artifact-input.json"
            if not input_desc_path.is_file():
                raise ValueError("target_verify requires sealed handoff_jar or artifacts/artifact-input.json")
            desc = json.loads(input_desc_path.read_text(encoding="utf-8"))
            jar_path = verified_path(root, desc["jar_ref"])

    before = _protected_tree(ws)

    mod_id = str(src_map.get("mod_id") or "").strip() or None
    target_mc = str(env_map.get("minecraft_version") or src_map.get("target_minecraft") or "").strip() or None
    locked_path = ws / ".modport/in/locked-manifest.json"
    locked_doc = json.loads(locked_path.read_text(encoding="utf-8")) if locked_path.is_file() else {}
    manifest_obj = LockedManifest.from_mapping(locked_doc) if (isinstance(locked_doc, Mapping) and "sdk_version" in locked_doc) else None
    target_loader = (
        manifest_obj.effective_target_loader if manifest_obj is not None
        else str(env_map.get("target_loader") or src_map.get("target_loader") or "neoforge").strip().lower()
    )
    src_manifest_path = ws / ".modport/in/source-manifest.json"
    source_manifest = (
        json.loads(src_manifest_path.read_text(encoding="utf-8"))
        if src_manifest_path.is_file()
        else extract_tree_manifest(ws, fallback_mod_id=mod_id)
    )
    target_manifest = extract_tree_manifest(ws, fallback_mod_id=mod_id)
    jar_manifest = extract_jar_manifest(
        jar_path,
        fallback_mod_id=mod_id,
        target_loader=target_loader,
        target_minecraft=target_mc,
    )
    expected_mods = list(jar_manifest.get("declared_mod_ids") or target_manifest.get("declared_mod_ids") or ([mod_id] if mod_id else []))
    rt_sel = read_run_config_readonly(root).get("target_runtime_selection")

    rt_parent = root / "artifacts" / "artifact-runtime"
    rt_parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=rt_parent) as tmp:
        classes_dir = Path(tmp) / "classes"
        extract_binary(jar_path, classes_dir)
        server_probe = dict(run_server_probe(
            root,
            ws,
            manifest=manifest_obj,
            mod_ids=expected_mods,
            cache_name="artifact-server-probe-cache",
            binary_classes_dir=classes_dir,
            runtime_selection=rt_sel,
            cancel_check=ctx._cancel_check,
        ))
        client_probe = dict(run_client_probe(
            root,
            ws,
            manifest=manifest_obj,
            mod_ids=expected_mods,
            cache_name="artifact-client-probe-cache",
            binary_classes_dir=classes_dir,
            runtime_selection=rt_sel,
            cancel_check=ctx._cancel_check,
        ))

    srv_contract_errs = (
        validate_probe_report_against_contract(
            server_probe,
            side="server",
            expected_mods=expected_mods,
            target_loader=target_loader,
            target_minecraft=target_mc,
            expect_pass=True,
        )
        if server_probe.get("process_executed") is True
        else []
    )
    if srv_contract_errs:
        server_probe["status"] = "failed"
        server_probe["contract_errors"] = srv_contract_errs
        server_probe["errors"] = [*list(server_probe.get("errors") or ()), *srv_contract_errs]

    cli_contract_errs = (
        validate_probe_report_against_contract(
            client_probe,
            side="client",
            expected_mods=expected_mods,
            target_loader=target_loader,
            target_minecraft=target_mc,
            expect_pass=True,
        )
        if client_probe.get("process_executed") is True
        else []
    )
    if cli_contract_errs:
        client_probe["status"] = "failed"
        client_probe["contract_errors"] = cli_contract_errs
        client_probe["errors"] = [*list(client_probe.get("errors") or ()), *cli_contract_errs]

    if isinstance(probe_meta, Mapping) and probe_meta:
        if probe_meta.get("probe_source"):
            server_probe.setdefault("probe_source", probe_meta["probe_source"])
            client_probe.setdefault("probe_source", probe_meta["probe_source"])
        if probe_meta.get("probe_unverified_checks"):
            unver = list(probe_meta["probe_unverified_checks"])
            server_probe.setdefault("probe_unverified_checks", unver)
            client_probe.setdefault("probe_unverified_checks", unver)

    runtime_regs = dict(server_probe["runtime_registries"]) if isinstance(server_probe.get("runtime_registries"), Mapping) else {}
    alignment = align_manifests(
        source_manifest,
        target_manifest,
        jar_manifest,
        mod_id=mod_id,
        runtime_registries=runtime_regs,
        target_minecraft=target_mc,
        target_loader=target_loader,
    )
    if _protected_tree(ws) != before:
        raise RuntimeError("artifact_binary_shadowed: verification mutated workspace sources")

    for rel, doc in (
        (".modport/out/manifest-alignment-report.json", alignment),
        (".modport/out/neoforge-server-probe-report.json", server_probe),
        (".modport/out/neoforge-client-probe-report.json", client_probe),
    ):
        atomic_publish_file(ws / rel, json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n")

    a_st = str(alignment.get("status") or "failed")
    s_st = (
        str(server_probe.get("status") or "failed")
        if (server_probe.get("process_executed") is True and not srv_contract_errs)
        else "failed"
    )
    c_st = (
        str(client_probe.get("status") or "failed")
        if (client_probe.get("process_executed") is True and client_probe.get("reached_title", True) and not cli_contract_errs)
        else "failed"
    )
    if a_st != "passed" or s_st != "passed" or c_st != "passed":
        raise RuntimeError(f"delivered JAR hard gates failed (alignment={a_st}, server={s_st}, client={c_st})")
    out_res: dict[str, Any] = {
        "preflight_status": "skipped",
        "alignment_status": a_st,
        "server_probe_status": s_st,
        "client_probe_status": c_st,
    }
    if isinstance(probe_meta, Mapping):
        if probe_meta.get("probe_source"):
            out_res["probe_source"] = str(probe_meta["probe_source"])
        if "probe_unverified_checks" in probe_meta:
            out_res["probe_unverified_checks"] = [str(x) for x in (probe_meta.get("probe_unverified_checks") or ())]
    return out_res


@triad_step("artifact_test_report")
def step_artifact_test_report(ctx: StepContext, *, executed: Any, source: Any, env: Any) -> dict[str, Any]:
    from .handlers import PENDING_VERIFICATION_SCOPES

    del source, env
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    exec_map = _unwrap_map(executed)
    alignment = json.loads((ws / ".modport/in/manifest-alignment-report.json").read_text(encoding="utf-8"))
    srv = json.loads((ws / ".modport/in/neoforge-server-probe-report.json").read_text(encoding="utf-8"))
    cli = json.loads((ws / ".modport/in/neoforge-client-probe-report.json").read_text(encoding="utf-8"))
    hard_ok = all(x == "passed" for x in (exec_map.get("alignment_status"), exec_map.get("server_probe_status"), exec_map.get("client_probe_status")))
    hard_status = "passed" if hard_ok else "failed"
    status = "passed" if hard_ok else "failed"
    pending_scopes = list(PENDING_VERIFICATION_SCOPES)
    for extra in (exec_map.get("probe_unverified_checks") or ()):
        tag = f"probe:{extra}"
        if tag not in pending_scopes:
            pending_scopes.append(tag)
    report = {
        "schema_version": 1,
        "status": status,
        "hard_gates_status": hard_status,
        "acceptance_status": "unverified",
        "pending_verification": pending_scopes,
        "probe_source": exec_map.get("probe_source"),
        "probe_unverified_checks": list(exec_map.get("probe_unverified_checks") or ()),
        "manifest_alignment": alignment,
        "server_probe": srv,
        "client_probe": cli,
    }
    encoded = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_publish_file(ws / ".modport/out/artifact-verification-report.json", encoded)
    atomic_publish_file(root / "artifacts/artifact-verification-report.json", encoded)
    if not hard_ok:
        raise RuntimeError("artifact verification hard gates failed")
    return {"status": status, "hard_gates_status": hard_status, "acceptance_status": "unverified"}
