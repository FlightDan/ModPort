"""Native @step deterministic stages: mod_scan, codemod, build_prepare, early_compile, and migration_inventory."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

from dispatcher_sdk.workflows import StepContext

from .build_preparation import (
    BuildPreparationError,
    UnsupportedBuildLayout,
    apply_build_preparation,
    authenticate_target_config,
    draft_build_preparation,
)
from .codemod import VersionIdentity, apply_codemod, audited_import_rules, plan_codemod
from .models import LockedManifest
from .triad_contracts import run_dir_from_ctx, triad_step

TRUSTED_SCANNER = Path(__file__).with_name("skill_tools") / "scan.py"


def _read_in_json(ws: Path, rel: str) -> dict[str, Any]:
    path = ws / rel
    if not path.is_file():
        return {}
    doc = json.loads(path.read_text(encoding="utf-8"))
    return dict(doc) if isinstance(doc, Mapping) else {}


def _write_out_json(ws: Path, rel: str, payload: Mapping[str, Any]) -> Path:
    dest = ws / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(dict(payload), indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return dest


def _unwrap_data(val: Any) -> dict[str, Any]:
    data = getattr(val, "data", val)
    return dict(data) if isinstance(data, Mapping) else {}


@triad_step("mod_scan")
def step_mod_scan(ctx: StepContext, *, source: Any, skills: Any) -> dict[str, Any]:
    del skills
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_data = _unwrap_data(source)
    candidate_sha = ctx.base_sha or str(src_data.get("source_commit") or "0" * 40)
    resolved_doc = _read_in_json(ws, ".modport/in/resolved-skills.json")
    refs = resolved_doc.get("skill_references") if isinstance(resolved_doc.get("skill_references"), Mapping) else {}
    identities = resolved_doc.get("identities") if isinstance(resolved_doc.get("identities"), Mapping) else {}

    skill_reports: dict[str, Any] = {}
    complete = True
    finding_count = 0
    gap_count = 0
    for kind in ("platform", "java"):
        ref = refs.get(kind) if isinstance(refs, Mapping) else None
        rules_rel = ref.get("path") if isinstance(ref, Mapping) else None
        rules_path = (root / str(rules_rel) / "rules.json") if isinstance(rules_rel, str) else None
        if rules_path is not None and rules_path.is_file() and TRUSTED_SCANNER.is_file():
            import tempfile

            with tempfile.TemporaryDirectory(prefix=f"modport-scan-{kind}-") as td:
                out_dir = Path(td) / "report"
                argv = [sys.executable, "-I", str(TRUSTED_SCANNER), "--root", str(ws), "--rules", str(rules_path), "--output", str(out_dir)]
                id_pair = identities.get(kind) if isinstance(identities, Mapping) else {}
                if isinstance(id_pair, Mapping):
                    for side in ("source", "target"):
                        side_map = id_pair.get(side)
                        if isinstance(side_map, Mapping):
                            for k, v in side_map.items():
                                argv.extend([f"--{side}-{str(k).replace('_', '-')}", str(v)])
                proc = ctx.exec(argv, timeout=90.0, check=False)
                scan_file = out_dir / "scan.json"
                if proc.returncode in (0, 3) and scan_file.is_file():
                    rep = json.loads(scan_file.read_text(encoding="utf-8"))
                else:
                    rep = {"scan_complete": False, "findings": [], "known_gaps": []}
                    complete = False
        else:
            rep = {"scan_complete": True, "findings": [], "known_gaps": []}
        findings = rep.get("findings") if isinstance(rep.get("findings"), list) else []
        gaps = rep.get("known_gaps") if isinstance(rep.get("known_gaps"), list) else []
        finding_count += len(findings)
        gap_count += len(gaps)
        complete = complete and bool(rep.get("scan_complete", True))
        skill_reports[kind] = {"report": rep}

    scan_doc = {
        "schema_version": 1,
        "scan_complete": complete,
        "classification": "candidates-only",
        "compatibility_verified": False,
        "candidate_identity": {"kind": "git_commit", "value": candidate_sha},
        "skills": skill_reports,
    }
    _write_out_json(ws, ".modport/out/mod-scan.json", scan_doc)
    return {
        "scan_complete": complete,
        "candidate_commit": candidate_sha,
        "finding_count": finding_count,
        "known_gap_count": gap_count,
    }


@triad_step("codemod")
def step_codemod(ctx: StepContext, *, source: Any, scan: Any, skills: Any) -> dict[str, Any]:
    del scan, skills
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_data = _unwrap_data(source)
    before_sha = ctx.base_sha or str(src_data.get("source_commit") or "0" * 40)
    resolved_doc = _read_in_json(ws, ".modport/in/resolved-skills.json")
    plat = ((resolved_doc.get("identities") or {}).get("platform")) if isinstance(resolved_doc.get("identities"), Mapping) else None

    if isinstance(plat, Mapping) and isinstance(plat.get("source"), Mapping) and isinstance(plat.get("target"), Mapping):
        src_id = VersionIdentity(
            minecraft=str(plat["source"]["minecraft"]),
            loader=str(plat["source"]["loader"]),
            loader_version=str(plat["source"]["loader_version"]),
        )
        tgt_id = VersionIdentity(
            minecraft=str(plat["target"]["minecraft"]),
            loader=str(plat["target"]["loader"]),
            loader_version=str(plat["target"]["loader_version"]),
        )
    else:
        src_id = VersionIdentity(
            minecraft=str(src_data.get("source_minecraft") or "1.20.1"),
            loader=str(src_data.get("source_loader") or "forge"),
            loader_version="47.3.0",
        )
        tgt_id = VersionIdentity(
            minecraft=str(src_data.get("target_minecraft") or "1.21.1"),
            loader=str(src_data.get("target_loader") or "neoforge"),
            loader_version="21.1.1",
        )

    from .dependency_symbols import index_frozen_dependencies

    try:
        symbols = index_frozen_dependencies(root, {})
    except Exception:
        symbols = {"scope": "empty", "artifacts": [], "diagnostics": []}
    _write_out_json(ws, ".modport/out/dependency-symbols.json", symbols)

    rules = audited_import_rules(mode="transform")
    plan = plan_codemod(ws, source_identity=src_id, target_identity=tgt_id, rules=rules)
    _write_out_json(ws, ".modport/out/codemod-plan.json", plan.to_dict())
    applied = apply_codemod(ws, plan)
    product_state = "produced" if applied.applied_changes > 0 else "empty_valid"
    report = {
        "schema_version": 1,
        "before_commit": before_sha,
        "after_commit": before_sha,
        "product_state": product_state,
        "applied_changes": applied.applied_changes,
        "changed_paths": list(applied.changed_paths),
        "acceptance_evidence": False,
    }
    _write_out_json(ws, ".modport/out/codemod.json", report)
    return {
        "product_state": product_state,
        "before_commit": before_sha,
        "after_commit": before_sha,
        "applied_changes": applied.applied_changes,
    }


@triad_step("build_prepare")
def step_build_prepare(ctx: StepContext, *, env: Any, codemod: Any) -> dict[str, Any]:
    del env, codemod
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    before_sha = ctx.base_sha or ("0" * 40)
    manifest_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    mdk_root = root / "toolchains" / "mdk"
    if not manifest_doc or not mdk_root.is_dir():
        res_doc = {
            "before_commit": before_sha,
            "after_commit": before_sha,
            "product_state": "empty_valid",
            "preparation_status": "mdk_not_materialized",
            "changed_paths": [],
            "acceptance_evidence": False,
        }
        _write_out_json(ws, ".modport/out/build-preparation-result.json", res_doc)
        return {"product_state": "empty_valid", "preparation_status": "mdk_not_materialized", "changed_paths": []}

    try:
        manifest = LockedManifest.from_mapping(manifest_doc)
        plan = draft_build_preparation(root, ws, manifest, candidate_identity=before_sha, mdk_root=mdk_root)
        if not plan.supported:
            res_doc = {
                "before_commit": before_sha,
                "after_commit": before_sha,
                "product_state": "unavailable",
                "preparation_status": "manual_merge_required",
                "diagnostics": list(plan.diagnostics),
                "changed_paths": [],
                "acceptance_evidence": False,
            }
            _write_out_json(ws, ".modport/out/build-preparation-result.json", res_doc)
            return {"product_state": "unavailable", "preparation_status": "manual_merge_required", "changed_paths": []}
        # Skip binary gradle-wrapper.jar if outside writable text build globs or keep if supported
        applied = apply_build_preparation(root, ws, manifest, plan, candidate_identity=before_sha)
        changed = list(applied.changed_paths)
        state = "produced" if changed else "empty_valid"
        res_doc = {
            "before_commit": before_sha,
            "after_commit": before_sha,
            "product_state": state,
            "preparation_status": applied.state,
            "changed_paths": changed,
            "acceptance_evidence": False,
        }
        _write_out_json(ws, ".modport/out/build-preparation-result.json", res_doc)
        return {"product_state": state, "preparation_status": applied.state, "changed_paths": changed}
    except (BuildPreparationError, ValueError, OSError) as exc:
        res_doc = {
            "before_commit": before_sha,
            "after_commit": before_sha,
            "product_state": "unavailable",
            "preparation_status": "manual_merge_required",
            "diagnostics": [str(exc)],
            "changed_paths": [],
            "acceptance_evidence": False,
        }
        _write_out_json(ws, ".modport/out/build-preparation-result.json", res_doc)
        return {"product_state": "unavailable", "preparation_status": "manual_merge_required", "changed_paths": []}


@triad_step("early_compile")
def step_early_compile(ctx: StepContext, *, build_prep: Any, codemod: Any, env: Any, base_commit: Any = None) -> dict[str, Any]:
    del build_prep, codemod, env, base_commit
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    candidate_sha = ctx.base_sha or ("0" * 40)
    manifest_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    mdk_root = root / "toolchains" / "mdk"
    log_text = ""
    process_executed = False
    compile_status = "completed"
    compile_scope = "provisional_skip"
    diag_code: str | None = None

    if manifest_doc and mdk_root.is_dir():
        try:
            manifest = LockedManifest.from_mapping(manifest_doc)
            marker = authenticate_target_config(ws, manifest, mdk_root, candidate_identity=candidate_sha)
            from . import handlers

            java_exec = handlers._locked_java_executable(root, manifest)
            if java_exec.is_file():
                prop_args = [f"-P{k}={v}" for k, v in marker.required_gradle_properties]
                argv = handlers._sandboxed_build_command(
                    root, ws, ["bash", "/workspace/gradlew", "--no-daemon", *prop_args, "compileJava"],
                    java_home=java_exec.parent.parent,
                )
                proc = handlers._exec(argv, cwd=root, log=root / "logs" / "early-compile.log", timeout=600.0, cancel_check=ctx._cancel_check)
                process_executed = True
                compile_scope = "authenticated_project_configuration"
                log_text = proc.stdout or ""
                if proc.returncode != 0:
                    compile_status = "failed"
                    diag_code = "gradle_compile_failed"
        except UnsupportedBuildLayout:
            from .source_compile_probe import compile_source_probe

            try:
                manifest = LockedManifest.from_mapping(manifest_doc)
                probe_res = compile_source_probe(root, ws, manifest, cancel_check=ctx._cancel_check)
                process_executed = bool(probe_res.get("process_executed"))
                compile_scope = str(probe_res.get("compile_scope") or "provisional_mdk_source_compile")
                compile_status = "completed" if probe_res.get("status") == "completed" else "failed"
                diag_code = probe_res.get("diagnostic_code")
                log_text = str(probe_res.get("log_text") or "")
            except Exception as exc:
                compile_scope = "provisional_unavailable"
                diag_code = type(exc).__name__
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            compile_scope = "provisional_unavailable"
            diag_code = type(exc).__name__
            log_text = str(exc)

    log_out = ws / ".modport/out/early-compile.log"
    log_out.parent.mkdir(parents=True, exist_ok=True)
    log_out.write_text(log_text or "early_compile diagnostic snapshot\n", encoding="utf-8")
    rec = {
        "schema_version": 1,
        "candidate_commit": candidate_sha,
        "status": compile_status,
        "process_executed": process_executed,
        "compile_scope": compile_scope,
        "diagnostic_code": diag_code,
        "acceptance_evidence": False,
    }
    _write_out_json(ws, ".modport/out/early-compile.json", rec)
    return {
        "compile_status": compile_status,
        "process_executed": process_executed,
        "compile_scope": compile_scope,
        "diagnostic_code": diag_code,
    }


def _collect_inventory_issues(scan: Mapping[str, Any] | None, compile_record: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _add(base_id: str, row: dict[str, Any]) -> None:
        cid = base_id.strip() or f"issue-{len(issues) + 1}"
        uid, sfx = cid, 1
        while uid in seen_ids:
            sfx += 1
            uid = f"{cid}:{sfx}"
        seen_ids.add(uid)
        row["issue_id"] = uid
        issues.append(row)

    skills_map = scan.get("skills") if isinstance(scan, Mapping) else None
    if isinstance(skills_map, Mapping):
        for kind in sorted(skills_map):
            rep = (skills_map[kind].get("report") if isinstance(skills_map[kind], Mapping) else None) or {}
            if not isinstance(rep, Mapping):
                continue
            for idx, finding in enumerate(rep.get("findings") or ()):
                if isinstance(finding, Mapping):
                    rule = str(finding.get("rule_id") or f"finding-{idx + 1}")
                    fp = str(finding.get("path") or "")
                    ln = finding.get("line")
                    loc = f"{fp}:{ln}" if fp and ln is not None else fp
                    bid = str(finding.get("issue_id") or (f"scan:{kind}:{rule}:{loc}" if loc else f"scan:{kind}:{rule}"))
                    _add(bid, {"source": f"mod_scan:{kind}", "kind": "scan_finding", "rule_id": finding.get("rule_id"), "path": finding.get("path"), "line": ln, "summary": str(finding.get("match") or finding.get("summary") or rule)[:240]})
            for idx, gap in enumerate(rep.get("known_gaps") or ()):
                if isinstance(gap, Mapping) and gap.get("applicable") is not False:
                    gid = str(gap.get("issue_id") or gap.get("id") or f"gap-{idx + 1}")
                    _add(f"gap:{kind}:{gid}", {"source": f"mod_scan:{kind}", "kind": "known_gap", "summary": str(gap.get("summary") or gid)[:240]})
                elif isinstance(gap, str) and gap.strip():
                    _add(f"gap:{kind}:gap-{idx + 1}", {"source": f"mod_scan:{kind}", "kind": "known_gap", "summary": gap.strip()[:240]})
    if isinstance(compile_record, Mapping) and compile_record.get("status") == "failed":
        diag = str(compile_record.get("diagnostic_code") or "compile_failed")
        _add(f"early_compile:{diag}", {"source": "early_compile", "kind": "compile_failure", "diagnostic_code": diag, "summary": diag})
    return issues


@triad_step("migration_inventory")
def step_migration_inventory(
    ctx: StepContext,
    *,
    early_compile: Any,
    scan: Any,
    codemod: Any,
    research: Any,
    project_init: Any,
    source: Any,
    base_commit: Any = None,
) -> dict[str, Any]:
    del early_compile, scan, codemod, research, project_init, source, base_commit
    ws = ctx.workspace
    candidate_sha = ctx.base_sha or ("0" * 40)
    scan_doc = _read_in_json(ws, ".modport/in/mod-scan.json")
    compile_doc = _read_in_json(ws, ".modport/in/early-compile.json")
    src_manifest = _read_in_json(ws, ".modport/in/source-manifest.json")
    dep_symbols = _read_in_json(ws, ".modport/in/dependency-symbols.json")

    excluded = {".git", ".gradle", ".modport", "build", "run", "runs", ".sdk-workspace-id", ".AgentAppinfo"}
    files = sorted(
        p.relative_to(ws).as_posix()
        for p in ws.rglob("*")
        if p.is_file() and not p.is_symlink() and not any(part in excluded for part in p.relative_to(ws).parts)
    )
    issues = _collect_inventory_issues(scan_doc, compile_doc)
    scan_complete = bool(scan_doc.get("scan_complete", True))
    inv_doc = {
        "schema_version": 1,
        "candidate_id": candidate_sha,
        "files": files[:5000],
        "issues": issues,
        "source_scan_complete": scan_complete,
        "source_manifest_summary": {
            "declared_mod_ids": src_manifest.get("declared_mod_ids", []),
        },
        "dependency_symbol_coverage": {
            "scope": dep_symbols.get("scope", "empty"),
            "artifacts_indexed": len(dep_symbols.get("artifacts", [])),
        },
        "product_state": "produced",
        "acceptance_evidence": False,
    }
    _write_out_json(ws, ".modport/out/migration-inventory.json", inv_doc)
    return {
        "candidate_id": candidate_sha,
        "file_count": len(files),
        "issue_count": len(issues),
        "source_scan_complete": scan_complete,
    }
