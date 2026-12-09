"""Deterministic unit goal projection (@step goal_prepare) and task ownership validators."""

from __future__ import annotations

from collections.abc import Mapping
import fnmatch
import json
from pathlib import Path, PurePosixPath
from typing import Any

from dispatcher_sdk.workflows import StepContext

from .contracts import json_copy
from .planning_schema import GOAL_SCHEMA, validate_shape
from .triad_contracts import triad_step

CHECK_TYPES = frozenset({"file_exists", "json_valid", "python_syntax", "contract_schema", "gradle_tasks", "gradle_regression"})
GOAL_PROMPT = (
    "Prepare unit context for the assigned coder from the normalized development plan, migration plan, "
    "dependency plan, and migration inventory without executing project code or broadening task ownership."
)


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


def owned_path(value: Any, owned: list[str]) -> str:
    path = relative_path(value)
    if not any(matches_owned_pattern(path, p) for p in owned):
        raise ValueError("goal check/report path is outside task ownership")
    return path


def validate_goal(
    value: Mapping[str, Any],
    development_task: Mapping[str, Any],
    planning_context: Mapping[str, Any],
    *,
    require_double_check: bool = False,
    gates_disabled: bool = False,
) -> dict[str, Any]:
    if gates_disabled:
        tid = str(development_task.get("id") or value.get("task_id") or "unit_core")
        return {
            "task_id": tid,
            "objective": str(development_task.get("objective") or value.get("objective") or "Complete the assigned task."),
            "owned_paths": list(development_task.get("owned_paths") or value.get("owned_paths") or []),
            "dependencies": list(development_task.get("dependencies") or value.get("dependencies") or []),
            "acceptance": list(development_task.get("acceptance") or value.get("acceptance") or []),
            "context_refs": json_copy(dict(planning_context)),
            "stop_conditions": list(value.get("stop_conditions") or []),
            "acceptance_report": ".modport/goal-reports/report.json",
            "checks": list(development_task.get("validation_checks") or value.get("checks") or []),
        }
    if not isinstance(value, Mapping):
        raise ValueError("goal must be an object")
    validate_shape(dict(value), GOAL_SCHEMA)
    goal = json_copy(dict(value))
    if goal.get("task_id") != development_task.get("id"):
        raise ValueError("goal task identity mismatch")
    for key in ("owned_paths", "dependencies", "acceptance"):
        if goal.get(key) != development_task.get(key):
            raise ValueError(f"goal changed frozen {key}")
    if goal.get("context_refs") != planning_context:
        raise ValueError("goal changed authenticated context references")
    if not isinstance(goal.get("objective"), str) or not goal["objective"].strip():
        raise ValueError("goal objective is missing")
    owned = goal["owned_paths"]
    if not isinstance(owned, list) or not owned:
        raise ValueError("goal ownership is missing")
    for p in owned:
        relative_path(p)
    acceptance = goal["acceptance"]
    if not isinstance(acceptance, list) or not acceptance or len(set(acceptance)) != len(acceptance):
        raise ValueError("goal acceptance must be unique nonempty strings")
    report = relative_path(goal.get("acceptance_report"))
    if report not in {f".modport/goal-reports/{goal['task_id']}.json", ".modport/goal-reports/report.json"}:
        owned_path(report, owned)
    checks = goal.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ValueError("goal needs host-verifiable checks")
    from .build_environment import validate_baseline_gradle_tasks

    ids: set[str] = set()
    covered: set[str] = set()
    for chk in checks:
        if not isinstance(chk, dict) or chk.get("type") not in CHECK_TYPES:
            raise ValueError("unsupported goal check")
        cid = chk.get("id")
        if not isinstance(cid, str) or not cid.strip() or cid in ids:
            raise ValueError("goal check IDs must be unique nonempty strings")
        ids.add(cid)
        crit = chk.get("acceptance")
        if not isinstance(crit, list) or not crit or any(x not in acceptance for x in crit):
            raise ValueError("goal check maps unknown or missing acceptance")
        covered.update(crit)
        if chk["type"] in {"gradle_tasks", "gradle_regression"}:
            validate_baseline_gradle_tasks(chk["tasks"])
        else:
            owned_path(chk["path"], owned)
    if covered != set(acceptance):
        raise ValueError("goal checks drop source acceptance")
    if require_double_check and "validation_checks" not in development_task:
        raise ValueError("coder double-check requires frozen validation_checks")
    goal["source_objective"] = development_task.get("objective")
    return goal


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
