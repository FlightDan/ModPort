"""Pragmatic SQLite + FTS5 property & edge GraphRAG for ModPort 2.0.0."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
import subprocess
from typing import Any


RUN_GRAPH_RELATIVE = Path("artifacts") / "context-graph.sqlite3"
WIKI_GRAPH_FILENAME = "wiki-graph.sqlite3"
MAX_SEED_IDS = 32
MAX_LIMIT = 64
MAX_HOPS = 2
MAX_ATTEMPTS_PER_SCOPE = 32
_LOG_TAIL_BYTES = 64 * 1024

_SYMBOL_RE = re.compile(
    r"\b(?:[A-Z][A-Za-z0-9_]{3,}|[a-z_][a-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){1,})\b"
)
_FRAME_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_./-]+\.(?:java|kt|gradle|kts)):(\d+)\b"
)
_STOPWORDS = frozenset({
    "String", "Object", "Integer", "Boolean", "Double", "Float", "Long", "Short", "Byte",
    "True", "False", "None", "Null", "Exception", "RuntimeException", "Throwable", "Error",
    "Override", "Deprecated", "SuppressWarnings", "Nullable", "Nonnull", "List", "Map", "Set",
    "Collection", "Optional", "Stream", "Path", "File", "Files", "Class", "Void",
    "Public", "Private", "Protected", "Static", "Final", "Abstract", "Interface", "Enum",
    "ClassNotFoundException", "NullPointerException", "IllegalStateException",
    "IllegalArgumentException", "UnsupportedOperationException", "IOException",
    "Run", "Task", "Stage", "Execution", "Host", "ModPort", "OpenCode", "Gradle", "Java",
    "Minecraft", "NeoForge", "Forge", "Client", "Server", "Main", "Test", "Tests",
})
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_BRIDGE_PREFIXES = ("symbol:", "concept:", "category:", "version_pair:")


def run_graph_path(root: Path | str) -> Path:
    """Return the contained Run context graph SQLite path without allowing symlinks."""
    base = Path(root).resolve()
    target = base / RUN_GRAPH_RELATIVE
    _assert_contained_path(base, target)
    return target


def wiki_graph_path(cache_dir: Path | str) -> Path:
    """Return the contained Wiki cache graph SQLite path without allowing symlinks."""
    base = Path(cache_dir).resolve()
    target = base / WIKI_GRAPH_FILENAME
    _assert_contained_path(base, target)
    return target


def _assert_contained_path(base: Path, target: Path) -> None:
    resolved_base = base.resolve()
    cur = target
    for ancestor in (target, *target.parents):
        if ancestor.is_symlink():
            raise ValueError(f"unsafe symlink in graph path: {ancestor}")
        if ancestor == resolved_base:
            break
    if not target.absolute().is_relative_to(resolved_base):
        raise ValueError("graph path escapes base directory")
    if target.exists() and target.resolve() != target.absolute():
        raise ValueError("graph path must not traverse symlinks")


def _safe_read_json(path: Path) -> Any | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        if path.resolve() != path.absolute():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None


def _compact_version_label(kind: str, identity: Mapping[str, Any]) -> str:
    if kind == "java":
        return f"java@{identity.get('java', '?')}"
    loader = identity.get("loader", "?")
    mc = identity.get("minecraft", "?")
    lv = identity.get("loader_version", "?")
    return f"{loader}@{mc}/{lv}"


def extract_symbols(text: str, limit: int = 24) -> list[str]:
    """Extract distinct CamelCase or dotted Java/MC API identifiers from text."""
    if not isinstance(text, str) or not text:
        return []
    seen: set[str] = set()
    ordered: list[str] = []
    for match in _SYMBOL_RE.finditer(text):
        sym = match.group(0)
        leaf = sym.rsplit(".", 1)[-1]
        if sym in _STOPWORDS or leaf in _STOPWORDS:
            continue
        if sym.isdigit() or len(sym) > 120:
            continue
        if "." in sym and all(part.isdigit() for part in sym.split(".")):
            continue
        if sym not in seen:
            seen.add(sym)
            ordered.append(sym)
            if len(ordered) >= limit:
                break
    return ordered


def _fts5_available(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='node_fts'"
    ).fetchone()
    return row is not None


@contextmanager
def _open_graph_db(db_path: Path, *, readonly: bool = False):
    db_path = Path(db_path)
    _assert_contained_path(db_path.parent.resolve(), db_path)
    if readonly:
        if not db_path.is_file():
            raise FileNotFoundError(db_path)
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()
        return

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS meta ("
                "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS nodes ("
                "node_id TEXT PRIMARY KEY, domain TEXT NOT NULL, kind TEXT NOT NULL, "
                "title TEXT NOT NULL, body TEXT NOT NULL, props_json TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_nodes_domain_kind ON nodes(domain, kind)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS edges ("
                "src TEXT NOT NULL, rel TEXT NOT NULL, dst TEXT NOT NULL, "
                "props_json TEXT NOT NULL, PRIMARY KEY (src, rel, dst))"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst, rel)"
            )
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS node_fts USING fts5("
                    "node_id UNINDEXED, domain UNINDEXED, kind UNINDEXED, title, body)"
                )
            except sqlite3.OperationalError:
                pass
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _upsert_node(
    conn: sqlite3.Connection,
    *,
    node_id: str,
    domain: str,
    kind: str,
    title: str,
    body: str = "",
    props: Mapping[str, Any] | None = None,
    has_fts: bool = True,
) -> None:
    encoded = json.dumps(dict(props or {}), ensure_ascii=False, sort_keys=True)
    conn.execute(
        "INSERT INTO nodes(node_id, domain, kind, title, body, props_json) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(node_id) DO UPDATE SET "
        "domain=excluded.domain, kind=excluded.kind, title=excluded.title, "
        "body=excluded.body, props_json=excluded.props_json",
        (node_id, domain, kind, title, body, encoded),
    )
    if has_fts:
        conn.execute("DELETE FROM node_fts WHERE node_id = ?", (node_id,))
        conn.execute(
            "INSERT INTO node_fts(node_id, domain, kind, title, body) VALUES (?, ?, ?, ?, ?)",
            (node_id, domain, kind, title, body),
        )


def _upsert_edge(
    conn: sqlite3.Connection,
    src: str,
    rel: str,
    dst: str,
    props: Mapping[str, Any] | None = None,
) -> None:
    encoded = json.dumps(dict(props or {}), ensure_ascii=False, sort_keys=True)
    conn.execute(
        "INSERT INTO edges(src, rel, dst, props_json) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(src, rel, dst) DO UPDATE SET props_json=excluded.props_json",
        (src, rel, dst, encoded),
    )


def _ensure_symbol_edge(
    conn: sqlite3.Connection,
    src: str,
    symbol: str,
    *,
    domain: str,
    has_fts: bool,
) -> str:
    sym_id = f"symbol:{symbol}"
    existing = conn.execute("SELECT domain FROM nodes WHERE node_id = ?", (sym_id,)).fetchone()
    if existing is None:
        _upsert_node(
            conn,
            node_id=sym_id,
            domain=domain,
            kind="symbol",
            title=symbol,
            body=symbol.replace(".", " "),
            props={"symbol": symbol},
            has_fts=has_fts,
        )
    _upsert_edge(conn, src, "mentions_symbol", sym_id)
    return sym_id


def _delete_node(conn: sqlite3.Connection, node_id: str, *, has_fts: bool) -> None:
    conn.execute("DELETE FROM edges WHERE src = ? OR dst = ?", (node_id, node_id))
    conn.execute("DELETE FROM nodes WHERE node_id = ?", (node_id,))
    if has_fts:
        conn.execute("DELETE FROM node_fts WHERE node_id = ?", (node_id,))


def graph_stats(db_path: Path | str) -> dict[str, int]:
    """Return bounded node, edge, wiki entry, and attempt counts."""
    path = Path(db_path)
    if not path.is_file() or path.is_symlink():
        return {"nodes": 0, "edges": 0, "wiki_entries": 0, "attempts": 0}
    try:
        with _open_graph_db(path, readonly=True) as conn:
            nodes = int(conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
            edges = int(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0])
            wiki_entries = int(
                conn.execute(
                    "SELECT COUNT(*) FROM nodes WHERE domain='wiki' AND kind='wiki_entry'"
                ).fetchone()[0]
            )
            attempts = int(
                conn.execute(
                    "SELECT COUNT(*) FROM nodes WHERE domain='run' AND kind='attempt'"
                ).fetchone()[0]
            )
            return {
                "nodes": nodes,
                "edges": edges,
                "wiki_entries": wiki_entries,
                "attempts": attempts,
            }
    except (OSError, sqlite3.Error, ValueError):
        return {"nodes": 0, "edges": 0, "wiki_entries": 0, "attempts": 0}


def _ingest_wiki_pages_conn(
    conn: sqlite3.Connection,
    valid_pages: Sequence[Mapping[str, Any]],
    *,
    has_fts: bool,
) -> int:
    count = 0
    for page in valid_pages:
        page_id = str(page.get("id") or "").strip()
        kind = str(page.get("kind") or "platform").strip()
        src_ver = page.get("source") if isinstance(page.get("source"), Mapping) else {}
        dst_ver = page.get("target") if isinstance(page.get("target"), Mapping) else {}
        if not page_id:
            continue
        vp_label = f"{_compact_version_label(kind, src_ver)}->{_compact_version_label(kind, dst_ver)}"
        vp_id = f"version_pair:{kind}:{vp_label}"
        _upsert_node(
            conn,
            node_id=vp_id,
            domain="wiki",
            kind="version_pair",
            title=vp_label,
            body=f"{kind} {vp_label}",
            props={"kind": kind, "source": dict(src_ver), "target": dict(dst_ver)},
            has_fts=has_fts,
        )
        for entry in page["entries"]:
            if not isinstance(entry, Mapping):
                continue
            entry_id = str(entry.get("id") or "").strip()
            if not entry_id:
                continue
            nid = f"wiki:{kind}:{page_id}:{entry_id}"
            category = str(entry.get("category") or "general").strip()
            summary = str(entry.get("summary") or entry_id)
            applicability = str(entry.get("applicability") or "")
            migration = str(entry.get("migration") or "")
            compat = str(entry.get("compat") or "")
            verification = str(entry.get("verification") or "")
            body_parts = [category, summary, applicability, migration, compat, verification]
            triples = entry.get("triples")
            if isinstance(triples, list):
                for tr in triples:
                    if isinstance(tr, Mapping):
                        body_parts.append(
                            f"{tr.get('subject', '')} {tr.get('predicate', '')} {tr.get('object', '')}"
                        )
            body = "\n".join(part for part in body_parts if part)
            props = {
                "page_id": page_id,
                "kind": kind,
                "entry_id": entry_id,
                "category": category,
                "source_version": dict(src_ver),
                "target_version": dict(dst_ver),
                "applicability": applicability,
                "migration": migration,
                "compat": compat,
                "verification": verification,
                "evidence": list(entry.get("evidence") or []),
            }
            _upsert_node(
                conn,
                node_id=nid,
                domain="wiki",
                kind="wiki_entry",
                title=summary,
                body=body,
                props=props,
                has_fts=has_fts,
            )
            _upsert_edge(conn, nid, "for_version_pair", vp_id)
            cat_id = f"category:{category}"
            _upsert_node(
                conn,
                node_id=cat_id,
                domain="wiki",
                kind="category",
                title=category,
                body=category,
                props={"category": category},
                has_fts=has_fts,
            )
            _upsert_edge(conn, nid, "in_category", cat_id)
            sym_source = "\n".join([entry_id, summary, applicability, migration])
            for sym in extract_symbols(sym_source, limit=16):
                _ensure_symbol_edge(conn, nid, sym, domain="wiki", has_fts=has_fts)
            if isinstance(triples, list):
                for tr in triples:
                    if not isinstance(tr, Mapping):
                        continue
                    subj = str(tr.get("subject") or "").strip()
                    pred = str(tr.get("predicate") or "").strip()
                    obj = str(tr.get("object") or "").strip()
                    if not (subj and pred and obj):
                        continue
                    subj_id = f"concept:{subj}"
                    obj_id = f"concept:{obj}"
                    _upsert_node(
                        conn,
                        node_id=subj_id,
                        domain="wiki",
                        kind="concept",
                        title=subj,
                        body=subj,
                        props={"name": subj},
                        has_fts=has_fts,
                    )
                    _upsert_node(
                        conn,
                        node_id=obj_id,
                        domain="wiki",
                        kind="concept",
                        title=obj,
                        body=obj,
                        props={"name": obj},
                        has_fts=has_fts,
                    )
                    _upsert_edge(conn, nid, "asserts_triple", subj_id)
                    _upsert_edge(conn, subj_id, pred, obj_id, {"source_entry": nid})
            count += 1
    return count


def ingest_wiki_pages(db_path: Path | str, pages: Sequence[Mapping[str, Any]]) -> int:
    """Ingest validated Wiki pages and optional SPO triples into ``db_path``."""
    valid_pages = [p for p in pages if isinstance(p, Mapping) and isinstance(p.get("entries"), list)]
    if not valid_pages:
        return 0
    with _open_graph_db(Path(db_path)) as conn:
        has_fts = _fts5_available(conn)
        return _ingest_wiki_pages_conn(conn, valid_pages, has_fts=has_fts)


def _candidate_artifact_path(root: Path, command: Any, alias: str, fallbacks: Sequence[Path]) -> Path | None:
    if command is not None and isinstance(getattr(command, "artifact_refs", None), Mapping):
        ref = command.artifact_refs.get(alias)
        if isinstance(ref, Mapping) and isinstance(ref.get("path"), str):
            cand = root / ref["path"]
            if cand.is_file() and not cand.is_symlink():
                return cand
    for cand in fallbacks:
        if cand.is_file() and not cand.is_symlink():
            return cand
    return None


def _file_stat_token(path: Path | None) -> list[int] | None:
    if path is None or not path.is_file() or path.is_symlink():
        return None
    try:
        st = path.stat()
        return [int(st.st_mtime_ns), int(st.st_size)]
    except OSError:
        return None


def _ingest_behavior_requirements(
    conn: sqlite3.Connection,
    doc: Mapping[str, Any],
    *,
    has_fts: bool,
) -> tuple[dict[str, set[str]], dict[str, str]]:
    """Ingest behavior requirements; return (anchor_paths_by_behavior, assertion_to_behavior)."""
    anchor_paths_by_behavior: dict[str, set[str]] = {}
    assertion_to_behavior: dict[str, str] = {}
    payload = doc.get("requirements", doc)
    rows = payload.get("behaviors") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        return anchor_paths_by_behavior, assertion_to_behavior
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        bid = str(row.get("behavior_id") or "").strip()
        if not bid:
            continue
        b_node = f"behavior:{bid}"
        desc = str(row.get("description") or bid)
        anchors = [a for a in (row.get("source_anchors") or ()) if isinstance(a, Mapping)]
        assertions = [a for a in (row.get("assertions") or ()) if isinstance(a, Mapping)]
        body_bits = [desc] + [
            f"{a.get('path', '')} {a.get('symbol', '')}" for a in anchors
        ] + [str(a.get("expected") or "") for a in assertions]
        _upsert_node(
            conn,
            node_id=b_node,
            domain="run",
            kind="behavior",
            title=desc[:240],
            body="\n".join(bit for bit in body_bits if bit),
            props={
                "behavior_id": bid,
                "side": row.get("side"),
                "source_anchors": anchors[:8],
            },
            has_fts=has_fts,
        )
        paths_for_b: set[str] = set()
        for anchor in anchors:
            apath = str(anchor.get("path") or "").strip()
            asym = str(anchor.get("symbol") or "").strip()
            if apath:
                paths_for_b.add(apath)
                f_node = f"file:{apath}"
                _upsert_node(conn, node_id=f_node, domain="run", kind="file", title=apath, body=apath.replace("/", " "), props={"path": apath, "role": "source_anchor"}, has_fts=has_fts)
                _upsert_edge(conn, b_node, "anchored_at", f_node, {"symbol": asym})
            if asym:
                for sym in extract_symbols(asym, limit=6) or [asym]:
                    _ensure_symbol_edge(conn, b_node, sym, domain="run", has_fts=has_fts)
        anchor_paths_by_behavior[bid] = paths_for_b
        for assertion in assertions:
            aid = str(assertion.get("assertion_id") or "").strip()
            if not aid:
                continue
            assertion_to_behavior[aid] = bid
            a_node = f"assertion:{aid}"
            expected = str(assertion.get("expected") or aid)
            _upsert_node(conn, node_id=a_node, domain="run", kind="assertion", title=f"{aid}: {expected[:200]}", body=f"{aid} {expected}", props={"assertion_id": aid, "behavior_id": bid, "expected": expected}, has_fts=has_fts)
            _upsert_edge(conn, b_node, "has_assertion", a_node)
    return anchor_paths_by_behavior, assertion_to_behavior


def _ingest_development_plan(
    conn: sqlite3.Connection,
    doc: Mapping[str, Any],
    anchor_paths_by_behavior: Mapping[str, set[str]],
    assertion_to_behavior: Mapping[str, str],
    *,
    has_fts: bool,
) -> None:
    tasks = doc.get("tasks") if isinstance(doc, Mapping) else None
    if not isinstance(tasks, list):
        return
    for row in tasks:
        if not isinstance(row, Mapping):
            continue
        tid = str(row.get("id") or "").strip()
        if not tid:
            continue
        t_node = f"task:{tid}"
        objective = str(row.get("objective") or tid)
        owned = [str(p) for p in (row.get("owned_paths") or ()) if isinstance(p, str) and p.strip()]
        issues = [str(x) for x in (row.get("issue_ids") or ()) if isinstance(x, str) and x.strip()]
        acc = [str(x) for x in (row.get("acceptance") or ()) if isinstance(x, str) and x.strip()]
        text_blob = "\n".join([tid, objective, *owned, *issues, *acc])
        _upsert_node(
            conn,
            node_id=t_node,
            domain="run",
            kind="dev_task",
            title=f"{tid}: {objective[:200]}",
            body=text_blob,
            props={"task_id": tid, "owned_paths": owned[:32], "objective": objective},
            has_fts=has_fts,
        )
        for p in owned:
            f_node = f"file:{p}"
            _upsert_node(
                conn,
                node_id=f_node,
                domain="run",
                kind="file",
                title=p,
                body=p.replace("/", " "),
                props={"path": p, "role": "owned_path"},
                has_fts=has_fts,
            )
            _upsert_edge(conn, t_node, "owns_path", f_node)
        for dep in (row.get("dependencies") or ()):
            if isinstance(dep, str) and dep.strip():
                _upsert_edge(conn, t_node, "depends_on", f"task:{dep.strip()}")
        for sym in extract_symbols(text_blob, limit=12):
            _ensure_symbol_edge(conn, t_node, sym, domain="run", has_fts=has_fts)
        covered_bids: set[str] = set()
        for aid, bid in assertion_to_behavior.items():
            if aid in text_blob:
                covered_bids.add(bid)
        for bid, apaths in anchor_paths_by_behavior.items():
            if bid in text_blob:
                covered_bids.add(bid)
                continue
            for owned_path in owned:
                norm_owned = owned_path.rstrip("/")
                if any(
                    ap == norm_owned or ap.startswith(norm_owned + "/") or norm_owned.endswith("/" + Path(ap).name)
                    for ap in apaths
                ):
                    covered_bids.add(bid)
                    break
        for bid in sorted(covered_bids):
            _upsert_edge(conn, t_node, "covers_behavior", f"behavior:{bid}")


def _ingest_functional_contract(
    conn: sqlite3.Connection,
    doc: Mapping[str, Any],
    *,
    has_fts: bool,
) -> None:
    contract = doc.get("contract", doc) if isinstance(doc, Mapping) else None
    if not isinstance(contract, Mapping):
        return
    test_evidence = contract.get("test_evidence") if isinstance(contract.get("test_evidence"), Mapping) else {}
    behaviors = contract.get("behaviors") if isinstance(contract.get("behaviors"), list) else []
    for beh in behaviors:
        if not isinstance(beh, Mapping):
            continue
        bid = str(beh.get("id") or beh.get("behavior_id") or "").strip()
        if bid:
            b_node = f"behavior:{bid}"
            if conn.execute("SELECT 1 FROM nodes WHERE node_id = ?", (b_node,)).fetchone() is None:
                anchors = [a for a in (beh.get("source_anchors") or ()) if isinstance(a, Mapping)]
                desc = str(beh.get("source_evidence") or beh.get("description") or bid)
                _upsert_node(
                    conn,
                    node_id=b_node,
                    domain="run",
                    kind="behavior",
                    title=desc[:240],
                    body=desc,
                    props={"behavior_id": bid, "side": beh.get("side"), "source_anchors": anchors[:8]},
                    has_fts=has_fts,
                )
        for ac in (beh.get("assertion_contracts") or ()):
            if not isinstance(ac, Mapping):
                continue
            aid = str(ac.get("assertion_id") or "").strip()
            if aid:
                a_node = f"assertion:{aid}"
                if conn.execute("SELECT 1 FROM nodes WHERE node_id = ?", (a_node,)).fetchone() is None:
                    text = str(ac.get("text") or ac.get("expected") or aid)
                    _upsert_node(conn, node_id=a_node, domain="run", kind="assertion", title=f"{aid}: {text[:200]}", body=f"{aid} {text}", props={"assertion_id": aid, "behavior_id": bid, "expected": text}, has_fts=has_fts)
                if bid:
                    _upsert_edge(conn, f"behavior:{bid}", "has_assertion", a_node)
            for tid in (ac.get("test_ids") or ()):
                if not isinstance(tid, str) or not tid.strip():
                    continue
                t_node = f"test:{tid}"
                decl = test_evidence.get(tid) if isinstance(test_evidence.get(tid), Mapping) else {}
                _upsert_node(conn, node_id=t_node, domain="run", kind="test_case", title=tid, body=f"{tid} {aid} {bid} {decl.get('executor', '')} {decl.get('path', '')}", props={"test_id": tid, "behavior_id": bid, "executor": decl.get("executor"), "evidence_path": decl.get("path")}, has_fts=has_fts)
                if aid:
                    _upsert_edge(conn, f"assertion:{aid}", "verified_by", t_node)
                if bid:
                    _upsert_edge(conn, t_node, "covers_behavior", f"behavior:{bid}")
                ev_path = decl.get("path")
                if isinstance(ev_path, str) and ev_path.strip():
                    f_node = f"file:{ev_path}"
                    _upsert_node(conn, node_id=f_node, domain="run", kind="file", title=ev_path, body=ev_path.replace("/", " "), props={"path": ev_path, "role": "test_evidence"}, has_fts=has_fts)
                    _upsert_edge(conn, t_node, "declares_evidence", f_node)


def sync_run_graph(
    root: Path | str, command: Any = None, *, workspace: Path | str | None = None
) -> dict[str, int]:
    """Incrementally sync Run behavior/plan/contract/Wiki artifacts into ``context-graph.sqlite3``."""
    base = Path(root).resolve()
    ws = Path(workspace).resolve() if workspace is not None else None
    db_path = run_graph_path(base)
    ws_req = ((ws / ".modport/in/behavior-requirements.json", ws / ".modport/behavior-requirements.json") if ws else ())
    ws_plan = ((ws / ".modport/in/development-plan.json", ws / ".modport/out/development-plan.json", ws / ".modport/development-plan.json") if ws else ())
    ws_contract = ((ws / ".modport/in/functional-contract.json", ws / ".modport/functional-contract.json") if ws else ())
    req_path = _candidate_artifact_path(base, command, "behavior_requirements", (*ws_req, base / "artifacts/behavior-requirements.json", base / "baseline/.modport/behavior-requirements.json"))
    plan_path = _candidate_artifact_path(base, command, "development_plan", (*ws_plan, base / "artifacts/development-plan.json"))
    contract_path = _candidate_artifact_path(base, command, "functional_contract_lock", (*ws_contract, base / "artifacts/functional-contract.lock.json"))
    wiki_pages_dir = base / "artifacts" / "wiki" / "pages"
    wiki_files: list[Path] = []
    if wiki_pages_dir.is_dir() and not wiki_pages_dir.is_symlink():
        wiki_files = sorted(
            p for p in wiki_pages_dir.glob("*.json")
            if p.is_file() and not p.is_symlink()
        )
    desired_state = {
        "req": [str(req_path), _file_stat_token(req_path)] if req_path else None,
        "plan": [str(plan_path), _file_stat_token(plan_path)] if plan_path else None,
        "contract": [str(contract_path), _file_stat_token(contract_path)] if contract_path else None,
        "wiki": [[p.name, _file_stat_token(p)] for p in wiki_files],
    }
    if not any((req_path, plan_path, contract_path, wiki_files)) and not db_path.is_file():
        return {"nodes": 0, "edges": 0, "wiki_entries": 0, "attempts": 0}

    wiki_docs: list[Mapping[str, Any]] = []
    if wiki_files:
        for wf in wiki_files:
            loaded = _safe_read_json(wf)
            if isinstance(loaded, Mapping) and isinstance(loaded.get("entries"), list):
                wiki_docs.append(loaded)

    # Sync all artifacts AND wiki pages in a single BEGIN IMMEDIATE transaction,
    # updating meta['sync_state'] only after every ingestion succeeds.
    with _open_graph_db(db_path) as conn:
        prev_row = conn.execute("SELECT value FROM meta WHERE key='sync_state'").fetchone()
        prev_state = json.loads(prev_row["value"]) if prev_row else None
        if prev_state != desired_state:
            has_fts = _fts5_available(conn)
            anchor_paths: dict[str, set[str]] = {}
            assertion_to_behavior: dict[str, str] = {}
            req_doc = _safe_read_json(req_path) if req_path else None
            if isinstance(req_doc, Mapping):
                anchor_paths, assertion_to_behavior = _ingest_behavior_requirements(
                    conn, req_doc, has_fts=has_fts
                )
            plan_doc = _safe_read_json(plan_path) if plan_path else None
            if isinstance(plan_doc, Mapping):
                _ingest_development_plan(
                    conn, plan_doc, anchor_paths, assertion_to_behavior, has_fts=has_fts
                )
            contract_doc = _safe_read_json(contract_path) if contract_path else None
            if isinstance(contract_doc, Mapping):
                _ingest_functional_contract(conn, contract_doc, has_fts=has_fts)
            if wiki_docs and (prev_state is None or prev_state.get("wiki") != desired_state["wiki"]):
                _ingest_wiki_pages_conn(conn, wiki_docs, has_fts=has_fts)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('sync_state', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(desired_state, sort_keys=True),),
            )
    return graph_stats(db_path)


def _git_changed_paths(workspace: Path | None, *, limit: int = 16) -> list[str]:
    if workspace is None or not workspace.is_dir() or workspace.is_symlink():
        return []
    if not (workspace / ".git").exists():
        return []
    for args in (
        ["git", "diff", "--name-only", "HEAD~1", "HEAD"],
        ["git", "status", "--porcelain"],
    ):
        try:
            proc = subprocess.run(
                args,
                cwd=workspace,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if proc.returncode != 0:
            continue
        paths: list[str] = []
        for raw in proc.stdout.splitlines():
            line = raw.strip()
            if not line:
                continue
            if args[1] == "status":
                line = line[3:].strip() if len(raw) >= 4 else line
                if " -> " in line:
                    line = line.split(" -> ", 1)[1].strip()
            line = line.strip('"').replace("\\", "/")
            if line and line not in paths:
                paths.append(line)
                if len(paths) >= limit:
                    return paths
        if paths:
            return paths
    return []


def _compute_outcome_delta(
    prev_props: Mapping[str, Any] | None,
    *,
    error_code: str,
    unresolved_assertions: Sequence[str],
    failing_tests: Sequence[str],
) -> str:
    if prev_props is None:
        return "initial"
    prev_err = str(prev_props.get("error_code") or "")
    prev_ua = set(prev_props.get("unresolved_assertions") or ())
    prev_ft = set(prev_props.get("failing_tests") or ())
    cur_ua = set(unresolved_assertions)
    cur_ft = set(failing_tests)
    if prev_err and error_code and prev_err != error_code and not (prev_ua and cur_ua):
        return "new_error"
    if cur_ua == prev_ua and cur_ft == prev_ft and error_code == prev_err:
        return "unchanged"
    if prev_ua and len(cur_ua) < len(prev_ua):
        return "progressed"
    if prev_ft and not cur_ua and not prev_ua and len(cur_ft) < len(prev_ft):
        return "progressed"
    if len(cur_ua) > len(prev_ua) or (not cur_ua and not prev_ua and len(cur_ft) > len(prev_ft)):
        return "regressed"
    if error_code != prev_err:
        return "new_error"
    return "unchanged"


def record_repair_attempt(
    root: Path | str,
    *,
    scope_key: str,
    author_task_id: str,
    author_stage: str,
    author_execution_id: str,
    hypothesis: str = "",
    workspace: Path | None = None,
    error_code: str = "",
    failure_stage: str = "",
    unresolved_assertions: Sequence[str] = (),
    failing_tests: Sequence[str] = (),
    rejection_reason: str = "",
    error_excerpt: str = "",
    touched_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Persist one rejected/failed repair attempt and compute its convergence delta."""
    base = Path(root).resolve()
    db_path = run_graph_path(base)
    scope = str(scope_key or "global")
    ua_list = sorted({str(x) for x in unresolved_assertions if isinstance(x, str) and x.strip()})
    ft_list = sorted({str(x) for x in failing_tests if isinstance(x, str) and x.strip()})
    files = (
        [str(p) for p in touched_paths if isinstance(p, str) and p.strip()][:16]
        if touched_paths is not None
        else _git_changed_paths(workspace, limit=16)
    )
    with _open_graph_db(db_path) as conn:
        has_fts = _fts5_available(conn)
        rows = conn.execute(
            "SELECT node_id, props_json FROM nodes WHERE domain='run' AND kind='attempt'"
        ).fetchall()
        scoped_rows: list[tuple[int, str, dict[str, Any]]] = []
        for r in rows:
            try:
                props = json.loads(r["props_json"])
            except ValueError:
                continue
            if props.get("scope_key") == scope:
                scoped_rows.append((int(props.get("attempt_seq", 0)), r["node_id"], props))
        scoped_rows.sort(key=lambda item: item[0])
        for _, dup_nid, dup_props in scoped_rows:
            if author_execution_id and dup_props.get("author_execution_id") == author_execution_id:
                return dup_props
        prev_seq, _, prev_props = scoped_rows[-1] if scoped_rows else (0, "", None)
        attempt_seq = prev_seq + 1
        delta = _compute_outcome_delta(
            prev_props,
            error_code=str(error_code or ""),
            unresolved_assertions=ua_list,
            failing_tests=ft_list,
        )
        nid = f"attempt:{scope}:{attempt_seq}"
        props = {
            "attempt_seq": attempt_seq,
            "scope_key": scope,
            "author_task_id": str(author_task_id),
            "author_stage": str(author_stage),
            "author_execution_id": str(author_execution_id),
            "hypothesis_summary": str(hypothesis or "")[:400],
            "touched_paths": files,
            "error_code": str(error_code or ""),
            "failure_stage": str(failure_stage or ""),
            "unresolved_assertions": ua_list[:16],
            "failing_tests": ft_list[:16],
            "rejection_reason": str(rejection_reason or "")[:500],
            "error_excerpt": str(error_excerpt or "")[:400],
            "outcome_delta": delta,
        }
        title = f"{author_task_id} #{attempt_seq} ({delta})"
        body = "\n".join(
            part for part in (
                scope, author_task_id, author_stage, props["hypothesis_summary"],
                props["rejection_reason"], props["error_excerpt"], *files, *ua_list, *ft_list,
            ) if part
        )
        _upsert_node(
            conn,
            node_id=nid,
            domain="run",
            kind="attempt",
            title=title,
            body=body,
            props=props,
            has_fts=has_fts,
        )
        _upsert_edge(conn, nid, "targets_task", f"task:{author_task_id}")
        _upsert_edge(conn, nid, "in_scope", f"scope:{scope}")
        for fp in files:
            _upsert_edge(conn, nid, "touched_path", f"file:{fp}")
        for aid in ua_list[:16]:
            _upsert_edge(conn, nid, "rejected_for", f"assertion:{aid}")
        for tid in ft_list[:16]:
            _upsert_edge(conn, nid, "rejected_for", f"test:{tid}")
        if len(scoped_rows) + 1 > MAX_ATTEMPTS_PER_SCOPE:
            for _, old_nid, _ in scoped_rows[: len(scoped_rows) + 1 - MAX_ATTEMPTS_PER_SCOPE]:
                _delete_node(conn, old_nid, has_fts=has_fts)
        return props


