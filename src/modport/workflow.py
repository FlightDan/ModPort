"""Cleanroom ModPort 2.0.0 workflow definition (NEWEST_WORKFLOW_VERSION = 1)."""

from collections.abc import Mapping
from dataclasses import dataclass

from .contracts import FORMAT_VERSION
from .evidence import digest
from .models import MigrationRequest
from .workflow_version import NEWEST_WORKFLOW_VERSION as WORKFLOW_VERSION

DEFAULT_AGENT_MODEL = "bailian/deepseek-v4-flash-0731"
DEFAULT_REASONING_EFFORT = "xhigh"
PLANNER_MODEL = "bailian/deepseek-v4-flash-0731"
PLANNER_REASONING_EFFORT = "xhigh"

SUPERVISOR_STAGE = "supervisor"
PARTIAL_TARGET_BUILD_STAGE = "target_partial_build"
PLANNER_STAGES = frozenset({"migration_plan", "platform_diff", "java_diff"})
CLEANUP_STAGES = ("research_cleanup", "code_cleanup")

REPAIR_POLICY = {
    "format_retries_per_stage": 0, "stagnant_failures_before_diagnosis": 2,
    "stagnant_failures_before_stop": 3, "planning_rounds": 1,
    "final_gate_stagnant_rounds": 3, "final_gate_max_rounds_per_behavior": 5,
}
FATAL_ERRORS = frozenset({
    "command_artifact_invalid", "acceptance_rubric_invalid", "locked_artifact_invalid",
    "budget_exhausted", "build_sandbox_unavailable", "dependency_rate_limited",
    "dependency_resolution_failed", "source_history_invalid",
    "contract_source_mismatch", "planning_artifact_invalid",
})

EARLY_STAGES = (
    "source", "research_cleanup", "skill_resolve", "mod_scan", "codemod",
    "background", "preparation", "environment", "project_init", "build_prepare", "early_compile",
)
MAIN_STAGES = EARLY_STAGES + (
    "migration_inventory", "migration_plan", "implementation", "development_integrate",
    "code_cleanup", "target_build", "code_review", "acceptance_preflight",
    "acceptance_build", "client_smoke", "final_cleanup", "delivery",
)
ARTIFACT_VERIFICATION_STAGES = ("source", "environment", "artifact_test_execute", "artifact_test_report")
SKILL_GENERATION_STAGES = (
    "source", "environment", "skill_lookup", "platform_diff", "java_diff",
    "platform_skill_review", "java_skill_review", "skill_publish",
)
SUPPORT_STAGES = ("goal_prepare", "coder", SUPERVISOR_STAGE)
STAGE_IDS = tuple(dict.fromkeys(MAIN_STAGES + ARTIFACT_VERIFICATION_STAGES + SKILL_GENERATION_STAGES + SUPPORT_STAGES))

AGENT_STAGES = frozenset({
    "research_cleanup", "background", "migration_plan", "coder", "code_cleanup",
    "code_review", "final_cleanup", "platform_diff", "java_diff",
    "platform_skill_review", "java_skill_review", SUPERVISOR_STAGE,
})
REVIEW_STAGES = frozenset({"code_review", "platform_skill_review", "java_skill_review"})

DEPENDENCIES = {
    "source": (), "research_cleanup": ("source",),
    "skill_resolve": ("source",), "mod_scan": ("skill_resolve",), "codemod": ("mod_scan",),
    "background": ("codemod",), "preparation": ("background",), "environment": ("preparation",),
    "project_init": ("environment",), "build_prepare": ("environment", "codemod"),
    "early_compile": ("build_prepare", "codemod"),
    "migration_inventory": ("early_compile", "research_cleanup"),
    "migration_plan": ("migration_inventory",), "implementation": ("migration_plan",),
    "goal_prepare": ("implementation",), "coder": ("goal_prepare",),
    "development_integrate": ("implementation",), "code_cleanup": ("development_integrate",),
    "target_build": ("code_cleanup",), "code_review": ("target_build",),
    "acceptance_preflight": ("code_review",), "acceptance_build": ("acceptance_preflight",),
    "client_smoke": ("acceptance_build",), "final_cleanup": ("client_smoke",),
    "delivery": ("final_cleanup",),
    "artifact_test_execute": ("environment",), "artifact_test_report": ("artifact_test_execute",),
    "skill_lookup": ("environment",), "platform_diff": ("skill_lookup",), "java_diff": ("skill_lookup",),
    "platform_skill_review": ("platform_diff",), "java_skill_review": ("java_diff",),
    "skill_publish": ("platform_skill_review", "java_skill_review"),
    SUPERVISOR_STAGE: (),
}
NEXT_STAGE = {**dict(zip(MAIN_STAGES, MAIN_STAGES[1:])), "final_cleanup": "target_build"}


