"""Converged deterministic @step stages: codemod_prepare and compile_inventory."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

from dispatcher_sdk.workflows import StepContext

from .analysis_stages import discover_project_topology
from .atomic_resource import atomic_publish_file
from .build_preparation import (
    BuildPreparationError,
    UnsupportedBuildLayout,
    _required_gradle_properties,
    apply_build_preparation,
    authenticate_target_config,
    draft_build_preparation,
)
from .codemod import (
    CodemodRule,
    RuleEvidence,
    VersionIdentity,
    apply_codemod,
    audited_import_rules,
    loader_transition_rules,
    plan_codemod,
)
from .mixin_target_check import LazyJarClassIndex, resolve_target_platform_jars, verify_mixin_targets
from .models import LockedManifest
from .skill_runtime import resolve_and_freeze_skills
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


def collect_mod_scan_doc(
    ctx: StepContext,
    *,
    source: Any,
    resolved_doc: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_data = _unwrap_data(source)
    candidate_sha = ctx.base_sha or str(src_data.get("source_commit") or "0" * 40)
    eff_resolved = (
        dict(resolved_doc)
        if isinstance(resolved_doc, Mapping)
        else (_read_in_json(ws, ".modport/out/resolved-skills.json") or _read_in_json(ws, ".modport/in/resolved-skills.json"))
    )
    refs = eff_resolved.get("skill_references") if isinstance(eff_resolved.get("skill_references"), Mapping) else {}
    identities = eff_resolved.get("identities") if isinstance(eff_resolved.get("identities"), Mapping) else {}
    missing_from_resolved = [str(k) for k in (eff_resolved.get("missing_kinds") or ()) if str(k) in ("platform", "java")]
    declared_kinds = [
        kind for kind in ("platform", "java")
        if (isinstance(identities, Mapping) and kind in identities)
        or (isinstance(refs, Mapping) and kind in refs)
        or kind in missing_from_resolved
    ]
    if "missing_kinds" in eff_resolved or not declared_kinds:
        kinds_to_check: tuple[str, ...] = ("platform", "java")
    else:
        kinds_to_check = tuple(declared_kinds)

    skill_reports: dict[str, Any] = {}
    missing_skill_kinds: list[str] = []
    complete = True
    finding_count = 0
    gap_count = 0
    for kind in kinds_to_check:
        ref = refs.get(kind) if isinstance(refs, Mapping) else None
        rules_rel = ref.get("path") if isinstance(ref, Mapping) else None
        rules_path = (root / str(rules_rel) / "rules.json") if isinstance(rules_rel, str) else None
        if rules_path is not None and rules_path.is_file() and TRUSTED_SCANNER.is_file():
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
            reason = "exact_versions_unavailable" if eff_resolved.get("exact_versions") is False else "skill_rules_unavailable"
            rep = {
                "scan_complete": False,
                "missing_rules": True,
                "reason": reason,
                "findings": [],
                "known_gaps": [],
            }
            missing_skill_kinds.append(kind)
            complete = False
        findings = rep.get("findings") if isinstance(rep.get("findings"), list) else []
        gaps = rep.get("known_gaps") if isinstance(rep.get("known_gaps"), list) else []
        finding_count += len(findings)
        gap_count += len(gaps)
        complete = complete and bool(rep.get("scan_complete", True))
        skill_reports[kind] = {"report": rep}

    scan_doc = {
        "schema_version": 1,
        "scan_complete": complete,
        "missing_skill_kinds": missing_skill_kinds,
        "classification": "candidates-only",
        "compatibility_verified": False,
        "candidate_identity": {"kind": "git_commit", "value": candidate_sha},
        "skills": skill_reports,
    }
    summary = {
        "scan_complete": complete,
        "missing_skill_kinds": missing_skill_kinds,
        "candidate_commit": candidate_sha,
        "finding_count": finding_count,
        "known_gap_count": gap_count,
    }
    return scan_doc, summary


def run_mod_scan(
    ctx: StepContext,
    *,
    source: Any,
    resolved_doc: Mapping[str, Any] | None = None,
    write_output: bool = True,
) -> dict[str, Any]:
    scan_doc, summary = collect_mod_scan_doc(ctx, source=source, resolved_doc=resolved_doc)
    if write_output:
        _write_out_json(ctx.workspace, ".modport/out/mod-scan.json", scan_doc)
    return summary


def build_deterministic_hints_doc(
    *,
    workflow_mode: str,
    candidate_sha: str,
    resolved_doc: Mapping[str, Any] | None,
    scan_doc: Mapping[str, Any] | None,
    mixin_doc: Mapping[str, Any] | None,
    wiki_pitfalls: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble bounded, read-only deterministic scan & @Mixin target hints for architect/coder."""
    scan_map = dict(scan_doc) if isinstance(scan_doc, Mapping) else {}
    resolved_map = dict(resolved_doc) if isinstance(resolved_doc, Mapping) else {}
    mixin_map = dict(mixin_doc) if isinstance(mixin_doc, Mapping) else {}
    skills_map = scan_map.get("skills") if isinstance(scan_map.get("skills"), Mapping) else {}

    scan_findings: list[dict[str, Any]] = []
    manual_checks: list[dict[str, Any]] = []
    known_gaps: list[dict[str, Any]] = []
    for kind in sorted(skills_map):
        rep = (skills_map[kind].get("report") if isinstance(skills_map[kind], Mapping) else None) or {}
        if not isinstance(rep, Mapping):
            continue
        rules_by_id = {
            str(r.get("id")): r
            for r in (rep.get("rules") or ())
            if isinstance(r, Mapping) and r.get("id")
        }
        for finding in rep.get("findings") or ():
            if not isinstance(finding, Mapping):
                continue
            rid = str(finding.get("rule_id") or "")
            rule_obj = rules_by_id.get(rid, {})
            scan_findings.append({
                "kind": kind,
                "rule_id": rid,
                "path": str(finding.get("path") or ""),
                "line": finding.get("line"),
                "match": str(finding.get("match") or "")[:240],
                "rule_summary": str(rule_obj.get("summary") or "")[:240],
                "recommendation": str(rule_obj.get("recommendation") or "")[:360],
            })
        for chk in rep.get("manual_checks") or ():
            if isinstance(chk, Mapping) and len(manual_checks) < 50:
                manual_checks.append({
                    "kind": kind,
                    "id": str(chk.get("id") or ""),
                    "summary": str(chk.get("summary") or "")[:240],
                    "recommendation": str(chk.get("recommendation") or "")[:360],
                })
        for gap in rep.get("known_gaps") or ():
            if len(known_gaps) >= 50:
                break
            if isinstance(gap, Mapping) and gap.get("applicable") is not False:
                known_gaps.append({
                    "kind": kind,
                    "id": str(gap.get("id") or gap.get("issue_id") or ""),
                    "summary": str(gap.get("summary") or "")[:240],
                })
            elif isinstance(gap, str) and gap.strip():
                known_gaps.append({"kind": kind, "id": "", "summary": gap.strip()[:240]})

    scan_truncated = len(scan_findings) > 250
    bounded_findings = scan_findings[:250]
    missing_kinds = list(scan_map.get("missing_skill_kinds") or ())
    if not missing_kinds and isinstance(resolved_map.get("missing_kinds"), list):
        missing_kinds = [str(k) for k in resolved_map["missing_kinds"]]

    out_doc: dict[str, Any] = {
        "schema_version": 1,
        "workflow_mode": workflow_mode,
        "candidate_commit": candidate_sha,
        "scan_complete": bool(scan_map.get("scan_complete", False)),
        "missing_skill_kinds": missing_kinds,
        "scan_finding_count": len(scan_findings),
        "scan_findings": bounded_findings,
        "scan_findings_truncated": scan_truncated,
        "manual_checks": manual_checks,
        "known_gaps": known_gaps,
        "mixin_target_check": mixin_map,
        "acceptance_evidence": False,
    }
    if wiki_pitfalls:
        out_doc["wiki_pitfalls"] = [dict(item) for item in list(wiki_pitfalls)[:16]]
    return out_doc


