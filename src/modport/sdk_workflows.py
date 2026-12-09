"""Pure declarative ModPort 2.0.0 workflow orchestration over Immutable Triad @step and AgentApp Roles."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from dispatcher_sdk.workflows import (
    Role, StepHandle, SupervisionPolicy, WorkflowContext,
    WorkflowDefinition, WorkflowEngine, subworkflow, workflow,
)

from .sdk_compat import sdk_state_dir
from .triad_contracts import AGENT_ROLES, STEPS, ensure_steps_loaded

ensure_steps_loaded()

(
    step_source, step_skill_resolve, step_mod_scan, step_codemod, step_preparation,
    step_environment, step_project_init, step_build_prepare, step_early_compile,
    step_migration_inventory, step_implementation, step_goal_prepare,
    step_development_integrate, step_target_build, step_acceptance_preflight,
    step_acceptance_build, step_client_smoke, step_delivery,
    step_artifact_test_execute, step_artifact_test_report, step_skill_lookup, step_skill_publish,
) = (
    STEPS["source"], STEPS["skill_resolve"], STEPS["mod_scan"], STEPS["codemod"], STEPS["preparation"],
    STEPS["environment"], STEPS["project_init"], STEPS["build_prepare"], STEPS["early_compile"],
    STEPS["migration_inventory"], STEPS["implementation"], STEPS["goal_prepare"],
    STEPS["development_integrate"], STEPS["target_build"], STEPS["acceptance_preflight"],
    STEPS["acceptance_build"], STEPS["client_smoke"], STEPS["delivery"],
    STEPS["artifact_test_execute"], STEPS["artifact_test_report"], STEPS["skill_lookup"], STEPS["skill_publish"],
)
(
    role_research_cleanup, role_background, role_migration_plan, role_coder,
    role_code_cleanup, role_code_review, role_final_cleanup, role_platform_diff,
    role_java_diff, role_platform_skill_review, role_java_skill_review, role_supervisor,
) = (
    AGENT_ROLES["research_cleanup"], AGENT_ROLES["background"], AGENT_ROLES["migration_plan"], AGENT_ROLES["coder"],
    AGENT_ROLES["code_cleanup"], AGENT_ROLES["code_review"], AGENT_ROLES["final_cleanup"], AGENT_ROLES["platform_diff"],
    AGENT_ROLES["java_diff"], AGENT_ROLES["platform_skill_review"], AGENT_ROLES["java_skill_review"], AGENT_ROLES["supervisor"],
)

ALL_WORKFLOW_ROLES: dict[str, Role | StepHandle] = {**STEPS, **AGENT_ROLES}


def _rework_limit(req_map: Mapping[str, Any], default: int = 10) -> int:
    raw = req_map.get("max_rework_rounds")
    if raw is None and isinstance(req_map.get("request"), Mapping):
        raw = ((req_map["request"].get("budget") or {}).get("max_rework_rounds"))
    return default if raw is None else max(0, int(raw))


@subworkflow
async def modport_development_subworkflow(
    ctx: WorkflowContext, *, impl: Any, plan: Any, inventory: Any,
    base: Any, env: Any, src: Any, max_rounds: int = 10,
) -> dict[str, Any]:
    impl_snap = await impl if hasattr(impl, "__await__") else impl
    unit_specs = list(impl_snap.data["tasks"])
    unit_ids = [str(u["id"]) for u in unit_specs]
    coder_tickets: dict[str, Any] = {}
    for spec in unit_specs:
        uid = str(spec["id"])
        dep_ts = [coder_tickets[d] for d in (spec.get("dependencies") or ()) if d in coder_tickets]
        goal_t = step_goal_prepare[uid](impl=impl, plan=plan, deps=dep_ts, unit=uid, inventory=inventory, base=base)
        coder_tickets[uid] = role_coder[uid](impl=impl, goal=goal_t, deps=dep_ts, env=env, unit=uid, base=base)
    ordered = [coder_tickets[uid] for uid in unit_ids]
    rework_limit = max(0, int(max_rounds))
    for turn in ctx.converge(
        "development_convergence",
        max_rounds=1 + rework_limit,
        max_stagnant_rounds=3,
        max_rounds_per_target=min(5, 1 + rework_limit),
    ):
        coder_snaps = await ctx.all(ordered)
        integrated = await step_development_integrate(impl=impl, coders=ordered, units=unit_ids, base=base, base_commit=base)
        cleaned = await role_code_cleanup(integrated=integrated, plan=plan, env=env)
        build_snap = await step_target_build(candidate=cleaned, env=env, source=src, base_commit=cleaned)
        if await turn.decide(
            role_code_review,
            build=build_snap,
            cleaned=cleaned,
            integrated=integrated,
            coders=coder_snaps,
            candidate=cleaned,
        ):
            break
    final_coders = await ctx.all(ordered)
    return {
        "units": unit_ids,
        "coder_count": len(final_coders),
        "integrated": integrated.data,
        "cleaned": cleaned,
        "build": build_snap,
    }


@workflow(supervision=SupervisionPolicy(supervisor=role_supervisor, every_assignments=8, max_retries=2))
async def modport_migration_workflow(ctx: WorkflowContext, request: dict[str, Any] | None = None) -> dict[str, Any]:
    req_map = dict(request or {})
    mode = str(req_map.get("workflow_mode") or "migration")
    scope = str(req_map.get("validation_scope") or "full")
    exact_versions = bool(req_map.get("exact_scan_versions", True))
    rework_limit = _rework_limit(req_map)

    if mode == "artifact_verification":
        src = await step_source(req_map)
        env = await step_environment(source=src)
        executed = await step_artifact_test_execute(source=src, env=env)
        report = await step_artifact_test_report(executed=executed, source=src, env=env)
        return report.data

    if mode == "skill_generation":
        src = await step_source(req_map)
        env = await step_environment(source=src)
        lookup = await step_skill_lookup(source=src, env=env)
        for p_turn in ctx.converge("platform_skill_convergence", max_rounds=1 + rework_limit, max_stagnant_rounds=3):
            p_diff = await role_platform_diff(lookup=lookup, env=env)
            if await p_turn.decide(role_platform_skill_review, candidate=p_diff, lookup=lookup):
                break
        for j_turn in ctx.converge("java_skill_convergence", max_rounds=1 + rework_limit, max_stagnant_rounds=3):
            j_diff = await role_java_diff(lookup=lookup, env=env)
            if await j_turn.decide(role_java_skill_review, candidate=j_diff, lookup=lookup):
                break
        published = await step_skill_publish(lookup=lookup, platform_diff=p_diff, java_diff=j_diff)
        return published.data

    src = await step_source(req_map)
    res_clean_t = role_research_cleanup(source=src)
    if exact_versions:
        skills = await step_skill_resolve(source=src)
        scan = await step_mod_scan(source=src, skills=skills)
        codemod = await step_codemod(source=src, scan=scan, skills=skills)
        bg = await role_background(source=src, codemod=codemod)
        prep = await step_preparation(source=src, background=bg)
        env = await step_environment(source=src, prep=prep)
    else:
        bg = await role_background(source=src)
        prep = await step_preparation(source=src, background=bg)
        env = await step_environment(source=src, prep=prep)
        skills = await step_skill_resolve(source=src, env=env)
        scan = await step_mod_scan(source=src, skills=skills)
        codemod = await step_codemod(source=src, scan=scan, skills=skills)

    proj_init_t = step_project_init(source=src, env=env)
    build_prep = await step_build_prepare(env=env, codemod=codemod)
    early_comp = await step_early_compile(build_prep=build_prep, codemod=codemod, env=env, base_commit=build_prep)
    res_clean, proj_init = await ctx.all([res_clean_t, proj_init_t])
    inventory = await step_migration_inventory(
        early_compile=early_comp, scan=scan, codemod=codemod,
        research=res_clean, project_init=proj_init, source=src, base_commit=build_prep,
    )
    plan = await role_migration_plan(inventory=inventory, env=env, skills=skills, base_commit=build_prep)
    impl = await step_implementation(plan=plan, inventory=inventory, env=env, base_commit=build_prep)
    dev_out = await modport_development_subworkflow(
        impl=impl, plan=plan, inventory=inventory, base=build_prep, env=env, src=src, max_rounds=rework_limit,
    )

    cur_build: Any = dev_out
    cur_code: Any = dev_out
    preflight = await step_acceptance_preflight(dev=cur_build, env=env, base_commit=cur_code)
    if scope != "full":
        delivered = await step_delivery(source=src, env=env, build=cur_build, preflight=preflight, base_commit=cur_code)
        return delivered.data

    srv_probe = await step_acceptance_build(preflight=preflight, build=cur_build, env=env, source=src, base_commit=cur_code)
    smoke = await step_client_smoke(server_probe=srv_probe, build=cur_build, env=env, source=src, base_commit=cur_code)
    for rv_turn in ctx.converge(
        "final_cleanup_reverify",
        max_rounds=1 + rework_limit,
        max_stagnant_rounds=3,
        max_rounds_per_target=min(5, 1 + rework_limit),
    ):
        f_clean = await role_final_cleanup(smoke=smoke, build=cur_build, base_commit=cur_code)
        git_changed = bool(f_clean.git_commit and f_clean.git_commit.head_sha != f_clean.git_commit.base_sha)
        if not bool(f_clean.data.get("worktree_modified")) and not git_changed:
            cur_code = f_clean
            break
        re_built = await step_target_build(candidate=f_clean, env=env, source=src, base_commit=f_clean)
        if await rv_turn.decide(role_code_review, build=re_built, final_cleanup=f_clean, candidate=f_clean):
            cur_build, cur_code = re_built, f_clean
            preflight = await step_acceptance_preflight(dev=cur_build, env=env, base_commit=cur_code)
            srv_probe = await step_acceptance_build(preflight=preflight, build=cur_build, env=env, source=src, base_commit=cur_code)
            smoke = await step_client_smoke(server_probe=srv_probe, build=cur_build, env=env, source=src, base_commit=cur_code)
            break
    delivered = await step_delivery(
        source=src, env=env, build=cur_build, preflight=preflight,
        server_probe=srv_probe, client_probe=smoke, final_cleanup=f_clean, base_commit=cur_code,
    )
    return delivered.data


def build_supervised_workflow(*, deadline: float | None = None, max_retries: int = 2, every_assignments: int | None = 8) -> WorkflowDefinition:
    policy = SupervisionPolicy(supervisor=role_supervisor, every_assignments=every_assignments, max_retries=max_retries, deadline=deadline)
    return WorkflowDefinition(modport_migration_workflow.fn, name=modport_migration_workflow.name, supervision=policy)


def open_modport_workflow_engine(
    run_dir: str | Path, *, handlers: Mapping[str, Callable[..., Any]] | None = None,
    agent_app: Any = None, max_workers: int = 8, enable_dbos: bool = False,
) -> WorkflowEngine:
    state_dir = sdk_state_dir(run_dir)
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_dir.chmod(0o700)
    return WorkflowEngine(state_dir, handlers=handlers, agent_app=agent_app, max_workers=max_workers, enable_dbos=enable_dbos)
