"""Declarative handoff mutation contracts for stage boundary testing."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class HandoffMutationCase:
    """One degenerate or adversarial upstream payload mutation."""

    case_id: str
    producer_stage: str
    consumer_stage: str
    mutation: str
    description: str


DEGENERATE_HANDOFF_CASES: tuple[HandoffMutationCase, ...] = (
    HandoffMutationCase(
        case_id="empty_list_implementation_snapshot",
        producer_stage="implementation",
        consumer_stage="development_subworkflow",
        mutation="empty_list",
        description="Upstream implementation snapshot is [] instead of a dict of tasks",
    ),
    HandoffMutationCase(
        case_id="empty_plan_tasks_fallback",
        producer_stage="migration_plan",
        consumer_stage="development_subworkflow",
        mutation="empty_outputs",
        description="Upstream plan/impl contain no valid task IDs; normalize to execute-plan",
    ),
    HandoffMutationCase(
        case_id="null_task_dependencies",
        producer_stage="migration_plan",
        consumer_stage="execution_plan",
        mutation="null_dependencies",
        description="Plan task has dependencies=None instead of []",
    ),
    HandoffMutationCase(
        case_id="empty_outputs_dict_preserved",
        producer_stage="coder",
        consumer_stage="native_stage_runner",
        mutation="empty_outputs",
        description="Settled ticket has explicit outputs={} which must not degrade to sdata wrapper",
    ),
    HandoffMutationCase(
        case_id="non_mapping_last_message_json",
        producer_stage="supervisor_agent",
        consumer_stage="supervisor",
        mutation="empty_list",
        description="Agent writes JSON [] to last_message; supervisor must fail cleanly",
    ),
    HandoffMutationCase(
        case_id="missing_supervisor_incident_details",
        producer_stage="workflow_engine",
        consumer_stage="supervisor",
        mutation="missing_details",
        description="SDK branch fault omits details; host recovers error_code & receipt from disk",
    ),
    HandoffMutationCase(
        case_id="multi_unit_coder_goal_isolation",
        producer_stage="goal_prepare",
        consumer_stage="coder",
        mutation="multi_unit_isolation",
        description="Unit u1 coder_goal must not leak into unit u2 when u2 has no goal_prepare",
    ),
    HandoffMutationCase(
        case_id="non_coder_rework_context_propagation",
        producer_stage="platform_skill_review",
        consumer_stage="platform_diff",
        mutation="rework_feedback",
        description="rev > 1 non-coder reworkable stage receives recovered_rework_request and working_goal",
    ),
)


def mutate_snapshot_payload(kind: str, baseline: Any = None) -> Any:
    """Return a canonical mutated payload matching a named boundary fault."""
    if kind == "empty_list":
        return []
    if kind == "empty_dict":
        return {}
    if kind == "none":
        return None
    if kind == "empty_outputs":
        return {"status": "completed", "outputs": {}, "detail": ""}
    if kind == "blank_task_ids":
        return {"plan_tasks": [{"id": ""}, {"id": "   "}]}
    if kind == "null_dependencies":
        return {"tasks": [{"id": "t1", "objective": "Fix block", "owned_paths": ["src/A.java"], "dependencies": None, "acceptance": ["Compiles"]}]}
    return baseline