def _target_jar_accepts_import(index: LazyJarClassIndex, dotted_class: str, target_loader: str) -> bool:
    """Return False ONLY when target platform/loader JARs cover the namespace and the class is missing."""
    internal = dotted_class.strip().replace(".", "/")
    if not internal:
        return False
    if index.has_class(internal):
        return True
    parts = internal.split("/")
    for split_idx in range(len(parts) - 1, 0, -1):
        cand = "/".join(parts[:split_idx]) + "/" + "$".join(parts[split_idx:])
        if index.has_class(cand):
            return True
    if index.covers_platform_class(internal, target_loader=target_loader):
        return False
    return True


def _prepare_and_load_wiki_codemod_rules(
    root: Path,
    ws: Path,
    *,
    src_id: VersionIdentity,
    tgt_id: VersionIdentity,
    resolved_doc: Mapping[str, Any],
    src_data: Mapping[str, Any],
) -> tuple[list[CodemodRule], list[dict[str, str]]]:
    """Prepare local-cache Wiki references and convert target-JAR-verified Track-1 rules into CodemodRules."""
    from .wiki_knowledge import REPOSITORY_URL, load_run_wiki_codemod_rules, prepare_references

    req_doc: dict[str, Any] = {}
    for candidate_p in (root / "run.json", root / "request.json", ws / ".modport/in/source.json"):
        if candidate_p.is_file() and not candidate_p.is_symlink():
            try:
                loaded = json.loads(candidate_p.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping):
                    inner = loaded.get("request") if isinstance(loaded.get("request"), Mapping) else loaded
                    req_doc = {**dict(inner), **req_doc}
            except (OSError, ValueError):
                continue
    req_doc = {**dict(src_data), **req_doc}
    if req_doc.get("wiki_enabled") is False:
        return [], []

    identities: dict[str, Any] = {}
    raw_ids = resolved_doc.get("identities") if isinstance(resolved_doc.get("identities"), Mapping) else {}
    if isinstance(raw_ids.get("platform"), Mapping):
        identities["platform"] = dict(raw_ids["platform"])
    else:
        identities["platform"] = {
            "source": src_id.to_dict(),
            "target": tgt_id.to_dict(),
        }
    if isinstance(raw_ids.get("java"), Mapping):
        identities["java"] = dict(raw_ids["java"])

    if root.is_dir() and not root.is_symlink():
        try:
            prepare_references(
                root,
                identities,
                revision=req_doc.get("wiki_revision"),
                enabled=True,
                offline=True,
            )
        except Exception:
            return [], []

    raw_wiki_rules = load_run_wiki_codemod_rules(root, kind="platform")
    if not raw_wiki_rules:
        return [], []

    manifest_doc = _read_in_json(ws, ".modport/in/locked-manifest.json") or _read_in_json(root, "artifacts/locked-manifest.json")
    resolved_jars: list[Path] = []
    if root.is_dir() and any(r.get("kind") == "java_import" for r in raw_wiki_rules):
        try:
            jar_info = resolve_target_platform_jars(root, ws, manifest_doc or None, req_doc)
            resolved_jars = list(jar_info.get("all_jars") or [])
        except Exception:
            resolved_jars = []

    accepted: list[CodemodRule] = []
    skipped: list[dict[str, str]] = []
    ev = (
        RuleEvidence(
            source=REPOSITORY_URL,
            locator="codemod-rules.json",
            supports="Community Wiki pre-agent mechanical migration rule",
        ),
    )

    if resolved_jars:
        with LazyJarClassIndex(resolved_jars) as jar_index:
            has_entries = bool(jar_index.entry_by_internal)
            for idx, item in enumerate(raw_wiki_rules):
                rkind = item["kind"]
                s_val = item["source_value"]
                t_val = item["target_value"]
                if rkind == "java_import" and has_entries and not _target_jar_accepts_import(jar_index, t_val, tgt_id.loader):
                    skipped.append({
                        "id": str(item.get("id") or f"wiki-{idx + 1}"),
                        "source_value": s_val,
                        "target_value": t_val,
                        "reason": "target_class_missing_in_locked_jars",
                    })
                    continue
                try:
                    accepted.append(
                        CodemodRule(
                            rule_id=f"wiki-{item.get('id') or (idx + 1)}",
                            kind=rkind,
                            source_identity=src_id,
                            target_identity=tgt_id,
                            source_value=s_val,
                            target_value=t_val,
                            evidence=ev,
                            mode="transform",
                            files=tuple(item.get("files") or ()),
                            object_path=tuple(item.get("object_path") or ()),
                        )
                    )
                except ValueError as exc:
                    skipped.append({
                        "id": str(item.get("id") or f"wiki-{idx + 1}"),
                        "source_value": s_val,
                        "target_value": t_val,
                        "reason": str(exc)[:160],
                    })
    else:
        for idx, item in enumerate(raw_wiki_rules):
            try:
                accepted.append(
                    CodemodRule(
                        rule_id=f"wiki-{item.get('id') or (idx + 1)}",
                        kind=item["kind"],
                        source_identity=src_id,
                        target_identity=tgt_id,
                        source_value=item["source_value"],
                        target_value=item["target_value"],
                        evidence=ev,
                        mode="transform",
                        files=tuple(item.get("files") or ()),
                        object_path=tuple(item.get("object_path") or ()),
                    )
                )
            except ValueError as exc:
                skipped.append({
                    "id": str(item.get("id") or f"wiki-{idx + 1}"),
                    "source_value": item["source_value"],
                    "target_value": item["target_value"],
                    "reason": str(exc)[:160],
                })
    return accepted, skipped


