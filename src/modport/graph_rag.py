"""Pragmatic SQLite + FTS5 property & edge GraphRAG for ModPort 2.0.0."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
from typing import Any


RUN_GRAPH_RELATIVE = Path("artifacts") / "context-graph.sqlite3"
WIKI_GRAPH_FILENAME = "wiki-graph.sqlite3"
MAX_SEED_IDS = 32
MAX_LIMIT = 64
MAX_HOPS = 2

_SYMBOL_RE = re.compile(
    r"\b(?:[A-Z][A-Za-z0-9_]{3,}|[a-z_][a-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){1,})\b"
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
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_BRIDGE_PREFIXES = ("symbol:", "concept:", "category:", "version_pair:")


def expand_code_tokens(text: str, *, limit: int = 64) -> list[str]:
    """Split dotted/hash/CamelCase identifiers into searchable lexical sub-tokens for FTS5 BM25."""
    if not isinstance(text, str) or not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in re.findall(r"[A-Za-z_][A-Za-z0-9_.#$]*", text):
        cleaned = raw.strip(".#$")
        if not cleaned:
            continue
        for seg in re.split(r"[.#$/_]+", cleaned):
            if len(seg) >= 3 and seg not in _STOPWORDS and seg.lower() not in seen:
                seen.add(seg.lower())
                out.append(seg)
                if len(out) >= limit:
                    return out
            for sub in _CAMEL_SPLIT_RE.findall(seg):
                low = sub.lower()
                if len(low) >= 3 and sub not in _STOPWORDS and low not in seen:
                    seen.add(low)
                    out.append(low)
                    if len(out) >= limit:
                        return out
    return out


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
                        tr_text = f"{tr.get('subject', '')} {tr.get('predicate', '')} {tr.get('object', '')}"
                        body_parts.append(tr_text)
                        expanded = expand_code_tokens(tr_text, limit=32)
                        if expanded:
                            body_parts.append(" ".join(expanded))
            err_sigs = [
                str(s).strip()
                for s in (entry.get("error_signatures") or ())
                if isinstance(s, str) and str(s).strip()
            ]
            if err_sigs:
                body_parts.extend(err_sigs)
            before_pat = str(entry.get("before_pattern") or "").strip()
            after_pat = str(entry.get("after_pattern") or "").strip()
            extra_tokens = expand_code_tokens("\n".join([summary, applicability, migration, *err_sigs]), limit=48)
            if extra_tokens:
                body_parts.append(" ".join(extra_tokens))
            body = "\n".join(part for part in body_parts if part)
            props: dict[str, Any] = {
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
            if isinstance(triples, list) and triples:
                props["triples"] = [
                    {
                        "subject": str(t.get("subject") or "").strip(),
                        "predicate": str(t.get("predicate") or "").strip(),
                        "object": str(t.get("object") or "").strip(),
                    }
                    for t in triples
                    if isinstance(t, Mapping) and t.get("subject") and t.get("predicate") and t.get("object")
                ]
            if err_sigs:
                props["error_signatures"] = err_sigs
            if before_pat:
                props["before_pattern"] = before_pat
            if after_pat:
                props["after_pattern"] = after_pat
            if isinstance(entry.get("applies_to"), Mapping):
                props["applies_to"] = dict(entry["applies_to"])
            elif isinstance(page.get("applies_to"), Mapping):
                props["applies_to"] = dict(page["applies_to"])
            if isinstance(entry.get("corroborations"), int):
                props["corroborations"] = int(entry["corroborations"])
            if isinstance(entry.get("confidence"), str):
                props["confidence"] = entry["confidence"]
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
            sym_chunks = [entry_id, summary, applicability, migration, *err_sigs]
            if isinstance(triples, list):
                for tr in triples:
                    if isinstance(tr, Mapping):
                        sym_chunks.append(str(tr.get("subject") or "").replace("#", "."))
                        sym_chunks.append(str(tr.get("object") or "").replace("#", "."))
            sym_source = "\n".join(sym_chunks)
            for sym in extract_symbols(sym_source, limit=24):
                _ensure_symbol_edge(conn, nid, sym, domain="wiki", has_fts=has_fts)
                if "." in sym:
                    leaf = sym.rsplit(".", 1)[-1]
                    if len(leaf) >= 4 and leaf not in _STOPWORDS:
                        _ensure_symbol_edge(conn, nid, leaf, domain="wiki", has_fts=has_fts)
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
                        body=" ".join([subj, *expand_code_tokens(subj, limit=16)]),
                        props={"name": subj},
                        has_fts=has_fts,
                    )
                    _upsert_node(
                        conn,
                        node_id=obj_id,
                        domain="wiki",
                        kind="concept",
                        title=obj,
                        body=" ".join([obj, *expand_code_tokens(obj, limit=16)]),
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


def _ingest_development_plan(
    conn: sqlite3.Connection,
    doc: Mapping[str, Any],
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


def sync_run_graph(
    root: Path | str, command: Any = None, *, workspace: Path | str | None = None
) -> dict[str, int]:
    """Incrementally sync Run development plan and Wiki artifacts into ``context-graph.sqlite3``."""
    base = Path(root).resolve()
    ws = Path(workspace).resolve() if workspace is not None else None
    db_path = run_graph_path(base)
    ws_plan = ((ws / ".modport/in/development-plan.json", ws / ".modport/out/development-plan.json", ws / ".modport/development-plan.json") if ws else ())
    plan_path = _candidate_artifact_path(base, command, "development_plan", (*ws_plan, base / "artifacts/development-plan.json"))
    wiki_pages_dir = base / "artifacts" / "wiki" / "pages"
    wiki_files: list[Path] = []
    if wiki_pages_dir.is_dir() and not wiki_pages_dir.is_symlink():
        wiki_files = sorted(
            p for p in wiki_pages_dir.glob("*.json")
            if p.is_file() and not p.is_symlink()
        )
    desired_state = {
        "plan": [str(plan_path), _file_stat_token(plan_path)] if plan_path else None,
        "wiki": [[p.name, _file_stat_token(p)] for p in wiki_files],
    }
    if not any((plan_path, wiki_files)) and not db_path.is_file():
        return {"nodes": 0, "edges": 0, "wiki_entries": 0, "attempts": 0}

    wiki_docs: list[Mapping[str, Any]] = []
    if wiki_files:
        for wf in wiki_files:
            loaded = _safe_read_json(wf)
            if isinstance(loaded, Mapping) and isinstance(loaded.get("entries"), list):
                wiki_docs.append(loaded)

    with _open_graph_db(db_path) as conn:
        prev_row = conn.execute("SELECT value FROM meta WHERE key='sync_state'").fetchone()
        prev_state = json.loads(prev_row["value"]) if prev_row else None
        if prev_state != desired_state:
            has_fts = _fts5_available(conn)
            plan_doc = _safe_read_json(plan_path) if plan_path else None
            if isinstance(plan_doc, Mapping):
                _ingest_development_plan(conn, plan_doc, has_fts=has_fts)
            if wiki_docs and (prev_state is None or prev_state.get("wiki") != desired_state["wiki"]):
                _ingest_wiki_pages_conn(conn, wiki_docs, has_fts=has_fts)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('sync_state', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(desired_state, sort_keys=True),),
            )
    return graph_stats(db_path)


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
    for extra in expand_code_tokens(query, limit=16):
        if extra not in tokens:
            tokens.append(extra)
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


_IMPORT_LINE_RE = re.compile(r"^\s*import\s+(?:static\s+)?([A-Za-z_][A-Za-z0-9_.*]*)\s*;?", re.MULTILINE)
_METHOD_CALL_RE = re.compile(r"\.([a-z][A-Za-z0-9_]{3,})\s*\(")
_ANNOTATION_USE_RE = re.compile(r"@([A-Z][A-Za-z0-9_.]{2,})")


def _path_matches_patterns(rel_posix: str, patterns: Sequence[str]) -> bool:
    import fnmatch

    for raw in patterns:
        pat = str(raw or "").strip().lstrip("./")
        if not pat:
            continue
        if pat in {"*", "**", "**/*"} or rel_posix == pat:
            return True
        if pat.endswith("/**") and (rel_posix == pat[:-3] or rel_posix.startswith(pat[:-2])):
            return True
        if fnmatch.fnmatch(rel_posix, pat):
            return True
    return False


def match_wiki_pitfalls_for_unit(
    db_path: Path | str,
    *,
    workspace: Path | str | None = None,
    owned_paths: Sequence[str] = ("**",),
    compiler_errors: Sequence[Any] = (),
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Zero-turn deterministic matcher: intersect source AST/imports & compiler errors with Wiki SPO entries."""
    path = Path(db_path)
    if not path.is_file() or path.is_symlink() or limit < 1:
        return []

    source_symbols: set[str] = set()
    method_tokens: set[str] = set()
    error_lines: list[str] = []

    if workspace is not None:
        ws = Path(workspace)
        if ws.is_dir() and not ws.is_symlink():
            patterns = [str(p) for p in owned_paths if isinstance(p, str) and p.strip()] or ["**"]
            excluded = {".git", ".gradle", ".modport", "build", "out", "target", "run", "runs"}
            scanned_files = 0
            for candidate in sorted(ws.rglob("*")):
                if scanned_files >= 60:
                    break
                if candidate.is_symlink() or not candidate.is_file() or candidate.suffix not in {".java", ".kt", ".toml", ".json"}:
                    continue
                rel_parts = candidate.relative_to(ws).parts
                if any(part in excluded for part in rel_parts):
                    continue
                rel_posix = candidate.relative_to(ws).as_posix()
                if not _path_matches_patterns(rel_posix, patterns):
                    continue
                try:
                    raw_text = candidate.read_text(encoding="utf-8", errors="replace")[:96_000]
                except OSError:
                    continue
                scanned_files += 1
                if candidate.suffix in {".java", ".kt"}:
                    for imp in _IMPORT_LINE_RE.findall(raw_text):
                        clean_imp = imp.rstrip(".*")
                        source_symbols.add(clean_imp)
                        leaf = clean_imp.rsplit(".", 1)[-1]
                        if len(leaf) >= 3 and leaf not in _STOPWORDS:
                            source_symbols.add(leaf)
                    for ann in _ANNOTATION_USE_RE.findall(raw_text):
                        source_symbols.add(ann)
                        source_symbols.add(f"@{ann}")
                        leaf = ann.rsplit(".", 1)[-1]
                        source_symbols.add(leaf)
                        source_symbols.add(f"@{leaf}")
                    for mname in _METHOD_CALL_RE.findall(raw_text):
                        if len(mname) >= 5:
                            method_tokens.add(mname)
                for sym in extract_symbols(raw_text, limit=32):
                    source_symbols.add(sym)
                    if "." in sym:
                        leaf = sym.rsplit(".", 1)[-1]
                        if len(leaf) >= 4 and leaf not in _STOPWORDS:
                            source_symbols.add(leaf)

    for item in list(compiler_errors)[:80]:
        if isinstance(item, str) and item.strip():
            line = item.strip()
        elif isinstance(item, Mapping):
            line = " ".join(
                str(item.get(k) or "").strip()
                for k in ("summary", "message", "detail", "match", "symbol")
                if item.get(k)
            ).strip()
        else:
            continue
        if line:
            error_lines.append(line)
            for sym in extract_symbols(line, limit=12):
                source_symbols.add(sym)
                if "." in sym:
                    source_symbols.add(sym.rsplit(".", 1)[-1])
            for m_sym in re.findall(r"\bmethod\s+([A-Za-z_][A-Za-z0-9_]*)", line):
                method_tokens.add(m_sym)

    if not (source_symbols or method_tokens or error_lines):
        return []

    lower_errors = "\n".join(error_lines).lower()
    lower_symbols = {s.lower() for s in source_symbols}
    lower_methods = {m.lower() for m in method_tokens}

    scored: list[tuple[int, int, str, dict[str, Any]]] = []
    try:
        with _open_graph_db(path, readonly=True) as conn:
            rows = conn.execute(
                "SELECT node_id, title, props_json FROM nodes WHERE domain='wiki' AND kind='wiki_entry'"
            ).fetchall()
    except (OSError, sqlite3.Error, ValueError):
        return []

    for row in rows:
        try:
            props = json.loads(row["props_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(props, Mapping):
            continue
        score = 0
        matched_on: list[str] = []
        triples = props.get("triples") if isinstance(props.get("triples"), list) else []
        for tr in triples:
            if not isinstance(tr, Mapping):
                continue
            subj = str(tr.get("subject") or "").strip()
            if not subj:
                continue
            subj_low = subj.lower()
            if subj_low in lower_symbols:
                score += 12
                matched_on.append(f"subject:{subj}")
                continue
            if "#" in subj:
                cls_part, meth_part = subj.split("#", 1)
                meth_clean = meth_part.split("(", 1)[0].strip().lower()
                cls_leaf = cls_part.rsplit(".", 1)[-1].strip().lower()
                if cls_leaf in lower_symbols and meth_clean in lower_methods:
                    score += 11
                    matched_on.append(f"member:{subj}")
                    continue
                if meth_clean and len(meth_clean) >= 7 and meth_clean in lower_methods:
                    score += 6
                    matched_on.append(f"method:{meth_clean}")
                    continue
            leaf = re.split(r"[.#]", subj)[-1].lstrip("@").strip()
            if len(leaf) >= 4 and leaf not in _STOPWORDS and leaf.lower() in lower_symbols:
                score += 7
                matched_on.append(f"symbol:{leaf}")

        for sig in props.get("error_signatures") or ():
            if isinstance(sig, str) and sig.strip() and lower_errors:
                sig_clean = sig.strip().lower()
                if sig_clean in lower_errors:
                    score += 10
                    matched_on.append(f"error:{sig.strip()[:80]}")

        if score <= 0:
            # Fallback check: entry title/applicability symbols
            entry_syms = extract_symbols(
                f"{props.get('entry_id', '')} {row['title']} {props.get('applicability', '')}",
                limit=8,
            )
            for es in entry_syms:
                if es.lower() in lower_symbols:
                    score += 4
                    matched_on.append(f"symbol:{es}")
                    break

        if score <= 0:
            continue

        corr = int(props.get("corroborations") or 1)
        entry_id = str(props.get("entry_id") or row["node_id"])
        card: dict[str, Any] = {
            "id": entry_id,
            "category": str(props.get("category") or "general"),
            "summary": str(row["title"] or entry_id)[:280],
            "migration": str(props.get("migration") or "")[:480],
            "matched_on": matched_on[:4],
        }
        if triples:
            card["triples"] = triples[:6]
        if props.get("error_signatures"):
            card["error_signatures"] = list(props["error_signatures"])[:4]
        if props.get("before_pattern"):
            card["before_pattern"] = str(props["before_pattern"])[:600]
        if props.get("after_pattern"):
            card["after_pattern"] = str(props["after_pattern"])[:600]
        scored.append((score, corr, entry_id, card))

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [item[3] for item in scored[: min(limit, 16)]]
