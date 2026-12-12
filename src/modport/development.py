"""Deterministic development plan normalization (@step implementation) and GitStore integration (@step development_integrate)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import json
from pathlib import Path, PurePosixPath
import re
import shutil
from typing import Any

from dispatcher_sdk.workflows import StepContext

from .goal_planning import bound_path_list, matches_owned_pattern
from .triad_contracts import triad_step

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")
MAX_PLAN_DAG_DEPTH = 3
_JVM_PKG_RE = re.compile(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;?", re.MULTILINE)
_JVM_IMPORT_RE = re.compile(
    r"^\s*import\s+(?P<static>static\s+)?(?P<target>[A-Za-z_][A-Za-z0-9_.]*(?:\.\*)?)\s*(?:as\s+[A-Za-z_][A-Za-z0-9_]*\s*)?;?",
    re.MULTILINE,
)
_SCAN_SKIP_DIRS = frozenset({".git", ".gradle", ".modport", "build", "out", "run", "runs", "__pycache__"})


def _unwrap_map(val: Any) -> dict[str, Any]:
    data = getattr(val, "data", val)
    return dict(data) if isinstance(data, Mapping) else {}


def _path(value: Any, *, shared: bool = False) -> str:
    if (
        not isinstance(value, str) or not value or "\\" in value
        or any(ord(c) < 32 for c in value) or "\ufffd" in value
    ):
        raise ValueError("unsafe owned path")
    path = PurePosixPath(value)
    parts = value.rstrip("/").split("/")
    if path.is_absolute() or any(p in ("", ".", "..", ".git") for p in parts) or ":" in parts[0]:
        raise ValueError("owned paths must be contained relative paths")
    if not shared and parts[0] == ".modport" and (len(parts) < 2 or parts[1] != "tests"):
        raise ValueError("only .modport/tests may be owned by a coder")
    return "/".join(parts)


def _parse_char_glob_tokens(seg: str) -> list[str | tuple[bool, frozenset[str]]]:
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
                tokens.append((False, frozenset({"["})))
                i += 1
            else:
                inner = seg[i + 1 : j]
                neg = inner.startswith(("!", "^"))
                if neg:
                    inner = inner[1:]
                chars: set[str] = set()
                k = 0
                while k < len(inner):
                    if k + 2 < len(inner) and inner[k + 1] == "-":
                        lo, hi = ord(inner[k]), ord(inner[k + 2])
                        if lo <= hi:
                            chars.update(chr(c) for c in range(lo, hi + 1) if chr(c) != "/")
                        k += 3
                    else:
                        if inner[k] != "/":
                            chars.add(inner[k])
                        k += 1
                tokens.append((neg, frozenset(chars)))
                i = j + 1
        else:
            tokens.append((False, frozenset({ch})))
            i += 1
    return tokens


def _char_tokens_overlap(t1: tuple[bool, frozenset[str]], t2: tuple[bool, frozenset[str]]) -> bool:
    neg1, s1 = t1
    neg2, s2 = t2
    if not neg1 and not neg2:
        return bool(s1 & s2)
    if not neg1 and neg2:
        return bool(s1 - s2)
    if neg1 and not neg2:
        return bool(s2 - s1)
    return True


def _segment_globs_overlap(seg_a: str, seg_b: str) -> bool:
    ta = _parse_char_glob_tokens(seg_a)
    tb = _parse_char_glob_tokens(seg_b)
    na, nb = len(ta), len(tb)
    # States: 0 = unreachable, 1 = reachable via empty match only, 2 = reachable via >=1 char match
    dp = [[0] * (nb + 1) for _ in range(na + 1)]
    dp[0][0] = 1
    for i in range(na + 1):
        for j in range(nb + 1):
            cur = dp[i][j]
            if cur == 0:
                continue
            if i < na and ta[i] == "*":
                dp[i + 1][j] = max(dp[i + 1][j], cur)
            if j < nb and tb[j] == "*":
                dp[i][j + 1] = max(dp[i][j + 1], cur)
            if i < na and j < nb:
                ca, cb = ta[i], tb[j]
                if ca == "*" and cb == "*":
                    dp[i][j + 1] = 2
                    dp[i + 1][j] = 2
                    dp[i + 1][j + 1] = 2
                elif ca == "*" and isinstance(cb, tuple):
                    if cb[0] or cb[1]:
                        dp[i][j + 1] = 2
                        dp[i + 1][j + 1] = 2
                elif cb == "*" and isinstance(ca, tuple):
                    if ca[0] or ca[1]:
                        dp[i + 1][j] = 2
                        dp[i + 1][j + 1] = 2
                elif isinstance(ca, tuple) and isinstance(cb, tuple) and _char_tokens_overlap(ca, cb):
                    dp[i + 1][j + 1] = 2
    return dp[na][nb] == 2


def _pattern_to_segment_spec(raw: str) -> list[str]:
    norm = raw.replace("\\", "/").strip("/")
    if not norm:
        return []
    has_glob = any(c in norm for c in ("*", "?", "["))
    if not has_glob:
        return [*norm.split("/"), "**"]
    if norm.endswith("/**"):
        prefix = norm[:-3]
        return [*(prefix.split("/") if prefix else ()), "**"]
    segs: list[str] = []
    for part in norm.split("/"):
        if part == "**":
            if not segs or segs[-1] != "**":
                segs.append("**")
        elif "**" in part:
            chunks = part.split("**")
            if chunks[0]:
                segs.append(chunks[0] + "*")
            if not segs or segs[-1] != "**":
                segs.append("**")
            if chunks[-1]:
                segs.append("*" + chunks[-1])
        else:
            segs.append(part)
    return segs


def _patterns_overlap(left: str, right: str) -> bool:
    sa = _pattern_to_segment_spec(left)
    sb = _pattern_to_segment_spec(right)
    if not sa or not sb:
        return False
    na, nb = len(sa), len(sb)
    # States: 0 = unreachable, 1 = 0 concrete segments matched, 2 = >=1 concrete segment matched
    dp = [[0] * (nb + 1) for _ in range(na + 1)]
    dp[0][0] = 1
    for i in range(na + 1):
        for j in range(nb + 1):
            cur = dp[i][j]
            if cur == 0:
                continue
            if i < na and sa[i] == "**":
                dp[i + 1][j] = max(dp[i + 1][j], cur)
            if j < nb and sb[j] == "**":
                dp[i][j + 1] = max(dp[i][j + 1], cur)
            if i < na and j < nb:
                pa, pb = sa[i], sb[j]
                if pa == "**" and pb == "**":
                    dp[i][j + 1] = max(dp[i][j + 1], 2)
                    dp[i + 1][j] = max(dp[i + 1][j], 2)
                    dp[i + 1][j + 1] = 2
                elif pa == "**":
                    if _segment_globs_overlap("*", pb):
                        dp[i][j + 1] = 2
                        dp[i + 1][j + 1] = 2
                elif pb == "**":
                    if _segment_globs_overlap(pa, "*"):
                        dp[i + 1][j] = 2
                        dp[i + 1][j + 1] = 2
                elif _segment_globs_overlap(pa, pb):
                    dp[i + 1][j + 1] = 2
    return dp[na][nb] == 2


def _normalize_plan_tasks(
    raw_plan: Mapping[str, Any],
    *,
    workspace: Path | None = None,
    max_dag_depth: int = MAX_PLAN_DAG_DEPTH,
) -> list[dict[str, Any]]:
    raw_tasks = raw_plan.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise ValueError("development-plan.json must contain a non-empty tasks list")
    by_id: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(raw_tasks, 1):
        if not isinstance(item, Mapping):
            raise ValueError("development plan task must be an object")
        tid = str(item.get("id") or item.get("task_id") or f"unit_{idx}").strip()
        if not _ID.fullmatch(tid):
            raise ValueError(f"invalid development unit id: {tid!r}")
        if tid in by_id:
            raise ValueError(f"duplicate development unit id: {tid!r}")
        owned = [_path(str(p)) for p in (item.get("owned_paths") or ()) if str(p).strip()]
        if not owned:
            raise ValueError(f"development unit {tid!r} must declare non-empty owned_paths")
        deps = [str(d).strip() for d in (item.get("dependencies") or ()) if str(d).strip()]
        by_id[tid] = {
            **dict(item),
            "id": tid,
            "dependencies": deps,
            "owned_paths": owned,
            "objective": str(item.get("objective") or f"Migrate unit {tid}"),
            "acceptance": [str(a) for a in (item.get("acceptance") or (f"Complete unit {tid}",))],
        }
    for tid, t in by_id.items():
        unknown = [d for d in t["dependencies"] if d not in by_id or d == tid]
        if unknown:
            raise ValueError(f"unit {tid!r} references invalid dependency {unknown!r}")

    ordered: list[dict[str, Any]] = []
    ready = sorted(tid for tid, t in by_id.items() if not t["dependencies"])
    placed: set[str] = set()
    while ready:
        cur = ready.pop(0)
        ordered.append(by_id[cur])
        placed.add(cur)
        for tid in sorted(by_id):
            if tid not in placed and tid not in ready and all(d in placed for d in by_id[tid]["dependencies"]):
                ready.append(tid)
                ready.sort()
    if len(ordered) != len(by_id):
        raise ValueError("development plan contains a dependency cycle")

    ancestors: dict[str, set[str]] = {}
    for t in ordered:
        tid = t["id"]
        anc = set(t["dependencies"])
        for d in t["dependencies"]:
            anc |= ancestors[d]
        ancestors[tid] = anc

    for i, left in enumerate(ordered):
        for right in ordered[i + 1 :]:
            if left["id"] in ancestors[right["id"]] or right["id"] in ancestors[left["id"]]:
                continue
            for lp in left["owned_paths"]:
                for rp in right["owned_paths"]:
                    if _patterns_overlap(lp, rp):
                        raise ValueError(
                            f"parallel units {left['id']!r} and {right['id']!r} have overlapping owned_paths ({lp!r} vs {rp!r})"
                        )

    topology = analyze_plan_topology(ordered, workspace=workspace, max_dag_depth=max_dag_depth)
    if topology["dag_depth"] > max_dag_depth:
        chain_str = " -> ".join(topology["longest_chain"])
        raise ValueError(
            f"development plan DAG depth {topology['dag_depth']} exceeds max_dag_depth={max_dag_depth} "
            f"(longest chain: {chain_str}); place foundation/core packages at layer 1 and flatten "
            f"independent feature units into <= {max_dag_depth} layers"
        )
    if topology["inverted_dependencies"]:
        inv = topology["inverted_dependencies"][0]
        raise ValueError(
            f"unit {inv['unit']!r} declares inverted dependency on {inv['declared_dependency']!r}: "
            f"{inv['declared_dependency']!r} imports {inv['reverse_import_refs']} symbol(s) from upstream unit "
            f"{inv['unit']!r} while {inv['unit']!r} imports 0 from {inv['declared_dependency']!r}; "
            f"list foundation unit {inv['unit']!r} in {inv['declared_dependency']!r} dependencies instead"
        )
    return ordered


def _iter_workspace_jvm_sources(workspace: Path, *, limit: int = 4000) -> list[str]:
    if not workspace.is_dir():
        return []
    found: list[str] = []
    stack: list[Path] = [workspace]
    while stack and len(found) < limit:
        cur = stack.pop()
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name, reverse=True)
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if entry.name not in _SCAN_SKIP_DIRS:
                    stack.append(entry)
            elif entry.suffix in {".java", ".kt"}:
                rel = entry.relative_to(workspace).as_posix()
                found.append(rel)
                if len(found) >= limit:
                    break
    found.sort()
    return found


def analyze_plan_topology(
    tasks: Sequence[Mapping[str, Any]],
    *,
    workspace: Path | None = None,
    max_dag_depth: int = MAX_PLAN_DAG_DEPTH,
) -> dict[str, Any]:
    """Compute DAG depth, foundation-unit import graph, and actionable topology diagnostics."""
    by_id = {str(t["id"]): t for t in tasks if isinstance(t, Mapping) and t.get("id")}
    chain_by_id: dict[str, list[str]] = {}
    ancestors: dict[str, set[str]] = {}

    def _chain(uid: str, visiting: set[str]) -> list[str]:
        if uid in chain_by_id:
            return chain_by_id[uid]
        spec = by_id.get(uid)
        deps = [str(d) for d in ((spec or {}).get("dependencies") or ()) if str(d) in by_id and str(d) not in visiting]
        if not deps:
            res = [uid]
        else:
            best = max(deps, key=lambda d: (len(_chain(d, visiting | {uid})), d))
            res = [*_chain(best, visiting | {uid}), uid]
        chain_by_id[uid] = res
        return res

    for uid in sorted(by_id):
        _chain(uid, set())
    for uid in sorted(by_id):
        stack = list((by_id[uid].get("dependencies") or ()))
        anc: set[str] = set()
        while stack:
            cur = str(stack.pop())
            if cur in by_id and cur not in anc and cur != uid:
                anc.add(cur)
                stack.extend(by_id[cur].get("dependencies") or ())
        ancestors[uid] = anc

    longest_chain = max(chain_by_id.values(), key=len, default=[])
    unit_depths = {uid: len(ch) for uid, ch in chain_by_id.items()}
    dag_depth = len(longest_chain)

    foundation_units: list[str] = []
    missing_upstream: list[dict[str, Any]] = []
    inverted_deps: list[dict[str, Any]] = []
    cyclic_imports: list[dict[str, Any]] = []
    unowned_sources: list[str] = []
    warnings: list[str] = []

    if dag_depth > max_dag_depth:
        warnings.append(
            f"DAG depth {dag_depth} exceeds max_dag_depth={max_dag_depth} ({' -> '.join(longest_chain)})"
        )

    if workspace is not None and workspace.is_dir() and by_id:
        jvm_files = _iter_workspace_jvm_sources(workspace)
        fqcn_owner: dict[str, str] = {}
        pkg_owners: dict[str, set[str]] = {}
        raw_imports: list[tuple[str, str, bool]] = []

        for rel in jvm_files:
            owners = [
                uid
                for uid, spec in by_id.items()
                if any(matches_owned_pattern(rel, str(pat)) for pat in (spec.get("owned_paths") or ()))
            ]
            if not owners:
                parts = rel.split("/")
                if ("src" in parts) and ("test" not in parts):
                    unowned_sources.append(rel)
                continue
            if len(owners) != 1:
                continue
            owner = owners[0]
            try:
                src_head = (workspace / rel).read_text(encoding="utf-8", errors="replace")[:32768]
            except OSError:
                continue
            pkg_m = _JVM_PKG_RE.search(src_head)
            pkg = pkg_m.group(1) if pkg_m else ""
            stem = PurePosixPath(rel).stem
            fqcn = f"{pkg}.{stem}" if pkg else stem
            fqcn_owner.setdefault(fqcn, owner)
            if pkg:
                pkg_owners.setdefault(pkg, set()).add(owner)
            for imp_m in _JVM_IMPORT_RE.finditer(src_head):
                target = imp_m.group("target")
                is_static = bool(imp_m.group("static"))
                raw_imports.append((owner, target, is_static))

        edge_counts: dict[tuple[str, str], int] = {}
        for consumer, target, is_static in raw_imports:
            provider: str | None = None
            if target.endswith(".*"):
                pkg = target[:-2]
                owners_set = pkg_owners.get(pkg)
                if owners_set and len(owners_set) == 1:
                    provider = next(iter(owners_set))
            elif target in fqcn_owner:
                provider = fqcn_owner[target]
            elif "." in target:
                parent = target.rsplit(".", 1)[0]
                if parent in fqcn_owner:
                    provider = fqcn_owner[parent]
                elif is_static and "." in parent:
                    grand = parent.rsplit(".", 1)[0]
                    if grand in fqcn_owner:
                        provider = fqcn_owner[grand]
                if provider is None:
                    owners_set = pkg_owners.get(parent)
                    if owners_set and len(owners_set) == 1:
                        provider = next(iter(owners_set))
            if provider is not None and provider != consumer:
                edge_counts[(consumer, provider)] = edge_counts.get((consumer, provider), 0) + 1

        inbound_units: dict[str, set[str]] = {uid: set() for uid in by_id}
        inbound_refs: dict[str, int] = {uid: 0 for uid in by_id}
        outbound_units: dict[str, set[str]] = {uid: set() for uid in by_id}
        outbound_refs: dict[str, int] = {uid: 0 for uid in by_id}
        for (consumer, provider), count in edge_counts.items():
            inbound_units[provider].add(consumer)
            inbound_refs[provider] += count
            outbound_units[consumer].add(provider)
            outbound_refs[consumer] += count

        foundation_units = sorted(
            (
                uid
                for uid in by_id
                if inbound_units[uid]
                and (not outbound_units[uid] or inbound_refs[uid] >= 5 * max(1, outbound_refs[uid]))
            ),
            key=lambda u: (-len(inbound_units[u]), -inbound_refs[u], u),
        )

        for uid, spec in sorted(by_id.items()):
            for dep in (spec.get("dependencies") or ()):
                dep_s = str(dep)
                if dep_s not in by_id:
                    continue
                rev_refs = edge_counts.get((dep_s, uid), 0)
                fwd_refs = edge_counts.get((uid, dep_s), 0)
                if rev_refs > 0 and fwd_refs == 0:
                    inverted_deps.append(
                        {
                            "unit": uid,
                            "declared_dependency": dep_s,
                            "reverse_import_refs": rev_refs,
                        }
                    )
                    warnings.append(
                        f"inverted dependency: {uid!r} depends on {dep_s!r}, but {dep_s!r} imports {rev_refs} ref(s) from {uid!r}"
                    )

        for (consumer, provider), count in sorted(edge_counts.items()):
            rev_count = edge_counts.get((provider, consumer), 0)
            if rev_count == 0 and provider not in ancestors.get(consumer, set()):
                missing_upstream.append(
                    {
                        "unit": consumer,
                        "missing_dependency": provider,
                        "import_refs": count,
                    }
                )
                warnings.append(
                    f"unit {consumer!r} imports {count} symbol(s) from upstream unit {provider!r} without listing {provider!r} in dependencies"
                )

        uids_sorted = sorted(by_id)
        for i, left_id in enumerate(uids_sorted):
            for right_id in uids_sorted[i + 1 :]:
                c_lr = edge_counts.get((left_id, right_id), 0)
                c_rl = edge_counts.get((right_id, left_id), 0)
                if c_lr > 0 and c_rl > 0:
                    cyclic_imports.append(
                        {
                            "units": [left_id, right_id],
                            "imports_left_to_right": c_lr,
                            "imports_right_to_left": c_rl,
                        }
                    )
                    warnings.append(
                        f"mutually importing units {left_id!r} ({c_lr} refs) and {right_id!r} ({c_rl} refs) should share one unit or extract a foundation API unit"
                    )

        if unowned_sources:
            warnings.append(
                f"{len(unowned_sources)} migratable JVM source file(s) not covered by any unit owned_paths (e.g. {unowned_sources[0]!r})"
            )

    return {
        "dag_depth": dag_depth,
        "max_dag_depth": max_dag_depth,
        "longest_chain": longest_chain,
        "unit_depths": unit_depths,
        "foundation_units": foundation_units,
        "missing_upstream_dependencies": missing_upstream,
        "inverted_dependencies": inverted_deps,
        "cyclic_import_pairs": cyclic_imports,
        "unowned_source_count": len(unowned_sources),
        "unowned_source_preview": unowned_sources[:16],
        "warnings": warnings,
    }


@triad_step("plan_lock")
def step_plan_lock(
    ctx: StepContext,
    *,
    plan: Any,
    inventory: Any,
    env: Any,
    base_commit: Any = None,
) -> dict[str, Any]:
    from .goal_planning import build_unit_goal_doc

    del plan, inventory, env, base_commit
    ws = ctx.workspace
    base_sha = ctx.base_sha or ("0" * 40)
    raw_file = ws / ".modport/in/development-plan.json"
    if not raw_file.is_file():
        raise ValueError("plan_lock requires materialized .modport/in/development-plan.json")
    raw_doc = json.loads(raw_file.read_text(encoding="utf-8"))
    if not isinstance(raw_doc, Mapping):
        raise ValueError("development-plan.json must be a JSON object")
    tasks = _normalize_plan_tasks(raw_doc, workspace=ws)
    topology = analyze_plan_topology(tasks, workspace=ws)
    unit_ids = [str(t["id"]) for t in tasks]
    inv_file = ws / ".modport/in/migration-inventory.json"
    inv_doc = json.loads(inv_file.read_text(encoding="utf-8")) if inv_file.is_file() else None
    provisional_plan = {
        "schema_version": 1,
        "development_base": base_sha,
        "unit_ids": unit_ids,
        "tasks": tasks,
        "topology": topology,
    }
    unit_goals = {
        uid: build_unit_goal_doc(
            ws,
            plan_doc=provisional_plan,
            unit=uid,
            inv_doc=inv_doc if isinstance(inv_doc, Mapping) else None,
        )
        for uid in unit_ids
    }
    norm_doc = {**provisional_plan, "unit_goals": unit_goals}
    out_file = ws / ".modport/out/development-plan.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(norm_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    inline_tasks = [
        {"id": str(t["id"]), "dependencies": list(t["dependencies"]), "owned_paths": list(t["owned_paths"])}
        for t in tasks
    ]
    if len(json.dumps(inline_tasks, ensure_ascii=False).encode("utf-8")) > 4096:
        cap = max(1, min(8, 64 // max(1, len(tasks))))
        per_task_bytes = max(128, 4096 // max(1, len(tasks)))
        bounded_tasks: list[dict[str, Any]] = []
        for item in inline_tasks:
            full_owned = item["owned_paths"]
            preview_owned, truncated = bound_path_list(full_owned, max_items=cap, max_bytes=per_task_bytes)
            entry: dict[str, Any] = {
                "id": item["id"],
                "dependencies": item["dependencies"],
                "owned_paths": preview_owned,
            }
            if truncated:
                entry["owned_path_count"] = len(full_owned)
                entry["owned_paths_truncated"] = True
            bounded_tasks.append(entry)
        inline_tasks = bounded_tasks
    result: dict[str, Any] = {
        "development_base": base_sha,
        "tasks": inline_tasks,
        "unit_ids": unit_ids,
        "dag_depth": topology["dag_depth"],
    }
    if topology["foundation_units"]:
        result["foundation_units"] = topology["foundation_units"][:8]
    if topology["warnings"]:
        result["topology_warning_count"] = len(topology["warnings"])
        result["topology_warnings"] = topology["warnings"][:6]
    return result


def workspace_changed_project_paths(ws: Path, ephem_meta: Mapping[str, Any] | None) -> list[str]:
    """Return actual modified/added/deleted project paths in ephemeral ``ws`` relative to ``base_sha``."""
    if not isinstance(ephem_meta, Mapping) or not ws.is_dir():
        return []
    git_dir = Path(str(ephem_meta.get("git_dir") or ""))
    base_sha = str(ephem_meta.get("base_sha") or "")
    if not git_dir.is_dir() or not _SHA.fullmatch(base_sha):
        return []
    from dispatcher_sdk.workspace.git_store import GitStore
    from dispatcher_sdk.workspace._paths import _matches_any_glob
    from .triad_contracts import BUILD_IGNORED_PATHS

    gstore = GitStore(git_dir)
    idx = gstore._index_dir / f"probe-{ws.name}"
    cache_rels = [str(m.get("target_rel") or "").strip("/") for m in (ephem_meta.get("cache_mounts") or ()) if isinstance(m, Mapping)]
    ignored = [".sdk-workspace-id", ".AgentAppinfo", ".modport/**", *BUILD_IGNORED_PATHS, *cache_rels, *(f"{r}/**" for r in cache_rels if r)]
    try:
        gstore._run_git(["read-tree", base_sha], index_file=idx)
        gstore._run_git(["add", "-A"], work_tree=ws, index_file=idx)
        proc = gstore._run_git(["diff", "--cached", "--no-renames", "--name-only", "-z", base_sha], index_file=idx, text=False)
        raw = [p.decode("utf-8", errors="replace") for p in proc.stdout.split(b"\0") if p]
        return sorted(p for p in raw if not _matches_any_glob(p, ignored))
    except Exception:
        return []
    finally:
        idx.unlink(missing_ok=True)


def _sync_commit_into_workspace(ctx: StepContext, commit_sha: str) -> None:
    ws = ctx.workspace
    stage = ws.parent / f".integrate-checkout-{ctx.ticket_id.replace(':', '_')}"
    try:
        ctx.git.checkout_workspace(stage, commit_sha)
        preserve = {".modport", ".sdk-workspace-id", ".AgentAppinfo"}
        for child in list(ws.iterdir()):
            if child.name in preserve:
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink(missing_ok=True)
        for src in stage.iterdir():
            if src.name in preserve:
                continue
            dst = ws / src.name
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def integrate_coder_units(
    ctx: StepContext,
    *,
    impl: Any,
    coders: list[Any],
    units: list[str],
    base: Any = None,
    base_commit: Any = None,
) -> dict[str, Any]:
    ws = ctx.workspace
    impl_map = _unwrap_map(impl)
    plan_file = ws / ".modport/in/development-plan.json"
    if not plan_file.is_file():
        norm_h = (getattr(impl, "artifacts", None) or {}).get("normalized_dev_plan")
        if norm_h is not None and callable(getattr(norm_h, "read_text", None)):
            plan_file.parent.mkdir(parents=True, exist_ok=True)
            plan_file.write_text(norm_h.read_text(encoding="utf-8"), encoding="utf-8")
    plan_doc = json.loads(plan_file.read_text(encoding="utf-8")) if plan_file.is_file() else impl_map
    tasks_list = plan_doc.get("tasks") if isinstance(plan_doc, Mapping) and isinstance(plan_doc.get("tasks"), list) else impl_map.get("tasks", [])
    task_by_id = {str(t["id"]): dict(t) for t in tasks_list if isinstance(t, Mapping) and t.get("id")}

    base_commit_ref = getattr(base_commit, "git_commit", None) or getattr(base, "git_commit", None)
    dev_base_sha = (
        (base_commit_ref.head_sha if base_commit_ref is not None else None)
        or str(impl_map.get("development_base") or "")
        or ctx.base_sha
    )
    if not dev_base_sha or not _SHA.fullmatch(dev_base_sha):
        dev_base_sha = ctx.base_sha or ctx.git.ensure_empty_root_commit()

    coder_heads: list[str] = []
    all_changed: set[str] = set()
    unit_records: list[dict[str, Any]] = []

    for idx, coder_item in enumerate(coders):
        c_data = _unwrap_map(coder_item)
        uid = str(c_data.get("unit") or (units[idx] if idx < len(units) else f"unit_{idx + 1}"))
        task_spec = task_by_id.get(uid)
        if task_spec is None:
            raise ValueError(f"coder unit {uid!r} is missing from normalized development plan")
        owned_patterns = [str(p) for p in (task_spec.get("owned_paths") or ())]

        c_git = getattr(coder_item, "git_commit", None)
        observed_paths: set[str] = {str(p) for p in (c_data.get("touched_files") or ()) if str(p).strip()}
        head_sha = dev_base_sha
        if c_git is not None:
            head_sha = c_git.head_sha
            coder_heads.append(head_sha)
            for p in c_git.changed_paths:
                observed_paths.add(str(p))
            for p in ctx.git.changed_paths(c_git.base_sha, c_git.head_sha):
                observed_paths.add(str(p))

        project_paths = sorted(
            p for p in observed_paths
            if not p.startswith(".modport/") and p not in {".sdk-workspace-id", ".AgentAppinfo"}
        )
        violations = [p for p in project_paths if not any(matches_owned_pattern(p, pat) for pat in owned_patterns)]
        if violations:
            raise ValueError(f"coder[{uid}] modified paths outside owned_paths {owned_patterns!r}: {violations!r}")
        all_changed.update(project_paths)
        unit_records.append({"unit": uid, "head_sha": head_sha, "changed_paths": project_paths})

    merged_sha = ctx.base_sha or dev_base_sha
    distinct_heads = list(dict.fromkeys(h for h in coder_heads if h and h != dev_base_sha))
    if distinct_heads:
        merge_res = ctx.git.merge_commits(
            None,
            distinct_heads,
            ref_name=f"refs/sdk/integrate/{ctx.ticket_id.replace(':', '_')}/r{ctx.rev}",
            message=f"Integrate coder units: {', '.join(units)}",
        )
        assert merge_res.merged_commit is not None
        merged_sha = merge_res.merged_commit.head_sha
        if merged_sha != ctx.base_sha:
            _sync_commit_into_workspace(ctx, merged_sha)
    if _SHA.fullmatch(dev_base_sha) and _SHA.fullmatch(merged_sha):
        try:
            for p in ctx.git.changed_paths(dev_base_sha, merged_sha):
                if not p.startswith(".modport/") and p not in {".sdk-workspace-id", ".AgentAppinfo"}:
                    all_changed.add(str(p))
        except Exception:
            pass

    integrated_units = [str(u) for u in units] or [r["unit"] for r in unit_records]
    sorted_changed = sorted(all_changed)
    report_doc = {
        "schema_version": 1,
        "development_base": dev_base_sha,
        "merged_head_sha": merged_sha,
        "integrated_units": integrated_units,
        "changed_paths": sorted_changed,
        "units": unit_records,
    }
    out_report = ws / ".modport/out/integration-report.json"
    out_report.parent.mkdir(parents=True, exist_ok=True)
    out_report.write_text(json.dumps(report_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    preview_changed, changed_truncated = bound_path_list(sorted_changed)
    result: dict[str, Any] = {
        "merged_head_sha": merged_sha,
        "integrated_units": integrated_units,
        "changed_paths": preview_changed,
    }
    if changed_truncated:
        result["changed_path_count"] = len(sorted_changed)
        result["changed_paths_truncated"] = True
    return result