def _extract_unresolved_from_report(
    report: Mapping[str, Any] | None,
    contract_doc: Mapping[str, Any] | None = None,
) -> tuple[list[str], list[str]]:
    unresolved_assertions: set[str] = set()
    failing_tests: set[str] = set()
    if not isinstance(report, Mapping):
        return [], []
    assertion_results = report.get("assertion_results")
    if isinstance(assertion_results, Mapping):
        for aid, row in assertion_results.items():
            if not isinstance(row, Mapping) or row.get("status") != "passed":
                unresolved_assertions.add(str(aid))
    case_results = report.get("case_results")
    if isinstance(case_results, Mapping):
        for tid, row in case_results.items():
            status = row.get("status") if isinstance(row, Mapping) else None
            outcome = row.get("test_outcome") if isinstance(row, Mapping) else None
            if status != "passed" or (outcome is not None and outcome != "passed"):
                failing_tests.add(str(tid))
    for tid in (report.get("missing_tests") or ()):
        if isinstance(tid, str) and tid.strip():
            failing_tests.add(tid.strip())
    if isinstance(report.get("required_behavior_assessments"), Mapping):
        for bid, row in report["required_behavior_assessments"].items():
            if isinstance(row, Mapping) and row.get("status") != "passed":
                for aid in (row.get("missing_assertions") or row.get("unresolved_assertions") or ()):
                    if isinstance(aid, str) and aid.strip():
                        unresolved_assertions.add(aid.strip())
                if not (row.get("missing_assertions") or row.get("unresolved_assertions")):
                    unresolved_assertions.add(f"behavior:{bid}")
    if failing_tests and isinstance(contract_doc, Mapping):
        contract = contract_doc.get("contract", contract_doc)
        for beh in (contract.get("behaviors") or () if isinstance(contract, Mapping) else ()):
            if not isinstance(beh, Mapping):
                continue
            for ac in (beh.get("assertion_contracts") or ()):
                if not isinstance(ac, Mapping):
                    continue
                tids = {str(t) for t in (ac.get("test_ids") or ())}
                if tids & failing_tests and isinstance(ac.get("assertion_id"), str):
                    unresolved_assertions.add(ac["assertion_id"])
    return sorted(unresolved_assertions), sorted(failing_tests)


