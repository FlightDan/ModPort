"""Deterministic source preparation and project topology initialization steps."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import re
from typing import Any

from dispatcher_sdk.workflows import StepContext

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
