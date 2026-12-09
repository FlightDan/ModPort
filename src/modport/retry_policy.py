"""Generated runtime output exclusions and retry/handoff policy."""
from dataclasses import fields, replace
from pathlib import Path, PurePosixPath
import re
from typing import Mapping

from .models import Budget, MigrationRequest


HARNESS_OUTPUT_DIRS = frozenset({
    "evidence", "runtime", "cache", ".gradle", "build", "run",
    "logs", "run-client", "run-server",
})
HARNESS_HOST_OUTPUTS = frozenset({
    "background.md", "preparation.json", "project-init.md",
    "mod-analysis.json", "mod-analysis.md", "gap-research", "contract-review.json",
    "test-assessment.json", "migration-plan.md", "migration-plan.json",
    "dependency-plan.md", "development-plan.json",
})
BUDGET_FIELDS = frozenset(field.name for field in fields(Budget))


def _request(value):
    if isinstance(value, MigrationRequest):
        value.validate()
        return value
    if not isinstance(value, Mapping):
        raise ValueError("retry request must be a MigrationRequest or mapping")
    if set(value) - {field.name for field in fields(MigrationRequest)}:
        raise ValueError("unsupported retry request field")
    request = MigrationRequest.from_mapping(value)
    request.validate()
    if request.to_dict() != dict(value):
        raise ValueError("retry request must use the complete canonical request shape")
    return request


def apply_budget_overrides(parent_request, budget_overrides=None, reason=None):
    """Apply explicitly supplied budget fields without changing any other input."""
    parent = _request(parent_request)
    if not re.fullmatch(r"[0-9a-fA-F]{40}", parent.source_revision or ""):
        raise ValueError("retry requires a resolved immutable source commit")
    if budget_overrides is None:
        budget_overrides = {}
    if not isinstance(budget_overrides, Mapping):
        raise ValueError("budget overrides must be a mapping")
    if set(budget_overrides) - BUDGET_FIELDS:
        raise ValueError("only Budget fields may be overridden")
    if reason is not None and (not isinstance(reason, str) or not reason.strip()):
        raise ValueError("budget reason must be a non-empty string")
    budget = replace(parent.budget, **dict(budget_overrides))
    budget.validate()
    if budget != parent.budget and reason is None:
        raise ValueError("changed retry budget requires a non-empty budget reason")
    return replace(parent, budget=budget)


def validate_retry_request(parent_request, child_request, budget_overrides=None, reason=None, *, dependency_cache=None):
    """Return a frozen-input-ready audit record; reject unrequested differences."""
    parent = _request(parent_request)
    child = _request(child_request)
    expected = apply_budget_overrides(parent, budget_overrides, reason)
    if dependency_cache is not None:
        expected = replace(expected, dependency_cache=str(Path(dependency_cache).absolute()))
        expected.validate()
    if child.to_dict() != expected.to_dict():
        raise ValueError("retry request differs from authorized source-bound parent inputs")
    before, after = parent.budget.to_dict(), child.budget.to_dict()
    return {
        "overrides": dict(budget_overrides or {}),
        "changes": {
            name: {"before": before[name], "after": after[name]}
            for name in sorted(BUDGET_FIELDS)
            if before[name] != after[name]
        },
        "reason": reason,
        "dependency_cache_override": None
        if dependency_cache is None
        else {"before": parent.dependency_cache, "after": child.dependency_cache},
    }


def is_harness_runtime_output(relative):
    """Identify generated harness directories before a source tree boundary."""
    parts = PurePosixPath(relative).parts
    if len(parts) < 2 or parts[0] != ".modport":
        return False
    if (len(parts) >= 5 and parts[1] == "target-sessions"
            and parts[2].startswith("execution-")
            and parts[3] in {"integrated", "remote", "restart"}
            and parts[4] in {"game", "gradle-project-cache"}):
        return True
    if any(part in {".gradle", "__pycache__"} for part in parts[1:]):
        return True
    if parts[1] == "evidence":
        return False
    output_dirs = HARNESS_OUTPUT_DIRS - {"evidence"}
    for part in parts[1:]:
        if part == "src":
            break
        if part in output_dirs:
            return True
    return False


def is_harness_source(relative):
    """Shared producer/consumer exclusion policy for generated harness output."""
    path = PurePosixPath(relative)
    return not (is_harness_runtime_output(relative)
                or len(path.parts) > 1 and path.parts[1] in HARNESS_HOST_OUTPUTS | {"evidence"})


def _harness_path(value):
    if not isinstance(value, str) or "\\" in value:
        raise ValueError("unsafe inherited harness path")
    path = PurePosixPath(value)
    if (
        path.as_posix() != value
        or path.is_absolute()
        or len(path.parts) < 2
        or path.parts[0] != ".modport"
        or any(part in {"..", ".git"} for part in path.parts)
        or not is_harness_source(value)
    ):
        raise ValueError("unsafe inherited harness path")
    return path
