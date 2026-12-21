"""Cleanroom ModPort 2.0.0 converged workflow definition (NEWEST_WORKFLOW_VERSION = 1)."""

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
PLANNER_STAGES = frozenset({"architect", "skill_diff", "environment_repair"})
CLEANUP_STAGES: tuple[str, ...] = ()

REPAIR_POLICY = {
    "format_retries_per_stage": 0, "stagnant_failures_before_diagnosis": 2,
    "stagnant_failures_before_stop": 3, "planning_rounds": 1,
    "final_gate_stagnant_rounds": 3, "final_gate_max_rounds_per_behavior": 4,
}
FATAL_ERRORS = frozenset({
    "command_artifact_invalid", "acceptance_rubric_invalid", "locked_artifact_invalid",
    "budget_exhausted", "build_sandbox_unavailable", "dependency_rate_limited",
    "dependency_resolution_failed", "source_history_invalid",
    "contract_source_mismatch", "planning_artifact_invalid",
})

PROBE_STAGES = ("probe_prepare", "probe_adapter", "probe_validate", "probe_lock")
EARLY_STAGES = (
    "source", "environment", "codemod_prepare", "architect", "compile_inventory",
)
MAIN_STAGES = EARLY_STAGES + (
    "plan_lock", "coder", "target_integrate_build", "target_verify", "code_review", "delivery",
)
ARTIFACT_VERIFICATION_STAGES = ("source", "environment", "target_verify", "artifact_test_report")
SKILL_GENERATION_STAGES = (
    "source", "environment", "skill_lookup", "skill_diff", "skill_review", "skill_publish",
)
SUPPORT_STAGES = ("environment_repair", SUPERVISOR_STAGE)
STAGE_IDS = tuple(dict.fromkeys(MAIN_STAGES + PROBE_STAGES + ARTIFACT_VERIFICATION_STAGES + SKILL_GENERATION_STAGES + SUPPORT_STAGES))

AGENT_STAGES = frozenset({
    "environment_repair",
    "architect", "coder", "code_review", "skill_diff", "skill_review", "probe_adapter", SUPERVISOR_STAGE,
})
REVIEW_STAGES = frozenset({"code_review", "skill_review"})

DEPENDENCIES = {
    "source": (),
    "environment": ("source",),
    "environment_repair": ("environment",),
    "probe_prepare": ("environment",),
    "probe_adapter": ("probe_prepare",),
    "probe_validate": ("probe_adapter",),
    "probe_lock": ("probe_prepare",),
    "codemod_prepare": ("source", "environment"),
    "architect": ("codemod_prepare",),
    "compile_inventory": ("architect",),
    "plan_lock": ("compile_inventory",),
    "coder": ("plan_lock",),
    "target_integrate_build": ("coder",),
    "target_verify": ("target_integrate_build", "probe_lock"),
    "code_review": ("target_verify",),
    "delivery": ("code_review",),
    "artifact_test_report": ("target_verify",),
    "skill_lookup": ("environment",),
    "skill_diff": ("skill_lookup",),
    "skill_review": ("skill_diff",),
    "skill_publish": ("skill_review",),
    SUPERVISOR_STAGE: (),
}
NEXT_STAGE = dict(zip(MAIN_STAGES, MAIN_STAGES[1:]))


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

    def to_dict(self, *, include_probe_stages: bool = True):
        if type(self.version) is not int or self.version != WORKFLOW_VERSION:
            raise ValueError(f"ModPort 2.0.0 supports only workflow_version={WORKFLOW_VERSION}")
        mode = self.request.get("workflow_mode", "migration")
        scope = self.request.get("validation_scope", "full")
        full = mode == "migration" and scope == "full"
        use_probe = include_probe_stages and (mode == "artifact_verification" or full)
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
            if use_probe:
                for ps in PROBE_STAGES:
                    deps[ps] = tuple(DEPENDENCIES[ps])
                deps["target_verify"] = ("environment", "probe_lock")
                stage_list = [*main, *PROBE_STAGES, SUPERVISOR_STAGE]
            else:
                stage_list = [*main, SUPERVISOR_STAGE]
            next_stage = dict(zip(main, main[1:]))
            validation_policy = {"scope": "artifact_verification", "required_checks": ["manifest_alignment", "neoforge_server_probe", "neoforge_client_probe"], "deferred_checks": ["full_mod_behavior_equivalence"], "required_behavior_completion": False, **base_vpolicy}
        elif mode == "skill_generation":
            main, early = list(SKILL_GENERATION_STAGES), ["source", "environment"]
            deps = {**{s: tuple(DEPENDENCIES[s]) for s in main}, "environment": ("source",)}
            stage_list, next_stage = [*main, SUPERVISOR_STAGE], dict(zip(main, main[1:]))
            validation_policy = {"scope": "skill_generation", "required_checks": [], "deferred_checks": [], "acceptance_status": "unverified"}
        else:
            early = list(EARLY_STAGES)
            main = list(MAIN_STAGES)
            included = tuple(dict.fromkeys([*main, *(PROBE_STAGES if use_probe else ()), SUPERVISOR_STAGE]))
            deps = {s: tuple(DEPENDENCIES[s]) for s in included}
            if not use_probe:
                deps["target_verify"] = ("target_integrate_build",)
            next_stage = dict(zip(main, main[1:]))
            stage_list = included
            req_checks = ["manifest_alignment", "neoforge_server_probe", "neoforge_client_probe"] if full else ["manifest_alignment", "target_compile", "target_package"]
            def_checks = ["full_mod_behavior_equivalence"] if full else ["neoforge_server_probe", "neoforge_client_probe", "target_gametests", "full_mod_behavior_equivalence"]
            validation_policy = {"scope": scope, "required_checks": req_checks, "deferred_checks": def_checks, **base_vpolicy}

        stages = [
            {"stage_id": s, "handler_id": f"modport.{s}", "depends_on": list(deps.get(s, DEPENDENCIES.get(s, ()))), "agent": s in AGENT_STAGES}
            for s in (*stage_list, "environment_repair")
        ]
        return {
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

    def sha256(self):
        return digest(self.to_dict())


def compile_migration_workflow(request: MigrationRequest, *, version: int | None = None) -> WorkflowDefinition:
    request.validate()
    if version is not None and (type(version) is not int or version != WORKFLOW_VERSION):
        raise ValueError(f"ModPort 2.0.0 supports only workflow_version={WORKFLOW_VERSION}")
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
    current = WorkflowDefinition(canonical_request, version=WORKFLOW_VERSION).to_dict(include_probe_stages=True)
    current["request"] = canonical_request
    compat_pre_probe = WorkflowDefinition(canonical_request, version=WORKFLOW_VERSION).to_dict(include_probe_stages=False)
    compat_pre_probe["request"] = canonical_request
    version = source.get("workflow_version")
    source_dict = dict(source)
    supported = [current, compat_pre_probe]
    for definition in (current, compat_pre_probe):
        policy = definition["agent_model_policy"]
        overrides = {k: v for k, v in policy["stage_overrides"].items() if k != "environment_repair"}
        supported.append({**definition, "stages": definition["stages"][:-1],
                          "agent_model_policy": {**policy, "stage_overrides": overrides}})
    if type(version) is not int or version != WORKFLOW_VERSION or source_dict not in supported:
        raise ValueError("only the current workflow definition (v1) is supported by this host")
    return source_dict
