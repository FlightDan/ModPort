"""Stateless atomic working-goal tracking inside ephemeral SDK workspaces."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import time
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictStr, StringConstraints, ValidationError, field_validator

from .atomic_resource import atomic_publish_file, hold_flock

TOOL_NAME, PUBLIC_TOOL_NAME = "update_working_goal", "modport_goal_update_working_goal"

BoundedStep = Annotated[StrictStr, StringConstraints(min_length=1, max_length=2000)]


class WorkingGoalPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    objective: Annotated[StrictStr, StringConstraints(min_length=1, max_length=16000)]
    reason: Annotated[StrictStr, StringConstraints(min_length=1, max_length=16000)]
    completed_steps: list[BoundedStep] | None = Field(default=None, max_length=64)
    next_steps: list[BoundedStep] | None = Field(default=None, max_length=64)

    @field_validator("objective", "reason")
    @classmethod
    def _nonblank_no_nul(cls, v: str, info: Any) -> str:
        if not v.strip() or "\x00" in v:
            raise ValueError(f"{info.field_name} must be bounded nonblank text")
        return v

    @field_validator("completed_steps", "next_steps")
    @classmethod
    def _check_steps(cls, v: list[str] | None, info: Any) -> list[str] | None:
        if v is not None and any(not x.strip() or "\x00" in x for x in v):
            raise ValueError(f"{info.field_name} must be a bounded list of nonblank steps")
        return v


def working_goal_schema() -> dict[str, Any]:
    text = {"type": "string", "minLength": 1, "maxLength": 16000}
    steps = {"type": "array", "maxItems": 64, "items": {"type": "string", "minLength": 1, "maxLength": 2000}}
    return {
        "type": "object",
        "properties": {
            "objective": dict(text),
            "reason": dict(text),
            "completed_steps": dict(steps),
            "next_steps": dict(steps),
        },
        "required": ["objective", "reason"],
        "additionalProperties": False,
    }


def working_goal_guidance() -> str:
    return (
        f"Use {PUBLIC_TOOL_NAME} to record working progress (objective, reason, optional completed_steps/next_steps). "
        "Original requirements, acceptance, deadline, and budget remain immutable. Schema: "
        + json.dumps(working_goal_schema(), ensure_ascii=False, sort_keys=True)
    )


def validate_working_goal(arguments: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, Mapping):
        raise ValueError("working goal requires objective and reason; only completed_steps and next_steps are optional")
    try:
        parsed = WorkingGoalPayload.model_validate(dict(arguments))
    except ValidationError as exc:
        err_types = {e.get("type") for e in exc.errors()}
        if "missing" in err_types or "extra_forbidden" in err_types:
            raise ValueError(
                "working goal requires objective and reason; only completed_steps and next_steps are optional"
            ) from exc
        raise ValueError(exc.errors()[0].get("msg", "invalid working goal")) from exc
    return parsed.model_dump(exclude_none=True)


def _coerce_arguments(arguments: Mapping[str, Any] | None) -> dict[str, Any]:
    raw = dict(arguments or {})
    for alias in ("goal", "task", "current_goal"):
        if "objective" not in raw and isinstance(raw.get(alias), str) and raw[alias].strip():
            raw["objective"] = raw.pop(alias)
        else:
            raw.pop(alias, None)
    if "next_steps" not in raw and isinstance(raw.get("remaining_steps"), list):
        raw["next_steps"] = raw.pop("remaining_steps")
    else:
        raw.pop("remaining_steps", None)
    if "reason" not in raw:
        raw["reason"] = str(raw.pop("notes", None) or raw.pop("summary", None) or "Progress checkpoint")
    else:
        raw.pop("notes", None)
        raw.pop("summary", None)
    return validate_working_goal(raw)


def update_working_goal_workspace(workspace: Path | str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Atomically append a validated working-goal revision inside ``<workspace>/.modport/working-goal.json``."""
    raw_ws = Path(workspace)
    if raw_ws.is_symlink() or not raw_ws.is_dir():
        return {"isError": True, "error": "invalid ephemeral workspace"}
    ws = raw_ws.resolve()
    try:
        norm = _coerce_arguments(arguments)
        goal_dir = ws / ".modport"
        goal_dir.mkdir(parents=True, exist_ok=True)
        goal_path = goal_dir / "working-goal.json"
        lock_path = goal_dir / ".working-goal.lock"
        with hold_flock(lock_path, timeout=10.0):
            if goal_path.is_file() and not goal_path.is_symlink():
                prior_doc = json.loads(goal_path.read_text(encoding="utf-8"))
                prior_cur = prior_doc.get("current") or {}
                revisions = list(prior_doc.get("revisions") or ())
                orig_obj = str(prior_doc.get("original_objective") or norm["objective"])
                next_rev_num = int(prior_cur.get("revision", 0)) + 1
            else:
                prior_cur = {"completed_steps": [], "next_steps": []}
                revisions = []
                orig_obj = norm["objective"]
                next_rev_num = 1
            rev = {
                "completed_steps": list(prior_cur.get("completed_steps") or ()),
                "next_steps": list(prior_cur.get("next_steps") or ()),
                **norm,
                "revision": next_rev_num,
                "at": time.time(),
            }
            state = {
                "schema": "modport.working-goal.v1",
                "original_objective": orig_obj,
                "current": rev,
                "revisions": [*revisions, rev],
            }
            atomic_publish_file(goal_path, json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
        return {
            "isError": False,
            "value": {
                "working_goal": rev,
                "acceptance_status": "unverified",
                "detail": "Working goal revised inside ephemeral workspace.",
            },
        }
    except (OSError, ValueError, TypeError, KeyError, TimeoutError) as exc:
        return {"isError": True, "error": str(exc), "value": {"error": str(exc)}}


update_working_goal_inprocess = update_working_goal_workspace
