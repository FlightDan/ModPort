"""Host-selected, bounded read-only diagnostic access to settled upstream producer evidence."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path, sdk_state_dir
from .telemetry import _SECRET_KEY, redact

MAX_EVIDENCE_BYTES = 2 * 1024 * 1024
_ALLOWED_SUFFIXES = {".txt", ".log", ".out", ".err", ".xml", ".json", ".html", ".md"}
_ALLOWED_DIAG_MEDIA_TYPES = {
    "application/json",
    "application/xml",
    "text/plain",
    "text/markdown",
    "text/xml",
    "text/html",
    "text/x-log",
}
_SETTLED_GIT_DIAG_PREFIXES = (".modport/goal-reports/", ".modport/out/")
_SECRET_NAMES = re.compile(r"(?i)(?:credential|secret|password|token|private|\.env|\.pem|\.key)")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX40 = re.compile(r"[0-9a-f]{40}")
_SAFE_REPO_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_HOST_PROBE_LOG_RE = re.compile(
    r"^(?:target-build|mdk-java-toolchain(?:-[0-9a-f]{32})?|neoforge-(?:server|client)-probe(?:-[A-Za-z0-9_.-]+)?)\.log$"
)


def _list_host_diagnostics_readonly(root: Path) -> list[str]:
    found: list[str] = []
    diag_dir = root / "artifacts" / "diagnostics"
    if diag_dir.is_dir() and not diag_dir.is_symlink():
        for p in sorted(diag_dir.iterdir()):
            if (
                p.is_file()
                and not p.is_symlink()
                and p.suffix.lower() in _ALLOWED_SUFFIXES
                and not _SECRET_NAMES.search(p.name)
            ):
                found.append(f"artifacts/diagnostics/{p.name}")
    logs_dir = root / "logs"
    if logs_dir.is_dir() and not logs_dir.is_symlink():
        for p in sorted(logs_dir.iterdir()):
            if p.is_file() and not p.is_symlink() and _HOST_PROBE_LOG_RE.fullmatch(p.name):
                found.append(f"logs/{p.name}")
    return found


def _retrieve_from_host_diagnostics(root: Path, rel: Path) -> tuple[str, str, bytes] | None:
    rel_posix = rel.as_posix().lstrip("/")
    rel_name = rel.name
    candidates: list[tuple[str, Path]] = []
    diag_dir = root / "artifacts" / "diagnostics"
    if rel_posix.startswith("artifacts/diagnostics/") and len(rel.parts) == 3:
        candidates.append((rel_posix, diag_dir / rel_name))
    elif len(rel.parts) == 1:
        candidates.append((f"artifacts/diagnostics/{rel_name}", diag_dir / rel_name))
    logs_dir = root / "logs"
    if _HOST_PROBE_LOG_RE.fullmatch(rel_name):
        if rel_posix == f"logs/{rel_name}" or len(rel.parts) == 1:
            candidates.append((f"logs/{rel_name}", logs_dir / rel_name))
    root_resolved = root.resolve()
    for logical_rel, cand in candidates:
        try:
            parent = cand.parent
            if parent.is_symlink() or not parent.is_dir() or cand.is_symlink() or not cand.is_file():
                continue
            if not cand.resolve().is_relative_to(root_resolved):
                continue
            if cand.stat().st_size > MAX_EVIDENCE_BYTES:
                raise ValueError("producer evidence exceeds bounded size limit")
            return "host_diagnostics", logical_rel, cand.read_bytes()
        except OSError:
            continue
    return None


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


def _is_allowed_git_diag_path(rel_posix: str) -> bool:
    norm = rel_posix.lstrip("/")
    if not norm.startswith(_SETTLED_GIT_DIAG_PREFIXES):
        return False
    p = Path(norm)
    if any(part in (".", "..") or _SECRET_NAMES.search(part) for part in p.parts):
        return False
    return p.suffix.lower() in _ALLOWED_SUFFIXES


def list_settled_producers_readonly(run_dir: Path | str) -> list[dict[str, Any]]:
    """Query settled ticket snapshots from state.sqlite3 (?mode=ro) without reading receipt.json."""
    root = Path(run_dir).resolve()
    db_path = sdk_state_db_path(root)
    if not db_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    with open_sdk_state_readonly(db_path) as conn:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(wf_snapshots)").fetchall()}
        select_git = ", s.git_commit_json" if "git_commit_json" in cols else ", NULL"
        rows = conn.execute(
            f"SELECT t.ticket_id, t.role, t.settled_rev, s.artifacts_json{select_git} "
            "FROM wf_tickets t LEFT JOIN wf_snapshots s "
            "ON t.run_id = s.run_id AND t.ticket_id = s.ticket_id AND t.settled_rev = s.rev "
            "WHERE t.settled_rev > 0 ORDER BY t.ticket_id ASC"
        ).fetchall()
        for tid, role, srev, arts_json, git_json in rows:
            arts = json.loads(arts_json) if arts_json else {}
            entry: dict[str, Any] = {
                "producer_id": str(tid),
                "role": str(role),
                "settled_rev": int(srev),
                "artifacts": sorted(arts.keys()) if isinstance(arts, Mapping) else [],
            }
            if isinstance(git_json, str) and git_json:
                try:
                    gdoc = json.loads(git_json)
                except ValueError:
                    gdoc = None
                if isinstance(gdoc, Mapping):
                    diag_files = sorted(
                        str(cp).lstrip("/")
                        for cp in (gdoc.get("changed_paths") or ())
                        if isinstance(cp, str) and _is_allowed_git_diag_path(cp)
                    )
                    if diag_files:
                        entry["diagnostic_files"] = diag_files
            out.append(entry)
    return out


def producer_registry(run_dir_or_ctx: Any) -> dict[str, list[str]]:
    root = Path(getattr(run_dir_or_ctx, "run_dir", run_dir_or_ctx)).resolve()
    return {row["producer_id"]: row["artifacts"] for row in list_settled_producers_readonly(root)}


def producer_hints(run_dir_or_ctx: Any, registry: Mapping[str, Any] | None = None) -> dict[str, list[str]]:
    del run_dir_or_ctx
    return {str(k): list(v) for k, v in (registry or {}).items()}


def _infer_blob_suffix(meta: Mapping[str, Any], art_key: str) -> str | None:
    src_p = str(meta.get("source_path") or meta.get("path") or "").lstrip("/")
    for cand in (src_p, art_key):
        if not cand:
            continue
        p = Path(cand)
        if any(_SECRET_NAMES.search(part) for part in p.parts):
            return None
        suf = p.suffix.lower()
        if suf in _ALLOWED_SUFFIXES:
            return suf
    mtype = str(meta.get("media_type") or "").split(";", 1)[0].strip().lower()
    if mtype == "application/json":
        return ".json"
    if mtype in {"application/xml", "text/xml"}:
        return ".xml"
    if mtype == "text/markdown":
        return ".md"
    if mtype == "text/html":
        return ".html"
    if mtype in _ALLOWED_DIAG_MEDIA_TYPES:
        return ".txt"
    return None


def _retrieve_from_settled_blobs(root: Path, producer_id: str | None, rel: Path) -> tuple[str, str, str, bytes] | None:
    db_path = sdk_state_db_path(root)
    if not db_path.is_file():
        alt_db = root / "state.sqlite3"
        if not alt_db.is_file():
            return None
        db_path = alt_db
    blob_roots = (sdk_state_dir(root) / ".sdk" / "blobs", root / ".sdk" / "blobs")
    rel_posix = rel.as_posix().lstrip("/")
    rel_in_trimmed = rel_posix[len(".modport/in/"):] if rel_posix.startswith(".modport/in/") else rel_posix
    rel_name = rel.name
    candidates: list[tuple[int, int, str, str, str, str]] = []
    with open_sdk_state_readonly(db_path) as conn:
        rows = conn.execute(
            "SELECT t.ticket_id, t.role, t.instance_key, t.settled_rev, s.artifacts_json "
            "FROM wf_tickets t JOIN wf_snapshots s "
            "ON t.run_id = s.run_id AND t.ticket_id = s.ticket_id AND t.settled_rev = s.rev "
            "WHERE t.settled_rev > 0 ORDER BY t.settled_rev DESC, t.ticket_id ASC"
        ).fetchall()
        for tid, role, ikey, srev, arts_json in rows:
            tid_s = str(tid)
            role_s = str(role)
            ikey_s = str(ikey) if ikey is not None else ""
            if producer_id is not None:
                selector = f"{role_s}[{ikey_s}]" if ikey_s else role_s
                if producer_id not in {tid_s, role_s, ikey_s, selector}:
                    continue
            arts = json.loads(arts_json) if arts_json else {}
            if not isinstance(arts, Mapping):
                continue
            for art_key, meta in arts.items():
                if not isinstance(meta, Mapping):
                    continue
                blob_key = str(meta.get("sha256") or "")
                if not _HEX64.fullmatch(blob_key):
                    continue
                eff_suffix = _infer_blob_suffix(meta, str(art_key))
                if eff_suffix is None:
                    continue
                src_p = str(meta.get("source_path") or meta.get("path") or "").lstrip("/")
                src_name = Path(src_p).name if src_p else ""
                if src_p and src_p == rel_posix:
                    score = 0
                elif art_key == rel_posix or art_key == rel_name or (src_p and src_p.endswith("/" + rel_in_trimmed)):
                    score = 1
                elif src_name and src_name == rel_name:
                    score = 2
                else:
                    continue
                candidates.append((score, -int(srev), tid_s, src_p or str(art_key), eff_suffix, blob_key))
    candidates.sort()
    for _score, _neg_rev, matched_tid, matched_path, eff_suffix, blob_key in candidates:
        for broot in blob_roots:
            cand_blob = broot / blob_key[:2] / blob_key
            if not cand_blob.exists() or cand_blob.is_symlink() or not cand_blob.is_file():
                continue
            if cand_blob.stat().st_size > MAX_EVIDENCE_BYTES:
                raise ValueError("producer evidence exceeds bounded size limit")
            return matched_tid, matched_path, eff_suffix, cand_blob.read_bytes()
    return None


def _retrieve_from_settled_git(root: Path, producer_id: str | None, rel: Path) -> tuple[str, str, str, bytes] | None:
    rel_posix = rel.as_posix().lstrip("/")
    if rel.suffix.lower() not in _ALLOWED_SUFFIXES:
        return None
    git_rel_candidates: list[str] = []
    if _is_allowed_git_diag_path(rel_posix):
        git_rel_candidates.append(rel_posix)
    elif len(rel.parts) == 1 and not _SECRET_NAMES.search(rel.name):
        for prefix in _SETTLED_GIT_DIAG_PREFIXES:
            git_rel_candidates.append(prefix + rel.name)
    if not git_rel_candidates:
        return None

    db_path = sdk_state_db_path(root)
    if not db_path.is_file():
        alt_db = root / "state.sqlite3"
        if not alt_db.is_file():
            return None
        db_path = alt_db

    git_roots = (sdk_state_dir(root) / ".sdk" / "git", root / ".sdk" / "git")
    commits: list[tuple[int, str, str, str]] = []
    with open_sdk_state_readonly(db_path) as conn:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(wf_snapshots)").fetchall()}
        if "git_commit_json" not in cols:
            return None
        rows = conn.execute(
            "SELECT t.ticket_id, t.role, t.instance_key, t.settled_rev, s.git_commit_json "
            "FROM wf_tickets t JOIN wf_snapshots s "
            "ON t.run_id = s.run_id AND t.ticket_id = s.ticket_id AND t.settled_rev = s.rev "
            "WHERE t.settled_rev > 0 AND s.git_commit_json IS NOT NULL "
            "ORDER BY t.settled_rev DESC, t.ticket_id ASC"
        ).fetchall()
        for tid, role, ikey, srev, git_json in rows:
            tid_s = str(tid)
            role_s = str(role)
            ikey_s = str(ikey) if ikey is not None else ""
            if producer_id is not None:
                selector = f"{role_s}[{ikey_s}]" if ikey_s else role_s
                if producer_id not in {tid_s, role_s, ikey_s, selector}:
                    continue
            if not isinstance(git_json, str) or not git_json:
                continue
            try:
                gdoc = json.loads(git_json)
            except ValueError:
                continue
            if not isinstance(gdoc, Mapping):
                continue
            head_sha = str(gdoc.get("head_sha") or "")
            repo_id = str(gdoc.get("repo_id") or "")
            if _HEX40.fullmatch(head_sha) and _SAFE_REPO_ID.fullmatch(repo_id):
                commits.append((-int(srev), tid_s, repo_id, head_sha))

    commits.sort()
    for _neg_rev, matched_tid, repo_id, head_sha in commits:
        seen_repos: set[Path] = set()
        for groot in git_roots:
            if not groot.is_dir() or groot.is_symlink():
                continue
            cand_dirs = [groot / "repo.git"]
            if _SAFE_REPO_ID.fullmatch(repo_id):
                cand_dirs.extend((groot / f"{repo_id}.git", groot / repo_id))
            for repo_dir in cand_dirs:
                if repo_dir in seen_repos or not repo_dir.is_dir() or repo_dir.is_symlink():
                    continue
                if not (repo_dir / "HEAD").is_file():
                    continue
                seen_repos.add(repo_dir)
                for git_rel in git_rel_candidates:
                    obj_spec = f"{head_sha}:{git_rel}"
                    run_extra = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
                    size_proc = subprocess.run(
                        ["git", f"--git-dir={repo_dir}", "cat-file", "-s", obj_spec],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=5.0,
                        check=False,
                        **run_extra,
                    )
                    if size_proc.returncode != 0:
                        continue
                    try:
                        obj_size = int(size_proc.stdout.strip())
                    except ValueError:
                        continue
                    if obj_size > MAX_EVIDENCE_BYTES:
                        raise ValueError("producer evidence exceeds bounded size limit")
                    blob_proc = subprocess.run(
                        ["git", f"--git-dir={repo_dir}", "cat-file", "blob", obj_spec],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=5.0,
                        check=False,
                        **run_extra,
                    )
                    if blob_proc.returncode == 0:
                        return matched_tid, git_rel, Path(git_rel).suffix.lower(), blob_proc.stdout
    return None


def retrieve(
    session_or_root: Mapping[str, Any] | Path | str,
    producer_id: str | None = None,
    output: int | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """List settled producers or read one bounded redacted diagnostic text artifact from workspace .modport/in/ or settled CAS blobs."""
    del output
    if isinstance(session_or_root, Mapping):
        root = Path(str(session_or_root["root"])).resolve()
        ws = Path(str(session_or_root.get("workspace") or root)).resolve()
    else:
        root = Path(session_or_root).resolve()
        ws = root
    producers = list_settled_producers_readonly(root)
    host_diags = _list_host_diagnostics_readonly(root)
    if producer_id is None and path is None:
        res_all: dict[str, Any] = {"producers": producers}
        if host_diags:
            res_all["host_diagnostics"] = host_diags
        return res_all
    if path is None:
        matched = [p for p in producers if p["producer_id"] == producer_id or p["role"] == producer_id]
        res_one: dict[str, Any] = {"producers": matched}
        if host_diags:
            res_one["host_diagnostics"] = host_diags
        return res_one
    rel = _safe_rel(path)
    rel_suffix = rel.suffix.lower()
    if any(_SECRET_NAMES.search(part) for part in rel.parts) or (rel_suffix and rel_suffix not in _ALLOWED_SUFFIXES):
        raise ValueError("producer evidence path is not an allowed diagnostic text file")
    in_root = (ws / ".modport" / "in").resolve()
    cand = (ws / rel).resolve() if rel.parts[:2] == (".modport", "in") else (in_root / rel).resolve()
    raw: bytes | None = None
    out_producer = producer_id
    out_path = ""
    eff_suffix = rel_suffix
    if cand.is_symlink():
        raise ValueError("requested diagnostic artifact is not materialized in .modport/in/")
    if rel_suffix and cand.is_relative_to(in_root) and cand.is_file():
        raw = cand.read_bytes()
        if len(raw) > MAX_EVIDENCE_BYTES:
            raise ValueError("producer evidence exceeds bounded size limit")
        out_path = cand.relative_to(ws).as_posix()
    elif not cand.exists() or not rel_suffix:
        settled = _retrieve_from_settled_blobs(root, producer_id, rel)
        if settled is not None:
            out_producer, out_path, eff_suffix, raw = settled
        elif not rel_suffix:
            raise ValueError("producer evidence path is not an allowed diagnostic text file")
        else:
            git_hit = _retrieve_from_settled_git(root, producer_id, rel)
            if git_hit is not None:
                out_producer, out_path, eff_suffix, raw = git_hit
            else:
                host_hit = _retrieve_from_host_diagnostics(root, rel)
                if host_hit is not None:
                    out_producer, out_path, raw = (producer_id or host_hit[0]), host_hit[1], host_hit[2]
    if raw is None:
        raise ValueError("requested diagnostic artifact is not materialized in .modport/in/")
    txt = raw.decode("utf-8")
    redacted = _redact_diagnostic(txt, eff_suffix)
    return {
        "producer_id": out_producer,
        "path": out_path,
        "redacted": redacted != txt,
        "content": redacted,
        "bytes": len(redacted.encode("utf-8")),
    }