def agent_model_policy(version=None, stage=None, model_policy=None):
    """Select the configured role/stage model without legacy version switches."""
    del version
    if model_policy is not None:
        from .model_policy import resolve_model
        return resolve_model(model_policy, stage)
    if stage in (PLANNER_STAGES | {SUPERVISOR_STAGE} | REVIEW_STAGES):
        return PLANNER_MODEL, PLANNER_REASONING_EFFORT
    return DEFAULT_AGENT_MODEL, DEFAULT_REASONING_EFFORT


def _exact_scan_versions(request):
    keys = ("source_minecraft", "source_loader_version", "source_java", "target_minecraft", "target_loader_version", "target_java")
    return all(request.get(key) not in (None, "") for key in keys)


def stage_routes(header):
    """Return frozen routing tables from the compiled workflow definition."""
    d = header.get("definition", header)
    deps = {row["stage_id"]: tuple(row["depends_on"]) for row in d.get("stages", [])} or DEPENDENCIES
    return tuple(d.get("main_stages", MAIN_STAGES)), tuple(d.get("early_stages", EARLY_STAGES)), d.get("next_stage", NEXT_STAGE), deps


def agent_stage(header, stage):
    for row in header.get("definition", header).get("stages", []):
        if row["stage_id"] == stage:
            return bool(row["agent"])
    return stage in AGENT_STAGES


