"""Host-selected, bounded read-only diagnostic access to settled upstream producer evidence."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import re
from typing import Any

from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path
from .telemetry import _SECRET_KEY, redact

MAX_EVIDENCE_BYTES = 2 * 1024 * 1024
_ALLOWED_SUFFIXES = {".txt", ".log", ".out", ".err", ".xml", ".json", ".html", ".md"}
_SECRET_NAMES = re.compile(r"(?i)(?:credential|secret|password|token|private|\.env|\.pem|\.key)")


def _safe_rel(value: str) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
        raise ValueError("invalid producer evidence path")
    p = Path(value)
    if not p.parts or p.is_absolute() or any(part in (".", "..") for part in p.parts):
        raise ValueError("invalid producer evidence path")
    return p


def _redact_diagnostic(value: str, suffix: str) -> str:
    if suffix == ".json":
        try:
            doc = json.loads(value)
        except (ValueError, RecursionError) as exc:
            raise ValueError("JSON diagnostic is invalid and cannot be safely redacted") from exc
        clean = redact(doc)
        return value if clean == doc else json.dumps(clean, ensure_ascii=False, indent=2) + "\n"
    if suffix == ".xml":
        from xml.etree import ElementTree

        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", value, re.I):
            raise ValueError("XML diagnostic declarations are unsupported")
        root = ElementTree.fromstring(value)
        changed = False
        for el in root.iter():
            name = str(el.tag).rsplit("}", 1)[-1]
            if _SECRET_KEY.search(name):
                el.text, el[:] = "[REDACTED]", []
                changed = True
            elif el.text is not None:
                c = redact(el.text)
                changed |= c != el.text
                el.text = c
            for k, item in list(el.attrib.items()):
                c = "[REDACTED]" if _SECRET_KEY.search(k) else redact(item)
                changed |= c != item
                el.attrib[k] = c
        return ElementTree.tostring(root, encoding="unicode") if changed else value
    clean = redact(value)
    key = r"(?:api[_-]?key|secret|password|authorization|access[_-]?token|refresh[_-]?token|credential|token|private[_-]?key|cookie)"
    pat = re.compile(r'(?i)([\"\']?' + key + r'[\"\']?\s*[:=]\s*)([\"\'])(?:\\.|(?!\2).)*?\2')
    return pat.sub(lambda m: m.group(1) + m.group(2) + "[REDACTED]" + m.group(2), clean)


def list_settled_producers_readonly(run_dir: Path | str) -> list[dict[str, Any]]:
    """Query settled ticket snapshots from state.sqlite3 (?mode=ro) without reading receipt.json."""
    root = Path(run_dir).resolve()
    db_path = sdk_state_db_path(root)
    if not db_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    with open_sdk_state_readonly(db_path) as conn:
        rows = conn.execute(
            "SELECT t.ticket_id, t.role, t.settled_rev, s.artifacts_json "
            "FROM wf_tickets t LEFT JOIN wf_snapshots s "
            "ON t.run_id = s.run_id AND t.ticket_id = s.ticket_id AND t.settled_rev = s.rev "
            "WHERE t.settled_rev > 0 ORDER BY t.ticket_id ASC"
        ).fetchall()
        for tid, role, srev, arts_json in rows:
            arts = json.loads(arts_json) if arts_json else {}
            out.append({
                "producer_id": str(tid),
                "role": str(role),
                "settled_rev": int(srev),
                "artifacts": sorted(arts.keys()) if isinstance(arts, Mapping) else [],
            })
    return out


def producer_registry(run_dir_or_ctx: Any) -> dict[str, list[str]]:
    root = Path(getattr(run_dir_or_ctx, "run_dir", run_dir_or_ctx)).resolve()
    return {row["producer_id"]: row["artifacts"] for row in list_settled_producers_readonly(root)}


def producer_hints(run_dir_or_ctx: Any, registry: Mapping[str, Any] | None = None) -> dict[str, list[str]]:
    del run_dir_or_ctx
    return {str(k): list(v) for k, v in (registry or {}).items()}


def retrieve(
    session_or_root: Mapping[str, Any] | Path | str,
    producer_id: str | None = None,
    output: int | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """List settled producers or read one bounded redacted diagnostic text artifact from workspace .modport/in/."""
    del output
    if isinstance(session_or_root, Mapping):
        root = Path(str(session_or_root["root"])).resolve()
        ws = Path(str(session_or_root.get("workspace") or root)).resolve()
    else:
        root = Path(session_or_root).resolve()
        ws = root
    producers = list_settled_producers_readonly(root)
    if producer_id is None and path is None:
        return {"producers": producers}
    if path is None:
        matched = [p for p in producers if p["producer_id"] == producer_id or p["role"] == producer_id]
        return {"producers": matched}
    rel = _safe_rel(path)
    if any(_SECRET_NAMES.search(part) for part in rel.parts) or rel.suffix.lower() not in _ALLOWED_SUFFIXES:
        raise ValueError("producer evidence path is not an allowed diagnostic text file")
    in_root = (ws / ".modport" / "in").resolve()
    cand = (ws / rel).resolve() if rel.parts[:2] == (".modport", "in") else (in_root / rel).resolve()
    if not cand.is_relative_to(in_root) or cand.is_symlink() or not cand.is_file():
        raise ValueError("requested diagnostic artifact is not materialized in .modport/in/")
    raw = cand.read_bytes()
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise ValueError("producer evidence exceeds bounded size limit")
    txt = raw.decode("utf-8")
    redacted = _redact_diagnostic(txt, rel.suffix.lower())
    return {
        "producer_id": producer_id,
        "path": cand.relative_to(ws).as_posix(),
        "redacted": redacted != txt,
        "content": redacted,
        "bytes": len(redacted.encode("utf-8")),
    }
