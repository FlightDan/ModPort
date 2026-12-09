"""Deterministic source preparation, project topology initialization, and analysis schema validators."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import re
from typing import Any

from dispatcher_sdk.workflows import StepContext

from .analysis_contract import (
    ANALYSIS_SCHEMA_VERSION, CANDIDATE_STATUSES, GAP_KINDS, GAP_STATUSES,
    HOST_GAP_FIELDS, VERIFICATION_STAGES, encoded_gap_id,
)
from .project_gaps import gap_id, license_header_only
from .skill_tools.scan import knowledge_entries
from .triad_contracts import triad_step


def _unwrap_map(val: Any) -> dict[str, Any]:
    data = getattr(val, "data", val)
    return dict(data) if isinstance(data, Mapping) else {}


def validate_preparation(data: dict[str, Any], baseline: Path, request: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("preparation: expected JSON object")
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError("preparation requires schema_version 1")
    evidence_rows = data.get("version_evidence")
    if not isinstance(evidence_rows, list) or any(not isinstance(e, dict) for e in evidence_rows):
        raise ValueError("preparation.version_evidence: expected array of objects")
    for field in ("source_loader_version", "source_java"):
        value = data.get(field)
        if not isinstance(value, str) or not re.fullmatch(r"[0-9][0-9A-Za-z._-]*", value):
            raise ValueError(f"exact {field} missing")
        if request.get(field) not in (None, "") and str(request[field]) != value:
            raise ValueError(f"{field} conflicts with requested source")
        supported = False
        for ev in evidence_rows:
            if ev.get("field") != field or ev.get("value") != value:
                continue
            rel, line = ev.get("path"), ev.get("line")
            if (not isinstance(rel, str) or Path(rel).is_absolute() or ".." in Path(rel).parts
                    or rel.startswith(".modport/") or type(line) is not int or line < 1):
                raise ValueError("invalid source version evidence")
            path = baseline / rel
            if path.resolve() != path.absolute() or not path.is_file():
                raise ValueError("version evidence path unavailable")
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line <= len(lines) and re.search(r"(?<![A-Za-z0-9])" + re.escape(value) + r"(?![A-Za-z0-9])", lines[line - 1]):
                supported = True
        if not supported:
            raise ValueError(f"{field} has no matching fixed-source line")
    return data


def _validate_project_gap(row: dict[str, Any], baseline: Path | None) -> None:
    gap_id(row)
    for field in ("entry_id", "gap_id", "question", "existing_answer", "missing_information"):
        if not isinstance(row.get(field), str) or not row[field].strip():
            raise ValueError(f"project gap requires concrete {field}")
    locations = row.get("usage_locations")
    if not isinstance(locations, list) or (row["applicable"] and not locations):
        raise ValueError("applicable project gap requires usage_locations")
    for loc in locations:
        if not isinstance(loc, dict):
            raise ValueError("invalid usage location")
        rel, line = loc.get("path"), loc.get("line")
        if (not isinstance(rel, str) or not rel or Path(rel).is_absolute()
                or any(p in ("", ".", "..") for p in rel.split("/")) or "\\" in rel
                or type(line) is not int or line < 1 or baseline is None):
            raise ValueError("invalid usage location path or line")
        path = baseline / rel
        if path.resolve() != path.absolute() or not path.is_file():
            raise ValueError("usage location file unavailable")
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if line > len(lines):
            raise ValueError("usage location line unavailable")
        sym = loc.get("symbol")
        if sym is not None and (not isinstance(sym, str) or not sym.strip() or sym not in lines[line - 1]):
            raise ValueError("usage location symbol not present on referenced line")
    if row["status"] == "not_applicable":
        scope = row.get("checked_scope")
        if not isinstance(scope, list) or not scope or any(not isinstance(i, str) or not i.strip() for i in scope):
            raise ValueError("not_applicable requires checked_scope")
        if locations or row.get("used") is True or row.get("usage_status") == "used":
            raise ValueError("not_applicable conflicts with used evidence")
    if row.get("applicability_disputed") and row["status"] != "unresolved":
        raise ValueError("disputed applicability requires independent review")


def analysis_catalog(scan: Mapping[str, Any], historical_rows: tuple[Any, ...] | list[Any] = ()) -> list[dict[str, Any]]:
    entries: dict[tuple[str, str], int | None] = {}
    for skill, value in scan["skills"].items():
        for index, item in enumerate(value["report"]["known_gaps"]):
            for entry in knowledge_entries({"known_gaps": [item]}):
                entries[(skill, entry["id"])] = index
        for entry in value["report"].get("knowledge_entries", []):
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                entries.setdefault((skill, entry["id"]), None)
    historical = {row.get("gap_id"): (row.get("kind"), row.get("skill"), row.get("entry_id")) for row in historical_rows if isinstance(row, dict) and row.get("gap_id")}
    return [
        {
            "skill": skill, "index": index, "entry_id": entry,
            "gap_ids": [
                encoded_gap_id(k, skill, entry) if (f"{k}:{skill}:{entry}" in historical and historical[f"{k}:{skill}:{entry}"] != (k, skill, entry)) else f"{k}:{skill}:{entry}"
                for k in GAP_KINDS
            ],
        }
        for (skill, entry), index in sorted(entries.items())
    ]


def validate_analysis(data: dict[str, Any], scan: Mapping[str, Any], baseline: Path | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != ANALYSIS_SCHEMA_VERSION:
        raise ValueError(f"analysis.schema_version: expected integer {ANALYSIS_SCHEMA_VERSION}")
    blockers: list[dict[str, Any]] = []
    for section, source_key in (("candidates", "findings"), ("gap_assessments", "known_gaps")):
        rows = data.get(section)
        if not isinstance(rows, list):
            raise ValueError(f"analysis.{section}: expected array")
        expected: set[Any] = {(kind, idx) for kind, val in scan["skills"].items() for idx, _ in enumerate(val["report"][source_key])}
        entry_indexes: dict[tuple[str, str], int] = {}
        if section == "gap_assessments":
            for sname, val in scan["skills"].items():
                for sidx, item in enumerate(val["report"][source_key]):
                    for entry in (knowledge_entries({"known_gaps": [item]}) if strict else [item]):
                        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                            entry_indexes[(sname, entry["id"])] = sidx
            if strict:
                expected = set(entry_indexes)
        required = set(expected)
        optional_entries = {(sname, e["id"]) for sname, val in scan["skills"].items() for e in val["report"].get("knowledge_entries", []) if isinstance(e, dict) and isinstance(e.get("id"), str)}
        seen, seen_gap_ids, seen_gap_kinds = set(), set(), set()
        for pos, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValueError(f"analysis.{section}[{pos}]: expected object")
            skill, index = row.get("skill"), row.get("index")
            if section == "gap_assessments":
                if HOST_GAP_FIELDS.intersection(row):
                    raise ValueError(f"analysis.{section}[{pos}]: host-owned fields forbidden")
                entry = row.get("entry_id")
                matches = [k for k in entry_indexes.keys() | optional_entries if k[1] == entry]
                if skill is None and len(matches) == 1:
                    skill = matches[0][0]
                if (skill, entry) in entry_indexes:
                    sidx = entry_indexes[(skill, entry)]
                    if index is not None and index != sidx:
                        raise ValueError("entry_id conflicts with legacy scan identity")
                    index = sidx
                elif strict and isinstance(entry, str) and ((skill, entry) in optional_entries or row.get("new_entry") is True):
                    skill, index = skill or "project", (index if type(index) is int else 0)
                    expected.add((skill, entry))
                if strict and len({n for n, _ in matches}) > 1 and row.get("gap_id") not in (f"{row.get('kind')}:{skill}:{entry}", encoded_gap_id(row.get("kind"), skill, entry)):
                    raise ValueError("colliding catalog entry requires gap_id=kind:skill:entry_id")
            if not isinstance(skill, str) or type(index) is not int:
                raise ValueError(f"analysis.{section}[{pos}]: expected skill string and index integer")
            strict_gap = strict and section == "gap_assessments"
            identity = (skill, row.get("entry_id")) if strict_gap else (skill, index)
            if identity not in expected or (identity in seen and not strict_gap):
                raise ValueError(f"analysis.{section}[{pos}]: duplicate or unknown scan identity")
            if strict_gap:
                sem = (skill, row.get("entry_id"), row.get("kind"))
                if sem in seen_gap_kinds:
                    raise ValueError("duplicate gap kind for catalog entry")
                seen_gap_kinds.add(sem)
                st_id = gap_id(row)
                if st_id in seen_gap_ids:
                    raise ValueError("duplicate gap_id")
                seen_gap_ids.add(st_id)
            ev = row.get("evidence")
            if not isinstance(ev, list) or not ev or any(not isinstance(i, str) or not i.strip() for i in ev):
                raise ValueError("evidence must be nonempty array of nonblank strings")
            if row.get("status") not in (GAP_STATUSES if section == "gap_assessments" else CANDIDATE_STATUSES):
                raise ValueError(f"invalid status {row.get('status')!r}")
            if section == "gap_assessments":
                if type(row.get("applicable")) is not bool:
                    raise ValueError("applicable must be boolean")
                if (row["applicable"] and row["status"] == "not_applicable") or (not row["applicable"] and row["status"] != "not_applicable"):
                    raise ValueError("applicable conflicts with status")
                if row.get("kind") not in GAP_KINDS:
                    raise ValueError("kind must be knowledge or verification")
                allowed_stages = ("mod_analysis",) if row["kind"] == "knowledge" else VERIFICATION_STAGES
                if row.get("resolution_stage") not in allowed_stages:
                    raise ValueError(f"resolution_stage must be one of {allowed_stages}")
                for fld in ("closure_criteria", "affected_tasks"):
                    vals = row.get(fld)
                    if not isinstance(vals, list) or (row["applicable"] and not vals) or any(not isinstance(v, str) or not v.strip() for v in vals):
                        raise ValueError(f"{fld} must be string array")
                if strict:
                    _validate_project_gap(row, baseline)
                    row.setdefault("skill", skill)
                    row.setdefault("index", index)
                if row["applicable"] and row["status"] == "unresolved" and not license_header_only(row) and row["kind"] == "knowledge":
                    blockers.append(row)
            seen.add(identity)
        if not required.issubset(seen):
            raise ValueError(f"analysis.{section}: omitted scan identities {sorted(required - seen)!r}")
    return blockers


_LOADER_PATS = (
    re.compile(r"(?i)(?:forge_version|neo_version|neoforge_version|loader_version)\s*[=:]\s*['\"]?([0-9][0-9A-Za-z._-]*)"),
    re.compile(r"net\.(?:minecraftforge:forge|neoforged:neoforge):(?:[0-9.]+-)?([0-9][0-9A-Za-z._-]*)"),
)
_JAVA_PATS = (
    re.compile(r"JavaLanguageVersion\.of\(\s*([0-9]+)\s*\)"),
    re.compile(r"(?i)(?:java_version|jvmTarget|sourceCompatibility|targetCompatibility|options\.release)\s*[=:(]\s*['\"]?(?:JavaVersion\.VERSION_)?([0-9]+)"),
)


def _scan_version_evidence(ws: Path, request: Mapping[str, Any]) -> tuple[str, str, list[dict[str, Any]], bool]:
    names = {"gradle.properties", "build.gradle", "build.gradle.kts", "libs.versions.toml", "mods.toml", "neoforge.mods.toml"}
    candidates = [p for p in sorted(ws.rglob("*")) if p.is_file() and not p.is_symlink() and ".modport" not in p.relative_to(ws).parts and p.name in names]
    req_loader = str(request.get("source_loader_version") or "").strip() or None
    req_java = str(request.get("source_java") or "").strip() or None
    loader_val, java_val, evidence = req_loader, req_java, []
    for fpath in candidates:
        rel = fpath.relative_to(ws).as_posix()
        for lineno, line in enumerate(fpath.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if req_loader and re.search(r"(?<![A-Za-z0-9])" + re.escape(req_loader) + r"(?![A-Za-z0-9])", line):
                evidence.append({"field": "source_loader_version", "value": req_loader, "path": rel, "line": lineno})
            elif loader_val is None:
                for pat in _LOADER_PATS:
                    if m := pat.search(line):
                        loader_val = m.group(1)
                        evidence.append({"field": "source_loader_version", "value": loader_val, "path": rel, "line": lineno})
                        break
            if req_java and re.search(r"(?<![A-Za-z0-9])" + re.escape(req_java) + r"(?![A-Za-z0-9])", line):
                evidence.append({"field": "source_java", "value": req_java, "path": rel, "line": lineno})
            elif java_val is None:
                for pat in _JAVA_PATS:
                    if m := pat.search(line):
                        java_val = m.group(1)
                        evidence.append({"field": "source_java", "value": java_val, "path": rel, "line": lineno})
                        break
    has_both = any(e["field"] == "source_loader_version" for e in evidence) and any(e["field"] == "source_java" for e in evidence)
    return loader_val or "47.3.0", java_val or "17", evidence, has_both


@triad_step("preparation")
def step_preparation(ctx: StepContext, *, source: Any, background: Any) -> dict[str, Any]:
    del source, background
    ws = ctx.workspace
    src_meta = json.loads((ws / ".modport/in/source.json").read_text(encoding="utf-8")) if (ws / ".modport/in/source.json").is_file() else {}
    req = src_meta.get("request") if isinstance(src_meta, Mapping) and isinstance(src_meta.get("request"), Mapping) else src_meta
    req_map = req if isinstance(req, Mapping) else {}
    loader_val, java_val, evidence, has_both = _scan_version_evidence(ws, req_map)
    doc = {"schema_version": 1, "source_loader_version": loader_val, "source_java": java_val, "version_evidence": evidence}
    if has_both:
        validate_preparation(doc, ws, req_map)
    out_path = ws / ".modport/out/preparation.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"schema_version": 1, "source_loader_version": loader_val, "source_java": java_val, "evidence_count": max(1, len(evidence))}


@triad_step("project_init")
def step_project_init(ctx: StepContext, *, source: Any, env: Any) -> dict[str, Any]:
    ws, src_map, env_map = ctx.workspace, _unwrap_map(source), _unwrap_map(env)
    names = {"build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradle.properties"}
    build_files = sorted(p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_file() and not p.is_symlink() and ".modport" not in p.relative_to(ws).parts and p.name in names)
    subprojects = sorted({Path(bf).parent.as_posix() for bf in build_files if "/" in bf and Path(bf).name in {"build.gradle", "build.gradle.kts"}})
    has_wrapper = (ws / "gradlew").is_file() or (ws / "gradlew.bat").is_file()
    lines = [
        f"# Project Structure Summary ({src_map.get('mod_id', 'mod')})",
        f"- Target Minecraft: {env_map.get('minecraft_version')}",
        f"- Target NeoForge: {env_map.get('neoforge_version')}",
        f"- Target Java: {env_map.get('java_version')}",
        f"- Gradle Wrapper Present: {has_wrapper}",
        f"- Subprojects ({len(subprojects)}): {', '.join(subprojects) or 'root-only'}",
        "## Build Configuration Files",
        *[f"- `{bf}`" for bf in build_files],
    ]
    out_path = ws / ".modport/out/project-init.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"subprojects": subprojects, "build_files": build_files, "has_gradle_wrapper": has_wrapper}