@dataclass(frozen=True)
class WorkflowDefinition:
    request: dict
    version: int = WORKFLOW_VERSION

    def to_dict(self):
        if type(self.version) is not int or self.version != WORKFLOW_VERSION:
            raise ValueError(f"ModPort 2.0.0 supports only workflow_version={WORKFLOW_VERSION}")
        mode = self.request.get("workflow_mode", "migration")
        scope = self.request.get("validation_scope", "full")
        full = mode == "migration" and scope == "full"
        model, effort = agent_model_policy()

        base_vpolicy = {
            "acceptance_status": "unverified", "required_hard_gates": True,
            "source_assumption": "user_confirmed_functional", "source_behavior_basis": "source_reading",
            "source_runtime_tests": False, "target_execution": "deterministic_hard_gates",
            "pending_verification": ["custom_gameplay_semantics", "gui_visual_layout_and_interaction", "multiplayer_and_edge_case_interactions"],
        }
        if mode == "artifact_verification":
            main, early = list(ARTIFACT_VERIFICATION_STAGES), []
            deps = {s: (() if i == 0 else (main[i - 1],)) for i, s in enumerate(main)}
            stage_list, next_stage = [*main, SUPERVISOR_STAGE], dict(zip(main, main[1:]))
            validation_policy = {"scope": "artifact_verification", "required_checks": ["manifest_alignment", "neoforge_server_probe", "neoforge_client_probe"], "deferred_checks": ["full_mod_behavior_equivalence"], "required_behavior_completion": False, **base_vpolicy}
        elif mode == "skill_generation":
            main, early = list(SKILL_GENERATION_STAGES), ["source", "environment"]
            deps = {**{s: tuple(DEPENDENCIES[s]) for s in main}, "environment": ("source",)}
            stage_list, next_stage = [*main, SUPERVISOR_STAGE], dict(zip(main, main[1:]))
            validation_policy = {"scope": "skill_generation", "required_checks": [], "deferred_checks": [], "acceptance_status": "unverified"}
        else:
            deferred = set() if full else {"acceptance_build", "client_smoke", "final_cleanup"}
            early = [s for s in EARLY_STAGES if s not in deferred]
            main = [s for s in MAIN_STAGES if s not in deferred]
            deps = {s: tuple(DEPENDENCIES[s]) for s in STAGE_IDS if s in main or s in SUPPORT_STAGES}
            if not _exact_scan_versions(self.request):
                deps.update(
                    background=("source",), preparation=("background",), environment=("preparation",),
                    skill_resolve=("environment",), mod_scan=("skill_resolve",), codemod=("mod_scan",),
                )
            if not full:
                deps.update(
                    target_build=("code_cleanup",), acceptance_preflight=("code_review",),
                    delivery=("acceptance_preflight",),
                )
            next_stage = {**dict(zip(main, main[1:])), **({"final_cleanup": "target_build"} if full else {})}
            stage_list = tuple(dict.fromkeys([*main, "goal_prepare", "coder", SUPERVISOR_STAGE]))
            req_checks = ["manifest_alignment", "neoforge_server_probe", "neoforge_client_probe"] if full else ["manifest_alignment", "target_compile", "target_package"]
            def_checks = ["full_mod_behavior_equivalence"] if full else ["neoforge_server_probe", "neoforge_client_probe", "target_gametests", "full_mod_behavior_equivalence"]
            validation_policy = {"scope": scope, "required_checks": req_checks, "deferred_checks": def_checks, **base_vpolicy}

        stages = [
            {"stage_id": s, "handler_id": f"modport.{s}", "depends_on": list(deps.get(s, DEPENDENCIES.get(s, ()))), "agent": s in AGENT_STAGES}
            for s in stage_list
        ]
        result = {
            "format_version": FORMAT_VERSION, "workflow_type": "modport." + mode,
            "workflow_version": WORKFLOW_VERSION, "request": self.request,
            "stages": stages, "main_stages": main, "early_stages": early, "next_stage": next_stage,
            "repair_policy": dict(REPAIR_POLICY), "gate_policy": {"mode": "disabled", "automatic_rework": False},
            "budget": self.request["budget"],
            "planning_policy": {"steps": ["plan", "dispatch"], "review_replan_allowed": False, "rework_trigger": "explicit_toolcall"},
            "agent_model_policy": {
                "model": model, "reasoning_effort": effort,
                "applies_to": "default_for_run_agents_and_prompt_summaries",
                "stage_overrides": {
                    s: {"model": PLANNER_MODEL, "reasoning_effort": PLANNER_REASONING_EFFORT}
                    for s in sorted(PLANNER_STAGES | {SUPERVISOR_STAGE} | REVIEW_STAGES)
                },
            },
            "agent_backend_policy": {"backend": "dispatcher_sdk.agents", "adapter": "bash", "in_process_tools": True, "model_provider": "bailian"},
            "validation_policy": validation_policy,
            "progress_supervision_policy": {
                "enabled": True, "observation_interval_seconds": 600, "idle_windows_before_review": 3,
                "assignment_deadline": "original_run_deadline", "rework_round_limit": None,
                "termination_authority": "supervisor", "shared_assignment_budget": True,
            },
            "failure_supervision_policy": {
                "mode": "supervisor_first", "trigger": "failed_execution_or_business_result_or_run_finish",
                "independent_of_liveness_watchdog": True,
            },
        }
        if full:
            result["final_cleanup_policy"] = {
                "enabled": True, "once_per_run": True, "after_stage": "client_smoke",
                "reverify_stages": ["target_build", "code_review", "acceptance_preflight", "acceptance_build", "client_smoke", "delivery"],
                "revalidation": "deterministic_hard_gates", "independent_review": True,
            }
        return result

    def sha256(self):
        return digest(self.to_dict())


def compile_migration_workflow(request: MigrationRequest, *, version: int | None = None) -> WorkflowDefinition:
    request.validate()
    if version is not None and (type(version) is not int or version != WORKFLOW_VERSION):
        raise ValueError(f"ModPort 2.0.0 supports only workflow_version={WORKFLOW_VERSION}")
    if request.budget.max_seconds is None:
        raise ValueError("Progress-supervised Runs require a finite overall max_seconds budget")
    return WorkflowDefinition(request.to_dict(), version=WORKFLOW_VERSION)


def validate_frozen_definition(header):
    """Authenticate a frozen Run header against the single current workflow definition."""
    if not isinstance(header, Mapping):
        raise TypeError("frozen header must be a mapping")
    request_value, source = header.get("request"), header.get("definition")
    if not isinstance(request_value, Mapping) or not isinstance(source, Mapping):
        raise ValueError("frozen header requires request and definition mappings")
    request = MigrationRequest.from_mapping(request_value)
    canonical_request = request.to_dict()
    if canonical_request != dict(request_value):
        raise ValueError("frozen request is not canonical")
    current = compile_migration_workflow(request).to_dict()
    current["request"] = canonical_request
    version = source.get("workflow_version")
    if type(version) is not int or version != WORKFLOW_VERSION or dict(source) != current:
        raise ValueError("only the current workflow definition (v1) is supported by this host")
    return current