def _tail_text(path: Path, limit: int = _LOG_TAIL_BYTES) -> str:
    if not path.is_file() or path.is_symlink():
        return ""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - limit))
            return fh.read(limit).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _parse_frames_and_symbols(text: str) -> tuple[list[str], list[str]]:
    frames: list[str] = []
    seen_f: set[str] = set()
    for match in _FRAME_RE.finditer(text):
        rel = match.group(1).lstrip("./")
        if rel.startswith("workspace/"):
            rel = rel[len("workspace/"):]
        if rel not in seen_f:
            seen_f.add(rel)
            frames.append(rel)
            if len(frames) >= 12:
                break
    symbols = extract_symbols(text, limit=16)
    return frames, symbols


def correlate_fault(
    root: Path | str,
    *,
    fault_id: str,
    stage_id: str,
    error_code: str = "",
    detail: str = "",
    outputs: Mapping[str, Any] | None = None,
    log_paths: Sequence[Path] = (),
    workspace: Path | None = None,
    scope_key: str = "global",
    command: Any = None,
) -> dict[str, Any]:
    """Deterministically correlate failure logs, contract gaps, graph topology, and recent edits."""
    base = Path(root).resolve()
    sync_run_graph(base, command=command, workspace=workspace)
    db_path = run_graph_path(base)

    contract_doc = (
        (_safe_read_json(workspace / ".modport/functional-contract.json") if workspace else None)
        or _safe_read_json(base / "artifacts" / "functional-contract.lock.json")
    )
    ua_out, ft_out = _extract_unresolved_from_report(outputs, contract_doc)
    unresolved_set = set(ua_out)
    failing_test_set = set(ft_out)

    if stage_id in {"test_execute", "acceptance_build", "client_smoke", "target_build", "artifact_test_execute"}:
        report_doc = _safe_read_json(base / "artifacts" / "target-contract-report.json")
        ua_rep, ft_rep = _extract_unresolved_from_report(report_doc, contract_doc)
        unresolved_set.update(ua_rep)
        failing_test_set.update(ft_rep)
        if not report_doc and outputs and isinstance(outputs.get("artifact_refs"), Mapping):
            ref = outputs["artifact_refs"].get("independent_test_result")
            if isinstance(ref, Mapping) and isinstance(ref.get("path"), str):
                ind_doc = _safe_read_json(base / ref["path"])
                ua_ind, ft_ind = _extract_unresolved_from_report(ind_doc, contract_doc)
                unresolved_set.update(ua_ind)
                failing_test_set.update(ft_ind)

    text_chunks = [str(detail or "")]
    candidate_logs = list(log_paths)
    if stage_id in {"test_execute", "acceptance_build", "client_smoke", "target_build", "artifact_test_execute"}:
        default_log = base / "logs" / "target-contract-tests.log"
        if default_log not in candidate_logs:
            candidate_logs.append(default_log)
    for lp in candidate_logs[:4]:
        chunk = _tail_text(Path(lp))
        if chunk:
            text_chunks.append(chunk)
    frames, symbols = _parse_frames_and_symbols("\n".join(text_chunks))

    recent_edits = _git_changed_paths(workspace, limit=24) if workspace is not None else []
    recent_set = set(recent_edits)

    unresolved_assertions = sorted(unresolved_set)
    failing_tests = sorted(failing_test_set)
    implicated_behaviors: list[str] = []
    implicated_tasks: list[str] = []
    suspect_files: list[str] = []
    prior_failed_attempts = 0
    stagnant_rounds = 0

    with _open_graph_db(db_path) as conn:
        has_fts = _fts5_available(conn)
        f_node = f"fault:{fault_id}"
        seed_nodes: set[str] = set()
        for aid in unresolved_assertions:
            a_node = aid if aid.startswith("behavior:") else f"assertion:{aid}"
            seed_nodes.add(a_node)
            _upsert_edge(conn, f_node, "unresolved_assertion", a_node)
        for tid in failing_tests:
            t_node = f"test:{tid}"
            seed_nodes.add(t_node)
            _upsert_edge(conn, f_node, "failed_test", t_node)
        for frame in frames:
            fl_node = f"file:{frame}"
            seed_nodes.add(fl_node)
            _upsert_edge(conn, f_node, "failed_at_frame", fl_node)
        for sym in symbols:
            _ensure_symbol_edge(conn, f_node, sym, domain="run", has_fts=has_fts)

        if seed_nodes:
            placeholders = ",".join("?" for _ in seed_nodes)
            edge_rows = conn.execute(
                f"SELECT src, rel, dst FROM edges WHERE src IN ({placeholders}) OR dst IN ({placeholders})",
                (*seed_nodes, *seed_nodes),
            ).fetchall()
            beh_set: set[str] = set()
            task_set: set[str] = set()
            for er in edge_rows:
                for endpoint in (er["src"], er["dst"]):
                    if endpoint.startswith("behavior:"):
                        beh_set.add(endpoint.split(":", 1)[1])
                    elif endpoint.startswith("task:"):
                        task_set.add(endpoint.split(":", 1)[1])
            if beh_set:
                b_nodes = [f"behavior:{b}" for b in beh_set]
                b_ph = ",".join("?" for _ in b_nodes)
                for tr in conn.execute(
                    f"SELECT src, dst FROM edges WHERE rel='covers_behavior' AND dst IN ({b_ph})",
                    b_nodes,
                ).fetchall():
                    if tr["src"].startswith("task:"):
                        task_set.add(tr["src"].split(":", 1)[1])
            implicated_behaviors = sorted(beh_set)
            implicated_tasks = sorted(task_set)

        for tid in implicated_tasks:
            _upsert_edge(conn, f_node, "implicates_task", f"task:{tid}")

        for rp in recent_edits:
            if rp in frames or any(rp.endswith("/" + Path(f).name) for f in frames):
                suspect_files.append(rp)
        if not suspect_files and implicated_tasks:
            t_nodes = [f"task:{t}" for t in implicated_tasks]
            t_ph = ",".join("?" for _ in t_nodes)
            for orow in conn.execute(
                f"SELECT dst FROM edges WHERE rel='owns_path' AND src IN ({t_ph})",
                t_nodes,
            ).fetchall():
                owned = orow["dst"].split(":", 1)[1]
                for rp in recent_edits:
                    if rp == owned or rp.startswith(owned.rstrip("/") + "/") or rp in recent_set:
                        if rp not in suspect_files:
                            suspect_files.append(rp)
        if not suspect_files:
            suspect_files = frames[:4]
        for sf in suspect_files[:8]:
            _upsert_edge(conn, f_node, "suspect_recent_edit", f"file:{sf}")

        att_rows = conn.execute(
            "SELECT props_json FROM nodes WHERE domain='run' AND kind='attempt'"
        ).fetchall()
        scoped_attempts: list[dict[str, Any]] = []
        for ar in att_rows:
            try:
                props = json.loads(ar["props_json"])
            except ValueError:
                continue
            if props.get("scope_key") == scope_key:
                scoped_attempts.append(props)
        scoped_attempts.sort(key=lambda x: int(x.get("attempt_seq", 0)))
        prior_failed_attempts = len(scoped_attempts)
        for item in reversed(scoped_attempts):
            if item.get("outcome_delta") in {"unchanged", "regressed"}:
                stagnant_rounds += 1
            else:
                break

        digest = {
            "fault_node": f_node,
            "stage": str(stage_id),
            "error_code": str(error_code or ""),
            "unresolved_assertions": unresolved_assertions[:6],
            "unresolved_assertion_count": len(unresolved_assertions),
            "implicated_behaviors": implicated_behaviors[:4],
            "implicated_tasks": implicated_tasks[:4],
            "suspect_files": suspect_files[:4],
            "stagnant_rounds": stagnant_rounds,
            "prior_failed_attempts": prior_failed_attempts,
        }
        _upsert_node(
            conn,
            node_id=f_node,
            domain="run",
            kind="fault",
            title=f"{stage_id}: {error_code or 'failed'}",
            body="\n".join(
                part for part in (
                    stage_id, error_code, str(detail or "")[:400],
                    *unresolved_assertions, *failing_tests, *frames, *symbols,
                ) if part
            ),
            props=digest,
            has_fts=has_fts,
        )
    return digest


