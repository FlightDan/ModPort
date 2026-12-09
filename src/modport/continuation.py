"""Managed Run continuation (`continue_from_planner`) delegating to Single Lifecycle Authority."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .atomic_resource import atomic_publish_file
from .evidence import atomic_json
from .lifecycle import _load_run_header, continue_run
from .native_projection import read_run_snapshot_readonly
from .operations import MigrationRun
from .sdk_compat import sdk_state_db_path

_INHERIT_DEADLINE = object()


def _retire_planned_successor(
    root: Path | str,
    old_id: str,
    new_id: str,
    source_id: str,
    current: Mapping[str, Any],
) -> dict[str, Any]:
    """Record retirement receipt for an unstarted continuation segment without editing SDK DBs."""
    root_path = Path(root).resolve()
    receipt = {
        "schema_version": 1,
        "retired_run_id": old_id,
        "replaced_by_run_id": new_id,
        "source_run_id": source_id,
        "state": current.get("state"),
        "revision": current.get("revision"),
    }
    target = root_path / "artifacts" / "continuations" / old_id / "retired-successor.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(target, receipt)
    return receipt


def continue_from_planner(
    operations: Any,
    run_dir: str | Path,
    run_id: str,
    *,
    next_run_id: str | None = None,
    reason: str,
    additional_seconds: Any = _INHERIT_DEADLINE,
    upgrade_workflow: bool = False,
    start_stage: str | None = None,
    additional_agent_assignments: int = 0,
    no_agent_assignment_limit: bool = False,
    authorized_deadline_epoch: float | None = None,
    replace_unstarted_successor: str | None = None,
    model_policy: Mapping[str, Any] | None = None,
    isolate_test_runtime: bool = False,
) -> MigrationRun:
    """Continue or switch `--model-config` on a native WorkflowEngine Run without extending original deadline."""
    import json

    from .evidence import digest

    del upgrade_workflow
    if next_run_id is not None and next_run_id != run_id:
        raise ValueError("ModPort 2.0.0 continues runs in place; next_run_id must be omitted or match run_id")
    root = Path(run_dir).resolve()
    if additional_seconds is not _INHERIT_DEADLINE and additional_seconds is not None:
        raise ValueError("continue preserves original deadline; extending max_seconds is disallowed")
    if no_agent_assignment_limit or additional_agent_assignments:
        raise ValueError("continue preserves cumulative assignment budget")
    if not sdk_state_db_path(root).is_file():
        raise ValueError("Run storage is incomplete")

    operations._header(root, run_id)
    before_snap = read_run_snapshot_readonly(root, run_id)
    if authorized_deadline_epoch is not None:
        hdr = _load_run_header(root)
        if hdr and isinstance(hdr.get("deadline_epoch"), (int, float)):
            clamped = min(float(hdr["deadline_epoch"]), float(authorized_deadline_epoch))
            if clamped != float(hdr["deadline_epoch"]):
                hdr["deadline_epoch"] = clamped
                hdr.pop("header_sha256", None)
                hdr["header_sha256"] = digest(hdr)
                atomic_publish_file(root / "run.json", json.dumps(hdr, indent=2, sort_keys=True, ensure_ascii=False) + "\n")

    continue_run(
        root,
        run_id,
        reason=reason,
        start_stage=start_stage,
        isolate_test_runtime=isolate_test_runtime,
        model_config=model_policy,
    )
    if replace_unstarted_successor:
        _retire_planned_successor(root, replace_unstarted_successor, next_run_id or run_id, run_id, before_snap)
    return MigrationRun(run_id, root, read_run_snapshot_readonly(root, run_id))


__all__ = ["continue_from_planner"]
