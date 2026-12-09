"""Stateless atomic working-goal tracking inside ephemeral SDK workspaces."""

from __future__ import annotations

from collections.abc import Mapping
import copy
import json
import time
from pathlib import Path
from typing import Any

from .atomic_resource import atomic_publish_file, hold_flock

TOOL_NAME, PUBLIC_TOOL_NAME = "update_working_goal", "modport_goal_update_working_goal"


def working_goal_schema() -> dict[str, Any]:
    text = {"type": "string", "minLength": 1, "maxLength": 16000}
    steps = {"type": "array", "maxItems": 64, "items": {"type": "string", "minLength": 1, "maxLength": 2000}}
    return {
        "type": "object",
        "properties": {
            "objective": dict(text),
            "reason": dict(text),
            "completed_steps": copy.deepcopy(steps),
            "next_steps": copy.deepcopy(steps),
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
    schema = working_goal_schema()
    if (
        not isinstance(arguments, Mapping)
        or set(arguments) - set(schema["properties"])
        or not set(schema["required"]) <= set(arguments)
    ):
        raise ValueError("working goal requires objective and reason; only completed_steps and next_steps are optional")
    out: dict[str, Any] = {}
    for name, value in arguments.items():
        spec = schema["properties"][name]
        if spec["type"] == "string":
            if not isinstance(value, str) or not value.strip() or len(value) > spec["maxLength"] or "\x00" in value:
                raise ValueError(f"{name} must be bounded nonblank text")
            out[name] = value
        elif not isinstance(value, list) or len(value) > spec["maxItems"] or any(
            not isinstance(x, str) or not x.strip() or len(x) > spec["items"]["maxLength"] or "\x00" in x for x in value
        ):
            raise ValueError(f"{name} must be a bounded list of nonblank steps")
        else:
            out[name] = list(value)
    return out


def _coerce_arguments(arguments: Mapping[str, Any] | None) -> dict[str, Any]:
    raw = dict(arguments or {})
    if "objective" not in raw and isinstance(raw.get("goal"), str):
        raw["objective"] = raw.pop("goal")
    if "next_steps" not in raw and isinstance(raw.get("remaining_steps"), list):
        raw["next_steps"] = raw.pop("remaining_steps")
    if "reason" not in raw:
        raw["reason"] = str(raw.pop("notes", None) or "Progress checkpoint")
    else:
        raw.pop("notes", None)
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