def read_fault_digest(
    root: Path | str,
    *,
    fault_id: str | None = None,
) -> dict[str, Any] | None:
    """Read an existing compact fault digest from ``context-graph.sqlite3`` if present."""
    path = run_graph_path(root)
    if not path.is_file() or path.is_symlink():
        return None
    try:
        with _open_graph_db(path, readonly=True) as conn:
            if fault_id:
                row = conn.execute(
                    "SELECT props_json FROM nodes WHERE node_id = ? AND kind='fault'",
                    (f"fault:{fault_id}",),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT props_json FROM nodes WHERE kind='fault' ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
            if row is None:
                return None
            return json.loads(row["props_json"])
    except (OSError, sqlite3.Error, ValueError):
        return None


def _resolve_seed_ids(conn: sqlite3.Connection, seed_ids: Sequence[str]) -> list[str]:
    prefixes = ("", "assertion:", "behavior:", "task:", "test:", "file:", "symbol:", "fault:", "concept:", "wiki:")
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in list(seed_ids)[:MAX_SEED_IDS]:
        if not isinstance(raw, str) or not raw.strip():
            continue
        token = raw.strip()
        matched: str | None = None
        for prefix in prefixes:
            cand = token if not prefix else prefix + token
            row = conn.execute("SELECT node_id FROM nodes WHERE node_id = ?", (cand,)).fetchone()
            if row is not None:
                matched = str(row["node_id"])
                break
        if matched and matched not in seen:
            seen.add(matched)
            resolved.append(matched)
    return resolved


def _search_fts_seeds(
    conn: sqlite3.Connection,
    query: str,
    *,
    domain: str,
    kinds: Sequence[str],
    limit: int,
) -> list[str]:
    tokens = _FTS_TOKEN_RE.findall(query)
    if not tokens:
        return []
    distinct_tokens: list[str] = []
    for tok in tokens:
        if tok not in distinct_tokens:
            distinct_tokens.append(tok)
        if len(distinct_tokens) >= 12:
            break
    has_fts = _fts5_available(conn)
    if has_fts:
        fts_expr = " OR ".join(f'"{tok}"' for tok in distinct_tokens)
        sql = "SELECT node_id FROM node_fts WHERE node_fts MATCH ?"
        params: list[Any] = [fts_expr]
        if domain != "all":
            sql += " AND domain = ?"
            params.append(domain)
        if kinds:
            ph = ",".join("?" for _ in kinds)
            sql += f" AND kind IN ({ph})"
            params.extend(kinds)
        sql += " ORDER BY bm25(node_fts) LIMIT ?"
        params.append(limit)
        try:
            rows = conn.execute(sql, params).fetchall()
            if rows:
                return [str(r["node_id"]) for r in rows]
        except sqlite3.OperationalError:
            pass
    like_clauses = []
    params = []
    for tok in distinct_tokens[:6]:
        like_clauses.append("(title LIKE ? OR body LIKE ?)")
        pat = f"%{tok}%"
        params.extend([pat, pat])
    sql = "SELECT node_id FROM nodes WHERE (" + " OR ".join(like_clauses) + ")"
    if domain != "all":
        sql += " AND domain = ?"
        params.append(domain)
    if kinds:
        ph = ",".join("?" for _ in kinds)
        sql += f" AND kind IN ({ph})"
        params.extend(kinds)
    sql += " LIMIT ?"
    params.append(limit)
    return [str(r["node_id"]) for r in conn.execute(sql, params).fetchall()]


def query_context_graph(
    db_path: Path | str,
    *,
    query: str | None = None,
    seed_ids: Sequence[str] = (),
    domain: str = "all",
    kinds: Sequence[str] = (),
    hops: int = 1,
    limit: int = 20,
) -> dict[str, Any]:
    """Query the property/edge GraphRAG store via exact seeds and/or FTS5 BM25 + 0..2 hops."""
    if domain not in {"all", "run", "wiki"}:
        raise ValueError("domain must be one of all, run, wiki")
    if type(hops) is not int or not 0 <= hops <= MAX_HOPS:
        raise ValueError(f"hops must be an integer between 0 and {MAX_HOPS}")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be an integer between 1 and {MAX_LIMIT}")
    clean_kinds = [str(k).strip() for k in kinds if isinstance(k, str) and k.strip()]

    path = Path(db_path)
    if not path.is_file():
        return {"seeds": [], "nodes": [], "edges": [], "stats": graph_stats(path), "truncated": False}

    with _open_graph_db(path, readonly=True) as conn:
        seeds: list[str] = []
        seen_seeds: set[str] = set()
        if seed_ids:
            for sid in _resolve_seed_ids(conn, seed_ids):
                if sid not in seen_seeds:
                    seen_seeds.add(sid)
                    seeds.append(sid)
        if isinstance(query, str) and query.strip():
            for sid in _search_fts_seeds(conn, query.strip(), domain=domain, kinds=clean_kinds, limit=limit):
                if sid not in seen_seeds:
                    seen_seeds.add(sid)
                    seeds.append(sid)

        frontier = set(seeds)
        visited = set(seeds)
        collected_edges: list[dict[str, str]] = []
        seen_edges: set[tuple[str, str, str]] = set()
        for _ in range(hops):
            if not frontier:
                break
            ph = ",".join("?" for _ in frontier)
            rows = conn.execute(
                f"SELECT src, rel, dst FROM edges WHERE src IN ({ph}) OR dst IN ({ph})",
                (*frontier, *frontier),
            ).fetchall()
            next_frontier: set[str] = set()
            for r in rows:
                triple = (str(r["src"]), str(r["rel"]), str(r["dst"]))
                if triple not in seen_edges:
                    seen_edges.add(triple)
                    collected_edges.append({"src": triple[0], "rel": triple[1], "dst": triple[2]})
                for endpoint in (triple[0], triple[2]):
                    if endpoint not in visited:
                        visited.add(endpoint)
                        next_frontier.add(endpoint)
            frontier = next_frontier

        nodes_out: list[dict[str, Any]] = []
        kept_ids: set[str] = set()
        if visited:
            ph = ",".join("?" for _ in visited)
            node_rows = conn.execute(
                f"SELECT node_id, domain, kind, title, props_json FROM nodes WHERE node_id IN ({ph})",
                tuple(visited),
            ).fetchall()
            row_by_id = {str(r["node_id"]): r for r in node_rows}
            ordered_ids = [s for s in seeds if s in row_by_id] + sorted(visited - set(seeds))
            for nid in ordered_ids:
                row = row_by_id.get(nid)
                if row is None:
                    continue
                is_seed = nid in seen_seeds
                is_bridge = nid.startswith(_BRIDGE_PREFIXES)
                if not is_seed and domain != "all" and row["domain"] != domain and not is_bridge:
                    continue
                if not is_seed and clean_kinds and row["kind"] not in clean_kinds and not is_bridge:
                    continue
                try:
                    props = json.loads(row["props_json"])
                except ValueError:
                    props = {}
                nodes_out.append({
                    "node_id": nid,
                    "domain": row["domain"],
                    "kind": row["kind"],
                    "title": row["title"],
                    "props": props,
                })
                kept_ids.add(nid)
                if len(nodes_out) >= limit:
                    break

        filtered_edges = [
            e for e in collected_edges
            if e["src"] in kept_ids and e["dst"] in kept_ids
        ][: limit * 4]
        return {
            "seeds": seeds[:limit],
            "nodes": nodes_out,
            "edges": filtered_edges,
            "stats": graph_stats(path),
            "truncated": len(visited) > len(kept_ids),
        }


def prior_repairs_for_report(root: Path | str, *, limit: int = 12) -> list[dict[str, Any]]:
    """Return bounded prior repair attempts sorted chronologically for diagnostic reports."""
    path = run_graph_path(root)
    if not path.is_file() or path.is_symlink():
        return []
    try:
        with _open_graph_db(path, readonly=True) as conn:
            rows = conn.execute(
                "SELECT props_json FROM nodes WHERE domain='run' AND kind='attempt'"
            ).fetchall()
            items: list[dict[str, Any]] = []
            for r in rows:
                try:
                    items.append(json.loads(r["props_json"]))
                except ValueError:
                    continue
            items.sort(key=lambda x: (str(x.get("scope_key", "")), int(x.get("attempt_seq", 0))))
            return items[-limit:]
    except (OSError, sqlite3.Error, ValueError):
        return []


def behavior_context_from_graph(root: Path | str, behavior_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Return source anchors and implicated tasks for each requested ``behavior_id``."""
    path = run_graph_path(root)
    if not behavior_ids or not path.is_file() or path.is_symlink():
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        with _open_graph_db(path, readonly=True) as conn:
            for bid in behavior_ids:
                b_node = f"behavior:{bid}"
                row = conn.execute("SELECT props_json FROM nodes WHERE node_id = ?", (b_node,)).fetchone()
                anchors: list[Any] = []
                if row is not None:
                    try:
                        anchors = list(json.loads(row["props_json"]).get("source_anchors") or ())
                    except ValueError:
                        anchors = []
                tasks = sorted(
                    r["src"].split(":", 1)[1]
                    for r in conn.execute(
                        "SELECT src FROM edges WHERE rel='covers_behavior' AND dst = ?",
                        (b_node,),
                    ).fetchall()
                    if r["src"].startswith("task:")
                )
                out[str(bid)] = {"source_anchors": anchors, "implicated_tasks": tasks}
    except (OSError, sqlite3.Error, ValueError):
        return out
    return out