def run_deterministic_codemod(
    ctx: StepContext,
    *,
    source: Any,
    resolved_doc: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_data = _unwrap_data(source)
    before_sha = ctx.base_sha or str(src_data.get("source_commit") or "0" * 40)
    eff_resolved = (
        dict(resolved_doc)
        if isinstance(resolved_doc, Mapping)
        else (_read_in_json(ws, ".modport/out/resolved-skills.json") or _read_in_json(ws, ".modport/in/resolved-skills.json"))
    )
    plat = ((eff_resolved.get("identities") or {}).get("platform")) if isinstance(eff_resolved.get("identities"), Mapping) else None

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
        src_loader = str(src_data.get("source_loader") or "forge")
        src_id = VersionIdentity(
            minecraft=str(src_data.get("source_minecraft") or "1.20.1"),
            loader=src_loader,
            loader_version=str(src_data.get("source_loader_version") or ("0.15.11" if src_loader == "fabric" else "47.3.0")),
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

    base_rules = list(loader_transition_rules(src_id, tgt_id, mode="transform", workspace=ws) or audited_import_rules(mode="transform"))
    wiki_rules, skipped_wiki_rules = _prepare_and_load_wiki_codemod_rules(
        root,
        ws,
        src_id=src_id,
        tgt_id=tgt_id,
        resolved_doc=eff_resolved,
        src_data=src_data,
    )
    existing_sources = {(r.kind, r.source_value) for r in base_rules}
    merged_wiki_count = 0
    for w_rule in wiki_rules:
        if (w_rule.kind, w_rule.source_value) not in existing_sources:
            existing_sources.add((w_rule.kind, w_rule.source_value))
            base_rules.append(w_rule)
            merged_wiki_count += 1
    rules = tuple(base_rules)
    plan = plan_codemod(ws, source_identity=src_id, target_identity=tgt_id, rules=rules)
    _write_out_json(ws, ".modport/out/codemod-plan.json", plan.to_dict())
    applied = apply_codemod(ws, plan)
    product_state = "produced" if applied.applied_changes > 0 else "empty_valid"
    report: dict[str, Any] = {
        "schema_version": 1,
        "before_commit": before_sha,
        "after_commit": before_sha,
        "product_state": product_state,
        "applied_changes": applied.applied_changes,
        "changed_paths": list(applied.changed_paths),
        "wiki_codemod_rules_loaded": merged_wiki_count,
        "acceptance_evidence": False,
    }
    if skipped_wiki_rules:
        report["wiki_codemod_skipped_rules"] = skipped_wiki_rules
    _write_out_json(ws, ".modport/out/codemod.json", report)
    return {
        "product_state": product_state,
        "before_commit": before_sha,
        "after_commit": before_sha,
        "applied_changes": applied.applied_changes,
    }


def _sync_mdk_wrapper_files(mdk_root: Path, ws: Path) -> list[str]:
    """Copy locked Gradle wrapper files into ws when handing heterogeneous builds off to architect."""
    synced: list[str] = []
    for rel, mode in (
        ("gradle/wrapper/gradle-wrapper.jar", 0o644),
        ("gradle/wrapper/gradle-wrapper.properties", 0o644),
        ("gradlew", 0o755),
        ("gradlew.bat", 0o644),
    ):
        src = mdk_root / rel
        if not src.is_file() or src.is_symlink():
            continue
        dst = ws / rel
        if dst.is_symlink():
            continue
        if dst.is_file() and dst.read_bytes() == src.read_bytes():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        dst.chmod(mode)
        synced.append(rel)
    return synced


def run_build_prepare(ctx: StepContext) -> dict[str, Any]:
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
            synced_wrappers = _sync_mdk_wrapper_files(mdk_root, ws)
            res_doc = {
                "before_commit": before_sha,
                "after_commit": before_sha,
                "product_state": "unavailable",
                "preparation_status": "manual_merge_required",
                "diagnostics": list(plan.diagnostics),
                "changed_paths": synced_wrappers,
                "wrapper_synced_paths": synced_wrappers,
                "acceptance_evidence": False,
            }
            _write_out_json(ws, ".modport/out/build-preparation-result.json", res_doc)
            return {"product_state": "unavailable", "preparation_status": "manual_merge_required", "changed_paths": synced_wrappers}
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


@triad_step("codemod_prepare")
def step_codemod_prepare(ctx: StepContext, *, source: Any, env: Any) -> dict[str, Any]:
    """Converged deterministic bootstrap: skill resolution, mod scan, AST/JSON codemod, @Mixin check, topology, and MDK prep."""
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    skills_res = resolve_and_freeze_skills(ctx, source=source, env=env)
    resolved_doc = _read_in_json(ws, ".modport/out/resolved-skills.json")
    scan_res = run_mod_scan(ctx, source=source, resolved_doc=resolved_doc)
    codemod_res = run_deterministic_codemod(ctx, source=source, resolved_doc=resolved_doc)
    prep_res = run_build_prepare(ctx)
    topo_res = discover_project_topology(ws, source=source, env=env)
    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    src_doc = _read_in_json(ws, ".modport/in/source.json")
    req_doc = src_doc.get("request") if isinstance(src_doc.get("request"), Mapping) else src_doc
    mixin_doc = verify_mixin_targets(
        ws,
        run_root=root,
        manifest=locked_doc or None,
        request=req_doc if isinstance(req_doc, Mapping) else None,
    )
    _write_out_json(ws, ".modport/out/mixin-target-check.json", mixin_doc)
    scan_doc = _read_in_json(ws, ".modport/out/mod-scan.json")
    candidate_sha = ctx.base_sha or str(_unwrap_data(source).get("source_commit") or ("0" * 40))
    wiki_pitfalls: list[dict[str, Any]] = []
    if root.is_dir() and not root.is_symlink():
        try:
            from .graph_rag import match_wiki_pitfalls_for_unit, run_graph_path, sync_run_graph

            sync_run_graph(root, workspace=ws)
            wiki_pitfalls = match_wiki_pitfalls_for_unit(
                run_graph_path(root),
                workspace=ws,
                owned_paths=["**"],
                limit=12,
            )
        except Exception:
            wiki_pitfalls = []
    hints_doc = build_deterministic_hints_doc(
        workflow_mode=str((req_doc or {}).get("workflow_mode") or "migration") if isinstance(req_doc, Mapping) else "migration",
        candidate_sha=candidate_sha,
        resolved_doc=resolved_doc,
        scan_doc=scan_doc,
        mixin_doc=mixin_doc,
        wiki_pitfalls=wiki_pitfalls,
    )
    _write_out_json(ws, ".modport/out/deterministic-hints.json", hints_doc)
    if root.is_dir():
        atomic_publish_file(
            root / "artifacts" / "deterministic-hints.json",
            json.dumps(hints_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        )
    return {
        "applied_changes": int(codemod_res["applied_changes"]),
        "finding_count": int(scan_res["finding_count"]),
        "preparation_status": str(prep_res["preparation_status"]),
        "resolved_kinds": list(skills_res["resolved_kinds"]),
        "has_gradle_wrapper": bool(topo_res["has_gradle_wrapper"]),
        "scan_complete": bool(scan_res["scan_complete"]),
        "missing_skill_kinds": list(scan_res["missing_skill_kinds"]),
        "mixin_check_complete": bool(mixin_doc.get("mixin_check_complete", False)),
        "mixin_checked_count": int(mixin_doc.get("checked_mixins") or 0),
        "mixin_mismatch_count": int(mixin_doc.get("mismatch_count") or 0),
    }


def run_early_compile(ctx: StepContext, *, build_prep: Any = None) -> dict[str, Any]:
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    candidate_sha = ctx.base_sha or ("0" * 40)
    manifest_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    prep_doc = _read_in_json(ws, ".modport/in/build-preparation-result.json") or _read_in_json(ws, ".modport/out/build-preparation-result.json")
    bp_map = _unwrap_data(build_prep)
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
                    root, ws, ["bash", "/workspace/gradlew", "--no-daemon", *prop_args, "compileJava", "-x", "check", "-x", "test", "-x", "runGameTestServer"],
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
            eff_prep_state = str(prep_doc.get("product_state") or bp_map.get("product_state") or "")
            eff_prep_status = str(prep_doc.get("preparation_status") or bp_map.get("preparation_status") or "")
            agent_prepared = (
                (ws / "gradlew").is_file()
                and eff_prep_state in {"produced", "empty_valid"}
                and eff_prep_status not in {"", "manual_merge_required", "mdk_not_materialized"}
            )
            if agent_prepared:
                try:
                    manifest = LockedManifest.from_mapping(manifest_doc)
                    from . import handlers

                    java_exec = handlers._locked_java_executable(root, manifest)
                    if java_exec.is_file():
                        prop_args = [f"-P{k}={v}" for k, v in _required_gradle_properties(manifest)]
                        argv = handlers._sandboxed_build_command(
                            root, ws, ["bash", "/workspace/gradlew", "--no-daemon", *prop_args, "compileJava", "-x", "check", "-x", "test", "-x", "runGameTestServer"],
                            java_home=java_exec.parent.parent,
                        )
                        proc = handlers._exec(argv, cwd=root, log=root / "logs" / "early-compile.log", timeout=600.0, cancel_check=ctx._cancel_check)
                        process_executed = True
                        compile_scope = "agent_prepared_project_configuration"
                        log_text = proc.stdout or ""
                        if proc.returncode != 0:
                            compile_status = "failed"
                            diag_code = "gradle_compile_failed"
                except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    compile_status = "failed"
                    compile_scope = "agent_prepared_unavailable"
                    diag_code = type(exc).__name__
                    log_text = str(exc)
            if not process_executed and compile_scope == "provisional_skip":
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
                    compile_status = "failed"
                    compile_scope = "provisional_unavailable"
                    diag_code = type(exc).__name__
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            compile_status = "failed"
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


_JAVAC_ERR_RE = re.compile(r"^[ \t]*(?:/workspace/)?([A-Za-z0-9_./-]+\.(?:java|kt)):(\d+):\s*error:\s*([^\r\n]+)", re.MULTILINE)
_KOTLINC_ERR_RE = re.compile(r"^[ \t]*e:\s*file://(?:/workspace/)?([A-Za-z0-9_./-]+\.kt):(\d+):\d+\s+([^\r\n]+)", re.MULTILINE)


def _extract_compiler_errors(log_text: str, *, limit: int = 200) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    if not log_text:
        return rows
    for pat in (_JAVAC_ERR_RE, _KOTLINC_ERR_RE):
        for m in pat.finditer(log_text):
            rel = m.group(1).lstrip("/")
            line = int(m.group(2))
            msg = m.group(3).strip()[:240]
            key = (rel, line, msg)
            if key in seen:
                continue
            seen.add(key)
            rows.append({"path": rel, "line": line, "summary": msg})
            if len(rows) >= limit:
                return rows
    return rows


def _collect_inventory_issues(
    scan: Mapping[str, Any] | None,
    compile_record: Mapping[str, Any] | None,
    compile_log_text: str = "",
    mixin_check: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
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
            rules_by_id = {
                str(r.get("id")): r
                for r in (rep.get("rules") or ())
                if isinstance(r, Mapping) and r.get("id")
            }
            if rep.get("missing_rules"):
                _add(
                    f"scan:{kind}:missing_rules",
                    {
                        "source": f"mod_scan:{kind}",
                        "kind": "scan_incomplete",
                        "reason": str(rep.get("reason") or "skill_rules_unavailable"),
                        "summary": f"No approved {kind} migration skill rules matched the locked version pair; rule-based scan did not cover {kind}.",
                    },
                )
            for idx, finding in enumerate(rep.get("findings") or ()):
                if isinstance(finding, Mapping):
                    rule = str(finding.get("rule_id") or f"finding-{idx + 1}")
                    rule_obj = rules_by_id.get(rule, {})
                    fp = str(finding.get("path") or "")
                    ln = finding.get("line")
                    loc = f"{fp}:{ln}" if fp and ln is not None else fp
                    bid = str(finding.get("issue_id") or (f"scan:{kind}:{rule}:{loc}" if loc else f"scan:{kind}:{rule}"))
                    summary_txt = str(rule_obj.get("summary") or finding.get("match") or finding.get("summary") or rule)[:240]
                    issue_row: dict[str, Any] = {
                        "source": f"mod_scan:{kind}",
                        "kind": "scan_finding",
                        "rule_id": finding.get("rule_id"),
                        "path": finding.get("path"),
                        "line": ln,
                        "match": str(finding.get("match") or "")[:240],
                        "summary": summary_txt,
                    }
                    rec_txt = str(rule_obj.get("recommendation") or "").strip()
                    if rec_txt:
                        issue_row["recommendation"] = rec_txt[:360]
                    _add(bid, issue_row)
            for idx, gap in enumerate(rep.get("known_gaps") or ()):
                if isinstance(gap, Mapping) and gap.get("applicable") is not False:
                    gid = str(gap.get("issue_id") or gap.get("id") or f"gap-{idx + 1}")
                    _add(f"gap:{kind}:{gid}", {"source": f"mod_scan:{kind}", "kind": "known_gap", "summary": str(gap.get("summary") or gid)[:240]})
                elif isinstance(gap, str) and gap.strip():
                    _add(f"gap:{kind}:gap-{idx + 1}", {"source": f"mod_scan:{kind}", "kind": "known_gap", "summary": gap.strip()[:240]})
    if isinstance(mixin_check, Mapping):
        for mm in mixin_check.get("mismatches") or ():
            if not isinstance(mm, Mapping):
                continue
            mkind = str(mm.get("mismatch_kind") or "mismatch")
            mpath = str(mm.get("path") or "")
            mline = mm.get("line")
            _add(
                f"mixin:{mkind}:{mpath}:{mline or 0}",
                {
                    "source": "mixin_target_check",
                    "kind": "mixin_target_mismatch",
                    "mismatch_kind": mkind,
                    "path": mpath,
                    "line": mline,
                    "target_class": mm.get("target_class"),
                    "summary": str(mm.get("summary") or mkind)[:300],
                    "recommendation": str(mm.get("recommendation") or "")[:360],
                },
            )
    compiler_errors = _extract_compiler_errors(compile_log_text)
    for err in compiler_errors:
        _add(
            f"early_compile:compiler_error:{err['path']}:{err['line']}",
            {
                "source": "early_compile",
                "kind": "compiler_error",
                "path": err["path"],
                "line": err["line"],
                "summary": err["summary"],
            },
        )
    if isinstance(compile_record, Mapping) and compile_record.get("status") == "failed":
        diag = str(compile_record.get("diagnostic_code") or "compile_failed")
        _add(f"early_compile:{diag}", {"source": "early_compile", "kind": "compile_failure", "diagnostic_code": diag, "summary": diag})
    return issues


def build_migration_inventory(
    ctx: StepContext,
    *,
    compile_doc: Mapping[str, Any] | None = None,
    compile_log_text: str | None = None,
    mixin_check: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    ws = ctx.workspace
    candidate_sha = ctx.base_sha or ("0" * 40)
    scan_doc = _read_in_json(ws, ".modport/in/mod-scan.json") or _read_in_json(ws, ".modport/out/mod-scan.json")
    eff_compile = (
        dict(compile_doc)
        if isinstance(compile_doc, Mapping)
        else (_read_in_json(ws, ".modport/out/early-compile.json") or _read_in_json(ws, ".modport/in/early-compile.json"))
    )
    if compile_log_text is None:
        log_p = ws / ".modport/out/early-compile.log"
        if not log_p.is_file():
            log_p = ws / ".modport/in/early-compile.log"
        eff_log_text = log_p.read_text(encoding="utf-8", errors="replace") if log_p.is_file() else ""
    else:
        eff_log_text = compile_log_text
    src_manifest = _read_in_json(ws, ".modport/in/source-manifest.json")
    dep_symbols = _read_in_json(ws, ".modport/in/dependency-symbols.json") or _read_in_json(ws, ".modport/out/dependency-symbols.json")
    in_hints = _read_in_json(ws, ".modport/in/deterministic-hints.json")
    eff_mixin = (
        dict(mixin_check)
        if isinstance(mixin_check, Mapping)
        else (
            _read_in_json(ws, ".modport/out/mixin-target-check.json")
            or _read_in_json(ws, ".modport/in/mixin-target-check.json")
            or (dict(in_hints["mixin_target_check"]) if isinstance(in_hints.get("mixin_target_check"), Mapping) else {})
        )
    )

    excluded = {".git", ".gradle", ".modport", "build", "run", "runs", ".sdk-workspace-id", ".AgentAppinfo"}
    files = sorted(
        p.relative_to(ws).as_posix()
        for p in ws.rglob("*")
        if p.is_file() and not p.is_symlink() and not any(part in excluded for part in p.relative_to(ws).parts)
    )
    issues = _collect_inventory_issues(scan_doc, eff_compile, eff_log_text, mixin_check=eff_mixin)
    scan_complete = bool(scan_doc.get("scan_complete", True))
    if isinstance(scan_doc.get("skills"), Mapping) and scan_doc["skills"]:
        missing_skill_kinds = [
            k for k, v in sorted(scan_doc["skills"].items())
            if isinstance(v, Mapping) and isinstance(v.get("report"), Mapping) and v["report"].get("missing_rules")
        ]
    else:
        missing_skill_kinds = list(scan_doc.get("missing_skill_kinds") or ())
    mixin_summary = {
        "complete": bool(eff_mixin.get("mixin_check_complete", True)),
        "checked_mixins": int(eff_mixin.get("checked_mixins") or 0),
        "mismatch_count": int(eff_mixin.get("mismatch_count") or 0),
        "reason": eff_mixin.get("reason"),
    }
    inv_doc = {
        "schema_version": 1,
        "candidate_id": candidate_sha,
        "files": files[:5000],
        "issues": issues,
        "source_scan_complete": scan_complete,
        "missing_skill_kinds": missing_skill_kinds,
        "mixin_target_check_summary": mixin_summary,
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
        "missing_skill_kinds": missing_skill_kinds,
        "mixin_check_complete": mixin_summary["complete"],
        "mixin_checked_count": mixin_summary["checked_mixins"],
        "mixin_mismatch_count": mixin_summary["mismatch_count"],
    }


@triad_step("compile_inventory")
def step_compile_inventory(
    ctx: StepContext,
    *,
    arch_env: Any = None,
    codemod: Any = None,
    env: Any = None,
    source: Any = None,
    base_commit: Any = None,
) -> dict[str, Any]:
    """Run early compile against architect-prepared build and emit attributed migration-inventory.json."""
    del codemod, env, source, base_commit
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    early_res = run_early_compile(ctx, build_prep=arch_env)
    compile_doc = _read_in_json(ws, ".modport/out/early-compile.json")
    compile_log_p = ws / ".modport/out/early-compile.log"
    log_txt = compile_log_p.read_text(encoding="utf-8", errors="replace") if compile_log_p.is_file() else ""
    locked_doc = _read_in_json(ws, ".modport/in/locked-manifest.json")
    in_hints = _read_in_json(ws, ".modport/in/deterministic-hints.json")
    fresh_mixin = verify_mixin_targets(ws, run_root=root, manifest=locked_doc or None)
    if (
        fresh_mixin.get("reason") == "target_jars_unavailable"
        and isinstance(in_hints.get("mixin_target_check"), Mapping)
        and in_hints["mixin_target_check"].get("mixin_check_complete")
    ):
        eff_mixin: Mapping[str, Any] | None = in_hints["mixin_target_check"]
    elif fresh_mixin.get("reason") == "target_jars_unavailable" and not in_hints and not locked_doc:
        eff_mixin = None
    else:
        eff_mixin = fresh_mixin
    if eff_mixin is not None and root.is_dir():
        scan_doc = _read_in_json(ws, ".modport/in/mod-scan.json")
        if scan_doc or in_hints:
            refreshed_hints = build_deterministic_hints_doc(
                workflow_mode=str(in_hints.get("workflow_mode") or "migration"),
                candidate_sha=ctx.base_sha or ("0" * 40),
                resolved_doc=None,
                scan_doc=scan_doc,
                mixin_doc=eff_mixin,
            )
            if not scan_doc and isinstance(in_hints.get("scan_findings"), list):
                refreshed_hints["scan_complete"] = bool(in_hints.get("scan_complete", False))
                refreshed_hints["missing_skill_kinds"] = list(in_hints.get("missing_skill_kinds") or ())
                refreshed_hints["scan_findings"] = list(in_hints.get("scan_findings") or ())
                refreshed_hints["scan_finding_count"] = int(in_hints.get("scan_finding_count") or len(refreshed_hints["scan_findings"]))
            atomic_publish_file(
                root / "artifacts" / "deterministic-hints.json",
                json.dumps(refreshed_hints, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            )
    inv_res = build_migration_inventory(ctx, compile_doc=compile_doc, compile_log_text=log_txt, mixin_check=eff_mixin)
    return {
        **inv_res,
        "compile_status": str(early_res["compile_status"]),
    }
