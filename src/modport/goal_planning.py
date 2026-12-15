"""Deterministic unit goal projection (@step goal_prepare) and task ownership matchers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import functools
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any

from dispatcher_sdk.workflows import StepContext


def _unwrap_map(val: Any) -> dict[str, Any]:
    data = getattr(val, "data", val)
    return dict(data) if isinstance(data, Mapping) else {}


def relative_path(value: Any) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise ValueError("goal path must be a nonempty relative POSIX path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(p in {"", ".", ".."} for p in value.split("/")):
        raise ValueError("unsafe goal path")
    return value


@functools.lru_cache(maxsize=4096)
def parse_segment_glob_tokens(
    seg: str,
    *,
    strict: bool = False,
) -> tuple[str | tuple[bool, frozenset[str]], ...] | None:
    tokens: list[str | tuple[bool, frozenset[str]]] = []
    i, n = 0, len(seg)
    while i < n:
        ch = seg[i]
        if ch == "*":
            if not tokens or tokens[-1] != "*":
                tokens.append("*")
            i += 1
        elif ch == "?":
            tokens.append((True, frozenset()))
            i += 1
        elif ch == "[":
            j = seg.find("]", i + 1)
            if j == -1:
                if strict:
                    raise ValueError(f"unclosed character class '[' in owned_paths pattern {seg!r}")
                tokens.append((False, frozenset({"["})))
                i += 1
            else:
                inner = seg[i + 1 : j]
                neg = inner.startswith(("!", "^"))
                body = inner[1:] if neg else inner
                if not body or "/" in body:
                    if strict:
                        raise ValueError(f"empty or invalid character class in owned_paths pattern {seg!r}")
                    return None
                chars: set[str] = set()
                k = 0
                while k < len(body):
                    if k + 2 < len(body) and body[k + 1] == "-":
                        lo, hi = ord(body[k]), ord(body[k + 2])
                        if lo > hi:
                            if strict:
                                raise ValueError(f"reversed character range in owned_paths pattern {seg!r}")
                            return None
                        chars.update(chr(c) for c in range(lo, hi + 1) if chr(c) != "/")
                        k += 3
                    else:
                        if body[k] != "/":
                            chars.add(body[k])
                        k += 1
                if not neg and not chars:
                    if strict:
                        raise ValueError(f"empty character class in owned_paths pattern {seg!r}")
                    return None
                tokens.append((neg, frozenset(chars)))
                i = j + 1
        else:
            tokens.append((False, frozenset({ch})))
            i += 1
    return tuple(tokens)


@functools.lru_cache(maxsize=8192)
def segment_glob_matches(seg_pat: str, concrete_seg: str) -> bool:
    if not concrete_seg or "/" in concrete_seg:
        return False
    tokens = parse_segment_glob_tokens(seg_pat, strict=False)
    if tokens is None:
        return False
    nt, nc = len(tokens), len(concrete_seg)
    dp = [False] * (nc + 1)
    dp[0] = True
    for tok in tokens:
        if tok == "*":
            seen = False
            for j in range(nc + 1):
                if dp[j]:
                    seen = True
                elif seen:
                    dp[j] = True
        else:
            neg, chars = tok
            nxt = [False] * (nc + 1)
            for j in range(nc):
                if dp[j]:
                    c = concrete_seg[j]
                    if (c not in chars) if neg else (c in chars):
                        nxt[j + 1] = True
            dp = nxt
    return dp[nc]


def _collapse_globstar_seq(seq: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    for item in seq:
        if item == "**" and out and out[-1] == "**":
            continue
        out.append(item)
    return tuple(out)


def _expand_intrasegment_globstars(raw_part: str, *, strict: bool = False) -> list[tuple[str, ...]]:
    part = re.sub(r"\*{3,}", "**", raw_part)
    if part == "**":
        return [("**",)]
    if "**" not in part:
        if parse_segment_glob_tokens(part, strict=strict) is None:
            return []
        return [(part,)]
    chunks = part.split("**")
    if strict and len(chunks) > 4:
        raise ValueError(f"excessive '**' wildcards in single path segment {raw_part!r}")
    if len(chunks) > 4:
        chunks = [chunks[0], "*".join(chunks[1:-1]), chunks[-1]]
    gaps = len(chunks) - 1
    results: list[tuple[str, ...]] = []
    for mask in range(1 << gaps):
        seq: list[str] = []
        cur = chunks[0]
        for g in range(gaps):
            if (mask >> g) & 1:
                seq.append(cur + "*")
                seq.append("**")
                cur = "*" + chunks[g + 1]
            else:
                cur = cur + "*" + chunks[g + 1]
        seq.append(cur)
        valid = True
        norm_seq: list[str] = []
        for s in seq:
            if s == "**":
                norm_seq.append("**")
            else:
                s_clean = re.sub(r"\*{2,}", "*", s)
                if parse_segment_glob_tokens(s_clean, strict=strict) is None:
                    valid = False
                    break
                norm_seq.append(s_clean)
        if valid:
            collapsed = _collapse_globstar_seq(norm_seq)
            if collapsed not in results:
                results.append(collapsed)
    return results


MAX_OWNED_PATTERN_BRANCHES = 64


@functools.lru_cache(maxsize=4096)
def compile_owned_pattern_branches(raw_pattern: str, *, strict: bool = False) -> tuple[tuple[str, ...], ...]:
    norm = str(raw_pattern).replace("\\", "/").strip("/")
    if not norm:
        return ()
    has_glob = any(c in norm for c in ("*", "?", "["))
    if not has_glob:
        return (tuple([*norm.split("/"), "**"]),)
    trailing_globstar = norm.endswith("/**")
    core = norm[:-3] if trailing_globstar else norm
    raw_parts = [p for p in core.split("/") if p] if core else []
    branches: list[tuple[str, ...]] = [()]
    for raw_part in raw_parts:
        alts = _expand_intrasegment_globstars(raw_part, strict=strict)
        if not alts:
            return ()
        if len(alts) > 1 and len(branches) * len(alts) > MAX_OWNED_PATTERN_BRANCHES:
            if strict:
                raise ValueError(f"excessive intrasegment '**' combinations in owned_paths pattern {raw_pattern!r}")
            alts = [("**",)]
        next_branches: list[tuple[str, ...]] = []
        for prefix in branches:
            for alt in alts:
                cand = _collapse_globstar_seq((*prefix, *alt))
                if cand not in next_branches:
                    next_branches.append(cand)
        branches = next_branches
    if trailing_globstar:
        branches = list(dict.fromkeys(_collapse_globstar_seq((*b, "**")) for b in branches))
    return tuple(b for b in branches if b)


def _branch_matches_segments(branch: tuple[str, ...], segs: Sequence[str]) -> bool:
    nb, ns = len(branch), len(segs)
    dp = [False] * (ns + 1)
    dp[0] = True
    for pat in branch:
        if pat == "**":
            seen = False
            for j in range(ns + 1):
                if dp[j]:
                    seen = True
                elif seen:
                    dp[j] = True
        else:
            nxt = [False] * (ns + 1)
            for j in range(ns):
                if dp[j] and segment_glob_matches(pat, segs[j]):
                    nxt[j + 1] = True
            dp = nxt
    return dp[ns]


def matches_owned_pattern(rel_path: str, pattern: str) -> bool:
    path = relative_path(rel_path)
    if not isinstance(pattern, str):
        return False
    branches = compile_owned_pattern_branches(pattern, strict=False)
    if not branches:
        return False
    segs = path.split("/")
    return any(_branch_matches_segments(b, segs) for b in branches)


def bound_path_list(paths: Sequence[str], *, max_items: int = 64, max_bytes: int = 6144) -> tuple[list[str], bool]:
    """Return a handle-safe path preview list and whether truncation occurred."""
    items = list(paths)
    limit = max(1, int(max_items)) if items else 0
    preview = items[:limit]
    while len(preview) > 1 and len(json.dumps(preview, ensure_ascii=False).encode("utf-8")) > max_bytes:
        preview = preview[: max(1, len(preview) // 2)]
    return preview, len(preview) < len(items)


_DIAG_HEADER_RE = re.compile(
    r"^[ \t]*(?:e:\s*)?(?:file://)?(?P<path>[^\s:\r\n]+\.(?:java|kt|scala|groovy)):(?P<line>\d+)(?::\d+)?(?:\s*:)?\s*(?:error:|Unresolved reference|Type mismatch|Cannot|Val cannot|Var cannot|Overload resolution|Too many arguments|No value passed|Conflicting overloads)[^\r\n]*"
)
_OTHER_SECTION_RE = re.compile(
    r"^[ \t]*(?:>\s*Task\s+:|FAILURE:|BUILD FAILED|\*\s+What went wrong:|\*\s+Try:|Note:|\d+\s+errors?\b|\d+\s+warnings?\b|[ew]:\s+|[^\s:\r\n]+\.(?:java|kt|scala|groovy):\d+(?::\d+)?:\s*(?:warning|note):)"
)


def _normalize_diag_rel_path(raw_path: str, workspace: Path | None = None) -> str | None:
    norm = raw_path.replace("\\", "/").strip()
    if norm.startswith("file://"):
        norm = norm[len("file://"):]
    if workspace is not None:
        ws_prefix = workspace.resolve().as_posix().rstrip("/") + "/"
        if norm.startswith(ws_prefix):
            norm = norm[len(ws_prefix):]
    if norm.startswith("/workspace/"):
        norm = norm[len("/workspace/"):]
    elif norm.startswith("/"):
        src_idx = norm.find("/src/")
        if src_idx != -1:
            norm = norm[src_idx + 1:]
        else:
            norm = norm.lstrip("/")
    norm = norm.lstrip("./") if norm.startswith("./") else norm
    try:
        return relative_path(norm)
    except ValueError:
        return None


def slice_unit_compiler_diagnostics(
    log_text: str,
    owned_patterns: Sequence[str],
    *,
    workspace: Path | None = None,
    max_chars: int = 12000,
) -> dict[str, Any]:
    """Extract full multi-line javac/kotlinc error blocks matching ``owned_patterns``."""
    patterns = [str(p).strip() for p in (owned_patterns or ()) if str(p).strip()]
    if not log_text or not patterns:
        return {"owned_error_count": 0, "other_error_count": 0, "owned_blocks": [], "truncated": False}

    lines = log_text.splitlines()
    owned_count = 0
    other_count = 0
    all_owned_blocks: list[str] = []
    seen_blocks: set[str] = set()

    idx = 0
    n_lines = len(lines)
    while idx < n_lines:
        line = lines[idx]
        m = _DIAG_HEADER_RE.match(line)
        if m is None:
            idx += 1
            continue
        rel = _normalize_diag_rel_path(m.group("path"), workspace)
        block_lines = [line.rstrip()]
        idx += 1
        cont_limit = 12
        while idx < n_lines and len(block_lines) <= cont_limit:
            nxt = lines[idx]
            if _DIAG_HEADER_RE.match(nxt) or _OTHER_SECTION_RE.match(nxt):
                break
            if not nxt.strip():
                break
            block_lines.append(nxt.rstrip())
            idx += 1

        is_owned = rel is not None and any(matches_owned_pattern(rel, pat) for pat in patterns)
        if is_owned:
            owned_count += 1
            block_str = "\n".join(block_lines)
            if block_str not in seen_blocks:
                seen_blocks.add(block_str)
                all_owned_blocks.append(block_str)
        else:
            other_count += 1

    kept_blocks: list[str] = []
    used_chars = 0
    truncated = False
    eff_cap = max(256, int(max_chars))
    for blk in all_owned_blocks:
        sep = 1 if kept_blocks else 0
        if used_chars + sep + len(blk) <= eff_cap:
            kept_blocks.append(blk)
            used_chars += sep + len(blk)
        else:
            truncated = True
            if not kept_blocks:
                kept_blocks.append(blk[:eff_cap])
            break

    return {
        "owned_error_count": owned_count,
        "other_error_count": other_count,
        "owned_blocks": kept_blocks,
        "truncated": truncated,
    }


def slice_deterministic_hints_for_paths(
    hints_or_inv: Mapping[str, Any] | None,
    owned_patterns: Sequence[str],
    *,
    workspace: Path | None = None,
    max_items: int = 80,
    max_bytes: int = 10000,
) -> dict[str, Any]:
    """Slice bounded scan findings and @Mixin target mismatches matching ``owned_patterns``."""
    doc = dict(hints_or_inv) if isinstance(hints_or_inv, Mapping) else {}
    patterns = [str(p).strip() for p in (owned_patterns or ()) if str(p).strip()]
    match_all = "**" in patterns

    if "issues" in doc and isinstance(doc.get("issues"), list):
        scan_complete = bool(doc.get("source_scan_complete", True))
        missing_kinds = [str(k) for k in (doc.get("missing_skill_kinds") or ())]
        msum = doc.get("mixin_target_check_summary")
        mixin_complete = bool(msum.get("complete", True)) if isinstance(msum, Mapping) else True
        raw_items: list[dict[str, Any]] = [
            dict(row)
            for row in doc["issues"]
            if isinstance(row, Mapping) and row.get("kind") in {"mixin_target_mismatch", "scan_finding"}
        ]
    else:
        scan_complete = bool(doc.get("scan_complete", False))
        missing_kinds = [str(k) for k in (doc.get("missing_skill_kinds") or ())]
        mtc = doc.get("mixin_target_check") if isinstance(doc.get("mixin_target_check"), Mapping) else {}
        mixin_complete = bool(mtc.get("mixin_check_complete", True))
        raw_items = []
        for mm in mtc.get("mismatches") or ():
            if isinstance(mm, Mapping):
                raw_items.append({
                    "kind": "mixin_target_mismatch",
                    "mismatch_kind": mm.get("mismatch_kind"),
                    "path": mm.get("path"),
                    "line": mm.get("line"),
                    "target_class": mm.get("target_class"),
                    "summary": mm.get("summary"),
                    "recommendation": mm.get("recommendation"),
                })
        for sf in doc.get("scan_findings") or ():
            if isinstance(sf, Mapping):
                raw_items.append({
                    "kind": "scan_finding",
                    "rule_id": sf.get("rule_id"),
                    "path": sf.get("path"),
                    "line": sf.get("line"),
                    "match": sf.get("match"),
                    "summary": sf.get("rule_summary") or sf.get("match") or sf.get("rule_id"),
                    "recommendation": sf.get("recommendation"),
                })

    raw_items.sort(key=lambda row: (0 if row.get("kind") == "mixin_target_mismatch" else 1, str(row.get("path") or ""), int(row.get("line") or 0)))

    matched: list[dict[str, Any]] = []
    for row in raw_items:
        raw_path = str(row.get("path") or "").strip()
        if match_all:
            norm_path = (_normalize_diag_rel_path(raw_path, workspace) or raw_path) if raw_path else ""
        else:
            if not raw_path or not patterns:
                continue
            norm_path = _normalize_diag_rel_path(raw_path, workspace) or ""
            if not norm_path or not any(matches_owned_pattern(norm_path, pat) for pat in patterns):
                continue
        entry: dict[str, Any] = {
            "kind": str(row.get("kind") or "hint"),
            "path": norm_path,
            "line": row.get("line"),
            "summary": str(row.get("summary") or "")[:240],
        }
        if row.get("recommendation"):
            entry["recommendation"] = str(row["recommendation"])[:300]
        if row.get("target_class"):
            entry["target_class"] = str(row["target_class"])
        if row.get("mismatch_kind"):
            entry["mismatch_kind"] = str(row["mismatch_kind"])
        if row.get("rule_id"):
            entry["rule_id"] = str(row["rule_id"])
        matched.append(entry)

    kept: list[dict[str, Any]] = []
    eff_items = max(1, int(max_items))
    eff_bytes = max(512, int(max_bytes))
    used_bytes = 2
    truncated = False
    for entry in matched:
        if len(kept) >= eff_items:
            truncated = True
            break
        encoded_len = len(json.dumps(entry, ensure_ascii=False).encode("utf-8")) + (1 if kept else 0)
        if kept and used_bytes + encoded_len > eff_bytes:
            truncated = True
            break
        kept.append(entry)
        used_bytes += encoded_len

    return {
        "scan_complete": scan_complete,
        "missing_skill_kinds": missing_kinds,
        "mixin_check_complete": mixin_complete,
        "owned_hint_count": len(matched),
        "hints": kept,
        "truncated": truncated,
    }


def build_unit_goal_doc(
    ws: Path,
    *,
    plan_doc: Mapping[str, Any],
    unit: str,
    inv_doc: Mapping[str, Any] | None = None,
    dep_summaries: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Project one unit's ownership, initial compiler errors, deterministic hints, and topology diagnostics."""
    tasks = plan_doc.get("tasks") if isinstance(plan_doc.get("tasks"), list) else []
    matched = next((dict(t) for t in tasks if isinstance(t, Mapping) and str(t.get("id")) == str(unit)), None)
    if matched is None:
        raise ValueError(f"unit {unit!r} not present in normalized development plan")
    owned = [str(p) for p in (matched.get("owned_paths") or ()) if str(p).strip()] or ["src/main/**"]
    acceptance = [str(a) for a in (matched.get("acceptance") or ()) if str(a).strip()]
    checks = list(matched.get("validation_checks") or matched.get("checks") or ())
    initial_compile_errors: list[dict[str, Any]] = []
    if inv_doc is None:
        inv_file = ws / ".modport/in/migration-inventory.json"
        if inv_file.is_file():
            loaded = json.loads(inv_file.read_text(encoding="utf-8"))
            if isinstance(loaded, Mapping):
                inv_doc = loaded
    raw_issues = inv_doc.get("issues") if isinstance(inv_doc, Mapping) else None
    if isinstance(raw_issues, list):
        for issue in raw_issues:
            if not isinstance(issue, Mapping) or issue.get("kind") != "compiler_error":
                continue
            rel = _normalize_diag_rel_path(str(issue.get("path") or ""), ws)
            if rel is not None and any(matches_owned_pattern(rel, pat) for pat in owned):
                initial_compile_errors.append(
                    {
                        "path": rel,
                        "line": issue.get("line"),
                        "summary": str(issue.get("summary") or ""),
                    }
                )
    deterministic_hints = slice_deterministic_hints_for_paths(inv_doc, owned, workspace=ws)
    topology_warnings: list[str] = []
    topo_doc = plan_doc.get("topology") if isinstance(plan_doc, Mapping) else None
    if isinstance(topo_doc, Mapping):
        uid_s = str(unit)
        for item in (topo_doc.get("missing_upstream_dependencies") or ()):
            if isinstance(item, Mapping) and str(item.get("unit")) == uid_s:
                dep_u = str(item.get("missing_dependency") or "")
                refs = int(item.get("import_refs") or 0)
                topology_warnings.append(
                    f"Unit {uid_s!r} imports {refs} symbol(s) from sibling unit {dep_u!r} (not listed in upstream dependencies); report cross-unit signature mismatches in external_blockers."
                )
        for pair in (topo_doc.get("cyclic_import_pairs") or ()):
            if isinstance(pair, Mapping) and uid_s in [str(x) for x in (pair.get("units") or ())]:
                topology_warnings.append(
                    f"Mutual cross-unit imports exist across {pair.get('units')!r}; preserve public signatures or record external_blockers."
                )
    return {
        "schema_version": 1,
        "task_id": str(unit),
        "objective": str(matched.get("objective") or f"Migrate unit {unit}"),
        "owned_paths": owned,
        "dependencies": [str(d) for d in (matched.get("dependencies") or ())],
        "dependency_outputs": [dict(d) for d in dep_summaries],
        "acceptance": acceptance,
        "checks": checks,
        "initial_compile_errors": initial_compile_errors,
        "deterministic_hints": deterministic_hints,
        "topology_warnings": topology_warnings,
        "acceptance_report": ".modport/goal-reports/report.json",
    }
