"""Deterministic unit goal projection (@step goal_prepare) and task ownership matchers."""

from __future__ import annotations

from collections.abc import Mapping
import fnmatch
import json
from pathlib import PurePosixPath
from typing import Any

from dispatcher_sdk.workflows import StepContext

from .triad_contracts import triad_step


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


def matches_owned_pattern(rel_path: str, pattern: str) -> bool:
    path = relative_path(rel_path)
    pat = str(pattern).replace("\\", "/").strip("/")
    if not pat:
        return False
    if pat.endswith("/**"):
        prefix = pat[:-3]
        return path == prefix or path.startswith(f"{prefix}/")
    if "*" in pat or "?" in pat or "[" in pat:
        return fnmatch.fnmatchcase(path, pat)
    return path == pat or path.startswith(f"{pat}/")


@triad_step("goal_prepare")
def step_goal_prepare(
    ctx: StepContext,
    *,
    impl: Any,
    plan: Any,
    deps: list[Any],
    unit: str,
    inventory: Any = None,
    base: Any = None,
) -> dict[str, Any]:
    del plan, inventory, base
    ws = ctx.workspace
    impl_map = _unwrap_map(impl)
    plan_file = ws / ".modport/in/development-plan.json"
    plan_doc = json.loads(plan_file.read_text(encoding="utf-8")) if plan_file.is_file() else impl_map
    tasks = plan_doc.get("tasks") if isinstance(plan_doc, Mapping) and isinstance(plan_doc.get("tasks"), list) else impl_map.get("tasks", [])
    matched = next((dict(t) for t in tasks if isinstance(t, Mapping) and str(t.get("id")) == str(unit)), None)
    if matched is None:
        raise ValueError(f"unit {unit!r} not present in normalized development plan")
    owned = [str(p) for p in (matched.get("owned_paths") or ()) if str(p).strip()] or ["src/main/**"]
    acceptance = [str(a) for a in (matched.get("acceptance") or ()) if str(a).strip()]
    checks = list(matched.get("validation_checks") or matched.get("checks") or ())
    dep_summaries = [_unwrap_map(d) for d in (deps or ())]
    goal_doc = {
        "schema_version": 1,
        "task_id": str(unit),
        "objective": str(matched.get("objective") or f"Migrate unit {unit}"),
        "owned_paths": owned,
        "dependencies": [str(d) for d in (matched.get("dependencies") or ())],
        "dependency_outputs": dep_summaries,
        "acceptance": acceptance,
        "checks": checks,
        "acceptance_report": ".modport/goal-reports/report.json",
    }
    out_path = ws / ".modport/out/coder-goal.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(goal_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "task_id": str(unit),
        "owned_paths": owned,
        "acceptance_count": len(acceptance),
        "check_count": len(checks),
    }
