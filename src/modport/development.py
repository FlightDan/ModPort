"""Deterministic development plan normalization (@step implementation) and GitStore integration (@step development_integrate)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
from pathlib import Path, PurePosixPath
import re
import shutil
from typing import Any

from dispatcher_sdk.workflows import StepContext

from .goal_planning import matches_owned_pattern
from .triad_contracts import triad_step

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")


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


def _owned(paths: Iterable[str], task: Mapping[str, Any], *, allow_contract: bool = False, gates_disabled: bool = False) -> None:
    owned_patterns = [str(p) for p in (task.get("owned_paths") or ())]
    for raw in paths:
        norm = _path(raw, shared=True if gates_disabled else allow_contract)
        if not gates_disabled and not any(matches_owned_pattern(norm, pat) for pat in owned_patterns):
            raise ValueError(f"coder {task.get('id')} modified unowned path {norm}")


def _patterns_overlap(left: str, right: str) -> bool:
    a = left.replace("\\", "/").strip("/")
    b = right.replace("\\", "/").strip("/")
    a_base = a[:-3] if a.endswith("/**") else a
    b_base = b[:-3] if b.endswith("/**") else b
    if "*" not in a_base and "*" not in b_base and "?" not in a_base and "?" not in b_base:
        if a.endswith("/**") or "/" not in Path(a_base).name or "." not in Path(a_base).name:
            if b_base == a_base or b_base.startswith(f"{a_base}/"):
                return True
        if b.endswith("/**") or "/" not in Path(b_base).name or "." not in Path(b_base).name:
            if a_base == b_base or a_base.startswith(f"{b_base}/"):
                return True
        return a_base == b_base
    return matches_owned_pattern(a_base, b) or matches_owned_pattern(b_base, a)


def validate_plan(
    plan: Mapping[str, Any],
    *,
    allow_contract: bool = False,
    allow_preparation: bool = False,
    workflow_version: int = 1,
    model_policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize a non-overlapping task DAG into stable topological order."""
    del allow_contract, allow_preparation
    from .execution_plan import normalize_execution_plan

    return normalize_execution_plan(plan, workflow_version=workflow_version, model_policy=model_policy)


def _normalize_plan_tasks(raw_plan: Mapping[str, Any]) -> list[dict[str, Any]]:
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
    return ordered


@triad_step("implementation")
def step_implementation(
    ctx: StepContext,
    *,
    plan: Any,
    inventory: Any,
    env: Any,
    base_commit: Any = None,
) -> dict[str, Any]:
    del plan, inventory, env, base_commit
    ws = ctx.workspace
    base_sha = ctx.base_sha or ("0" * 40)
    raw_file = ws / ".modport/in/development-plan.json"
    if not raw_file.is_file():
        raise ValueError("implementation requires materialized .modport/in/development-plan.json")
    raw_doc = json.loads(raw_file.read_text(encoding="utf-8"))
    if not isinstance(raw_doc, Mapping):
        raise ValueError("development-plan.json must be a JSON object")
    tasks = _normalize_plan_tasks(raw_doc)
    unit_ids = [str(t["id"]) for t in tasks]
    norm_doc = {
        "schema_version": 1,
        "development_base": base_sha,
        "unit_ids": unit_ids,
        "tasks": tasks,
    }
    out_file = ws / ".modport/out/development-plan.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(norm_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "development_base": base_sha,
        "tasks": [
            {"id": str(t["id"]), "dependencies": list(t["dependencies"]), "owned_paths": list(t["owned_paths"])}
            for t in tasks
        ],
        "unit_ids": unit_ids,
    }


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


@triad_step("development_integrate")
def step_development_integrate(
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
    report_doc = {
        "schema_version": 1,
        "development_base": dev_base_sha,
        "merged_head_sha": merged_sha,
        "integrated_units": integrated_units,
        "changed_paths": sorted(all_changed),
        "units": unit_records,
    }
    out_report = ws / ".modport/out/integration-report.json"
    out_report.parent.mkdir(parents=True, exist_ok=True)
    out_report.write_text(json.dumps(report_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "merged_head_sha": merged_sha,
        "integrated_units": integrated_units,
        "changed_paths": sorted(all_changed),
    }
