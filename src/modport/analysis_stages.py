"""Deterministic source version-evidence detection and project topology helpers."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import re
from typing import Any

from .platform_matrix import infer_java_for_minecraft, normalize_java_major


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
            if line <= len(lines):
                line_text = lines[line - 1]
                tokens = [value]
                if field == "source_java" and value == "8":
                    tokens.extend(["1.8", "1_8"])
                if any(re.search(r"(?<![A-Za-z0-9])" + re.escape(tok) + r"(?![A-Za-z0-9])", line_text) for tok in tokens):
                    supported = True
        if not supported:
            raise ValueError(f"{field} has no matching fixed-source line")
    return data


_LOADER_PATS = (
    re.compile(r"(?i)(?:forge_version|neo_version|neoforge_version|fabric_loader_version|quilt_loader_version|loader_version)\s*[=:]\s*['\"]?([0-9][0-9A-Za-z._-]*)"),
    re.compile(r"net\.(?:minecraftforge:forge|neoforged:neoforge|fabricmc:fabric-loader):(?:[0-9.]+-)?([0-9][0-9A-Za-z._-]*)"),
    re.compile(r"org\.quiltmc:quilt-loader:([0-9][0-9A-Za-z._-]*)"),
    re.compile(r'"(?:fabricloader|quilt_loader)"\s*:\s*"(?:>=|~|\^|=)?\s*([0-9][0-9A-Za-z._-]*)"'),
)
_JAVA_PATS = (
    re.compile(r"JavaLanguageVersion\.of\(\s*([0-9._]+)\s*\)"),
    re.compile(r"jvmToolchain\(\s*([0-9._]+)\s*\)"),
    re.compile(r"(?i)(?:java_version|jvmTarget|sourceCompatibility|targetCompatibility|options\.release(?:\.set)?)\s*[=:(]\s*['\"]?(?:JavaVersion\.VERSION_|JvmTarget\.JVM_)?([0-9._]+)"),
    re.compile(r'"java"\s*:\s*"(?:>=|~|\^|=)?\s*([0-9._]+)"'),
)


def _scan_version_evidence(ws: Path, request: Mapping[str, Any]) -> tuple[str, str, list[dict[str, Any]], bool]:
    from .platform_files import win_long_path

    ws_lp = win_long_path(ws)
    names = {"gradle.properties", "build.gradle", "build.gradle.kts", "libs.versions.toml", "mods.toml", "neoforge.mods.toml", "fabric.mod.json", "quilt.mod.json"}
    candidates = [p for p in sorted(ws_lp.rglob("*")) if p.is_file() and not p.is_symlink() and ".modport" not in p.relative_to(ws_lp).parts and p.name in names]
    req_loader = str(request.get("source_loader_version") or "").strip() or None
    req_java = normalize_java_major(request.get("source_java")) if request.get("source_java") not in (None, "") else None
    loader_val, java_val, evidence = req_loader, req_java, []
    for fpath in candidates:
        rel = fpath.relative_to(ws_lp).as_posix()
        for lineno, line in enumerate(fpath.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if req_loader and re.search(r"(?<![A-Za-z0-9])" + re.escape(req_loader) + r"(?![A-Za-z0-9])", line):
                evidence.append({"field": "source_loader_version", "value": req_loader, "path": rel, "line": lineno})
            elif loader_val is None:
                for pat in _LOADER_PATS:
                    if m := pat.search(line):
                        loader_val = m.group(1)
                        evidence.append({"field": "source_loader_version", "value": loader_val, "path": rel, "line": lineno})
                        break
            if req_java and any(re.search(r"(?<![A-Za-z0-9])" + re.escape(tok) + r"(?![A-Za-z0-9])", line) for tok in (req_java, *(["1.8", "1_8"] if req_java == "8" else []))):
                evidence.append({"field": "source_java", "value": req_java, "path": rel, "line": lineno})
            elif java_val is None:
                for pat in _JAVA_PATS:
                    if m := pat.search(line):
                        norm_j = normalize_java_major(m.group(1))
                        if norm_j is not None:
                            java_val = norm_j
                            evidence.append({"field": "source_java", "value": java_val, "path": rel, "line": lineno})
                            break
    has_both = any(e["field"] == "source_loader_version" for e in evidence) and any(e["field"] == "source_java" for e in evidence)
    src_loader = str(request.get("source_loader") or "").strip().lower()
    default_loader = "0.15.11" if src_loader in {"fabric", "quilt"} else "47.3.0"
    source_mc = request.get("source_minecraft")
    fallback = infer_java_for_minecraft(source_mc) if source_mc else "17"
    return loader_val or default_loader, java_val or fallback, evidence, has_both


def detect_source_preparation(ws: Path, request: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministically detect and validate source loader and Java version evidence inside ``ws``."""
    loader_val, java_val, evidence, has_both = _scan_version_evidence(ws, request)
    doc = {
        "schema_version": 1,
        "source_loader_version": loader_val,
        "source_java": java_val,
        "version_evidence": evidence,
        "evidence_count": max(1, len(evidence)),
    }
    if has_both:
        from .platform_files import win_long_path

        validate_preparation(doc, win_long_path(ws), request)
    return doc


def discover_project_topology(ws: Path, *, source: Any, env: Any) -> dict[str, Any]:
    """Write ``.modport/out/project-init.md`` summarizing Gradle subprojects and build configuration."""
    from .platform_files import win_long_path

    ws_lp = win_long_path(ws)
    src_map, env_map = _unwrap_map(source), _unwrap_map(env)
    names = {"build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradle.properties"}
    build_files = sorted(
        p.relative_to(ws_lp).as_posix()
        for p in ws_lp.rglob("*")
        if p.is_file() and not p.is_symlink() and ".modport" not in p.relative_to(ws_lp).parts and p.name in names
    )
    subprojects = sorted({Path(bf).parent.as_posix() for bf in build_files if "/" in bf and Path(bf).name in {"build.gradle", "build.gradle.kts"}})
    has_wrapper = (ws_lp / "gradlew").is_file() or (ws_lp / "gradlew.bat").is_file()
    target_loader = str(env_map.get("target_loader") or src_map.get("target_loader") or "neoforge")
    loader_ver = str(env_map.get("loader_version") or env_map.get("neoforge_version") or "")
    lines = [
        f"# Project Structure Summary ({src_map.get('mod_id', 'mod')})",
        f"- Target Minecraft: {env_map.get('minecraft_version')}",
        f"- Target Platform: {target_loader} ({loader_ver})",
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
