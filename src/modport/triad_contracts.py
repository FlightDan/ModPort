"""Authoritative Immutable Triad schemas, artifact contracts, and declarative Agent spec for all 34 ModPort stages."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import functools
from pathlib import Path
from typing import Any

from dispatcher_sdk.workflows import BuildCacheMount, Role, StepContext, StepHandle, roles_from_spec, step


def _obj(req: Mapping[str, Any], *, opt: Mapping[str, Any] | None = None, extra: bool = True) -> dict[str, Any]:
    return {"type": "object", "properties": {**dict(req), **dict(opt or {})}, "required": sorted(req), "additionalProperties": extra}


def _step_cfg(
    inp: Any,
    out: Any,
    declared: Mapping[str, Any],
    consumed: Mapping[str, str],
    *,
    req_git: bool = False,
    prod_git: bool = False,
    writable: tuple[str, ...] | None = None,
    ignored: tuple[str, ...] = (),
    mounts: Any = None,
) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "input_schema": inp, "output_schema": out,
        "declared_artifacts": dict(declared), "consumed_artifacts": dict(consumed),
        "requires_git_commit": req_git, "produces_git_commit": prod_git,
    }
    if writable is not None:
        cfg["writable_paths"] = writable
    if ignored:
        cfg["ignored_paths"] = ignored
    if mounts is not None:
        cfg["cache_mounts"] = mounts
    return cfg


S_NE: dict[str, Any] = {"type": "string", "minLength": 1}
S_ANY: dict[str, Any] = {"type": "string"}
S_NULL: dict[str, Any] = {"type": ["string", "null"]}
I_NN: dict[str, Any] = {"type": "integer", "minimum": 0}
I_POS: dict[str, Any] = {"type": "integer", "minimum": 1}
B_T: dict[str, Any] = {"type": "boolean"}
S_LIST: dict[str, Any] = {"type": "array", "items": {"type": "string"}}

REQUEST_ENVELOPE_SCHEMA = _obj(
    {},
    opt={
        "run_id": S_NE,
        "mod_id": S_ANY,
        "workflow_mode": {"type": "string", "enum": ["migration", "artifact_verification", "skill_generation"], "default": "migration"},
        "validation_scope": {"type": "string", "enum": ["full", "compile_package", "artifact_verification", "skill_generation"], "default": "full"},
        "exact_scan_versions": B_T,
        "max_rework_rounds": I_NN,
        "request": {"type": "object"},
        "run_dir": S_ANY,
    },
)
SOURCE_OUT_SCHEMA = _obj({
    "mod_id": S_NE, "source_commit": S_NE, "source_minecraft": S_ANY,
    "target_minecraft": S_ANY, "source_loader": S_NE, "target_loader": S_NE, "workflow_mode": S_NE,
})
SKILL_RESOLVE_OUT_SCHEMA = _obj({"resolved_kinds": S_LIST, "missing_kinds": S_LIST, "exact_versions": B_T})
MOD_SCAN_OUT_SCHEMA = _obj({"scan_complete": B_T, "candidate_commit": S_NE, "finding_count": I_NN, "known_gap_count": I_NN})
CODEMOD_OUT_SCHEMA = _obj({
    "product_state": {"type": "string", "enum": ["produced", "empty_valid"]},
    "before_commit": S_NE, "after_commit": S_NE, "applied_changes": I_NN,
})
PREP_OUT_SCHEMA = _obj({"schema_version": {"type": "integer", "const": 1}, "source_loader_version": S_NE, "source_java": S_NE, "evidence_count": I_POS})
ENV_OUT_SCHEMA = _obj({"minecraft_version": S_NE, "neoforge_version": S_NE, "java_version": I_POS, "gradle_version": S_NE})
PROJECT_INIT_OUT_SCHEMA = _obj({"subprojects": S_LIST, "build_files": S_LIST, "has_gradle_wrapper": B_T})
BUILD_PREP_OUT_SCHEMA = _obj({
    "product_state": {"type": "string", "enum": ["produced", "empty_valid", "unavailable"]},
    "preparation_status": S_NE, "changed_paths": S_LIST,
})
EARLY_COMPILE_OUT_SCHEMA = _obj({
    "compile_status": {"type": "string", "enum": ["completed", "failed"]},
    "process_executed": B_T, "compile_scope": S_NE, "diagnostic_code": S_NULL,
})
RESEARCH_CLEANUP_OUT_SCHEMA = _obj({"summary": S_NE, "key_files": S_LIST})
BACKGROUND_OUT_SCHEMA = _obj({"summary": S_NE, "uncertainties": S_LIST})
INVENTORY_OUT_SCHEMA = _obj({"candidate_id": S_NE, "file_count": I_NN, "issue_count": I_NN, "source_scan_complete": B_T})
MIGRATION_PLAN_OUT_SCHEMA = _obj({"task_count": I_POS, "task_ids": {"type": "array", "items": S_NE, "minItems": 1, "default": ["unit_core"]}})
TASK_SPEC_SCHEMA = _obj({
    "id": {"type": "string", "minLength": 1, "default": "unit_core"},
    "dependencies": {"type": "array", "items": S_NE, "default": []},
    "owned_paths": {"type": "array", "items": S_NE, "minItems": 1, "default": ["src/main/**"]},
})
IMPL_OUT_SCHEMA = _obj({
    "development_base": S_NE,
    "tasks": {"type": "array", "items": TASK_SPEC_SCHEMA, "minItems": 1},
    "unit_ids": {"type": "array", "items": S_NE, "minItems": 1, "default": ["unit_core"]},
})
GOAL_OUT_SCHEMA = _obj({"task_id": S_NE, "owned_paths": {"type": "array", "items": S_NE, "minItems": 1}, "acceptance_count": I_NN, "check_count": I_NN})
CODER_OUT_SCHEMA = _obj({"unit": S_NE, "status": {"type": "string", "const": "completed"}, "touched_files": S_LIST})
INTEGRATE_OUT_SCHEMA = _obj({"merged_head_sha": S_NE, "integrated_units": {"type": "array", "items": S_NE, "minItems": 1}, "changed_paths": S_LIST})
CLEANUP_OUT_SCHEMA = _obj({"modified": B_T, "summary": S_NE})
TARGET_BUILD_OUT_SCHEMA = _obj({
    "status": {"type": "string", "enum": ["passed", "failed"]}, "primary_jar_rel": S_NE,
    "jar_count": I_POS, "alignment_status": {"type": "string", "enum": ["passed", "failed"]},
})
DEV_SUBWF_OUT_SCHEMA = _obj({
    "units": {"type": "array", "items": S_NE, "minItems": 1}, "coder_count": I_POS,
    "integrated": INTEGRATE_OUT_SCHEMA, "cleaned": CLEANUP_OUT_SCHEMA, "build": TARGET_BUILD_OUT_SCHEMA,
})
BUILD_OR_DEV_SCHEMA: dict[str, Any] = {"anyOf": [DEV_SUBWF_OUT_SCHEMA, TARGET_BUILD_OUT_SCHEMA]}
FINAL_CLEANUP_OUT_SCHEMA = _obj({"worktree_modified": B_T, "summary": S_NE})
CANDIDATE_CLEANUP_SCHEMA: dict[str, Any] = {"anyOf": [CLEANUP_OUT_SCHEMA, FINAL_CLEANUP_OUT_SCHEMA]}
PREFLIGHT_OUT_SCHEMA = _obj({"status": {"type": "string", "const": "passed"}, "java_version": I_POS, "forbidden_imports": S_LIST})
SERVER_PROBE_OUT_SCHEMA = _obj({"status": {"type": "string", "enum": ["passed", "unverified"]}, "process_executed": B_T, "loaded_mods": S_LIST, "errors": S_LIST})
CLIENT_PROBE_OUT_SCHEMA = _obj({"status": {"type": "string", "enum": ["passed", "unverified"]}, "process_executed": B_T, "reached_title": B_T, "loaded_mods": S_LIST})
JAR_META_SCHEMA = _obj({"name": S_NE, "relative_path": S_NE, "size_bytes": I_NN})
DELIVERY_OUT_SCHEMA = _obj({
    "status": {"type": "string", "enum": ["succeeded", "unverified"]},
    "hard_gates_status": {"type": "string", "const": "passed"},
    "acceptance_status": {"type": "string", "const": "unverified"},
    "jars": {"type": "array", "items": JAR_META_SCHEMA, "minItems": 1},
})
ARTIFACT_EXEC_OUT_SCHEMA = _obj({"alignment_status": S_NE, "server_probe_status": S_NE, "client_probe_status": S_NE})
ARTIFACT_REPORT_OUT_SCHEMA = _obj({"status": S_NE, "hard_gates_status": S_NE, "acceptance_status": {"type": "string", "const": "unverified"}})
SKILL_LOOKUP_OUT_SCHEMA = _obj({"requested_kinds": S_LIST, "reusable_kinds": S_LIST, "identities": {"type": "object"}})
SKILL_DIFF_OUT_SCHEMA = _obj({"kind": {"type": "string", "enum": ["platform", "java"]}, "skill_id": S_NE, "rule_count": I_NN})
SKILL_PUBLISH_OUT_SCHEMA = _obj({"published_skills": S_LIST, "store_path": S_NE})
DECISION_SCHEMA = _obj(
    {"action": {"type": "string", "enum": ["ok", "rework", "retry", "wait", "waive", "escalate", "abort"]}},
    opt={
        "target": S_NULL, "instructions": S_NULL, "wait_key": S_NULL, "fallback_data": {},
        "report": {"type": ["object", "null"]}, "reason": S_NULL,
        "progress_metric": {"type": ["number", "null"]}, "data": {"type": ["object", "null"]},
    },
)
SUPERVISOR_INPUT_SCHEMA = _obj({}, opt={"kind": S_ANY, "ticket_id": S_ANY, "role": S_ANY, "error": {}, "message": S_ANY})


def build_cache_mounts_factory() -> tuple[BuildCacheMount, ...]:
    """Resolve host-shared read-only Gradle/Minecraft caches via O(1) symlink mounts."""
    from .shared_environment import storage_root

    base = storage_root() / "toolchains" / "gradle-cache"
    gradle_bc, mc_arts = base / "build-cache-v1", base / "minecraft-artifacts"
    gradle_bc.mkdir(parents=True, exist_ok=True)
    mc_arts.mkdir(parents=True, exist_ok=True)
    return (
        BuildCacheMount(source_dir=gradle_bc, target_rel=".modport/caches/gradle-build-cache", read_only=True, strategy="symlink"),
        BuildCacheMount(source_dir=mc_arts, target_rel=".modport/caches/minecraft-artifacts", read_only=True, strategy="symlink"),
    )


BUILD_IGNORED_PATHS = ("build/**", "*/build/**", "*/*/build/**", ".gradle/**")
CODEMOD_WRITABLE_PATHS = ("src/**", "*/src/**", "*/*/src/**", "build.gradle*", "*/build.gradle*", "*/*/build.gradle*", "gradle.properties", "settings.gradle*")
BUILD_PREP_WRITABLE_PATHS = ("build.gradle", "build.gradle.kts", "build.gradle*", "*/build.gradle*", "*/*/build.gradle*", "settings.gradle*", "gradle.properties", "gradle/wrapper/**", "gradlew*")

STEP_SPECS: dict[str, dict[str, Any]] = {
    "source": _step_cfg(
        REQUEST_ENVELOPE_SCHEMA, SOURCE_OUT_SCHEMA,
        {"source_meta": ".modport/out/source.json", "source_manifest": ".modport/out/source-manifest.json", "handoff_jar": {"path": ".modport/out/handoff.jar", "required": False}},
        {}, prod_git=True,
    ),
    "skill_resolve": _step_cfg(
        _obj({"source": SOURCE_OUT_SCHEMA}, opt={"env": ENV_OUT_SCHEMA}), SKILL_RESOLVE_OUT_SCHEMA,
        {"resolved_skills": ".modport/out/resolved-skills.json"}, {"source_meta": ".modport/in/source.json"},
    ),
    "mod_scan": _step_cfg(
        _obj({"source": SOURCE_OUT_SCHEMA, "skills": SKILL_RESOLVE_OUT_SCHEMA}), MOD_SCAN_OUT_SCHEMA,
        {"mod_scan_report": ".modport/out/mod-scan.json"}, {"resolved_skills": ".modport/in/resolved-skills.json"}, req_git=True,
    ),
    "codemod": _step_cfg(
        _obj({"source": SOURCE_OUT_SCHEMA, "scan": MOD_SCAN_OUT_SCHEMA, "skills": SKILL_RESOLVE_OUT_SCHEMA}), CODEMOD_OUT_SCHEMA,
        {"codemod_report": ".modport/out/codemod.json", "codemod_plan": ".modport/out/codemod-plan.json", "dependency_symbols": ".modport/out/dependency-symbols.json"},
        {"mod_scan_report": ".modport/in/mod-scan.json", "resolved_skills": ".modport/in/resolved-skills.json"},
        req_git=True, prod_git=True, writable=CODEMOD_WRITABLE_PATHS,
    ),
    "preparation": _step_cfg(
        _obj({"source": SOURCE_OUT_SCHEMA, "background": BACKGROUND_OUT_SCHEMA}), PREP_OUT_SCHEMA,
        {"source_preparation": ".modport/out/preparation.json"},
        {"source_meta": ".modport/in/source.json", "background_doc": ".modport/in/background.md"}, req_git=True,
    ),
    "environment": _step_cfg(
        _obj({"source": SOURCE_OUT_SCHEMA}, opt={"prep": PREP_OUT_SCHEMA}), ENV_OUT_SCHEMA,
        {"locked_manifest": ".modport/out/locked-manifest.json", "mdk_bundle": ".modport/out/mdk-files.json"},
        {"source_meta": ".modport/in/source.json"},
    ),
    "project_init": _step_cfg(
        _obj({"source": SOURCE_OUT_SCHEMA, "env": ENV_OUT_SCHEMA}), PROJECT_INIT_OUT_SCHEMA,
        {"project_init_doc": ".modport/out/project-init.md"},
        {"locked_manifest": ".modport/in/locked-manifest.json", "source_manifest": ".modport/in/source-manifest.json"}, req_git=True,
    ),
    "build_prepare": _step_cfg(
        _obj({"env": ENV_OUT_SCHEMA, "codemod": CODEMOD_OUT_SCHEMA}), BUILD_PREP_OUT_SCHEMA,
        {"build_preparation_result": ".modport/out/build-preparation-result.json"},
        {"locked_manifest": ".modport/in/locked-manifest.json", "mdk_bundle": ".modport/in/mdk-files.json", "codemod_report": ".modport/in/codemod.json"},
        req_git=True, prod_git=True, writable=BUILD_PREP_WRITABLE_PATHS,
    ),
    "early_compile": _step_cfg(
        _obj({"build_prep": BUILD_PREP_OUT_SCHEMA, "codemod": CODEMOD_OUT_SCHEMA, "env": ENV_OUT_SCHEMA}, opt={"base_commit": BUILD_PREP_OUT_SCHEMA}),
        EARLY_COMPILE_OUT_SCHEMA,
        {"early_compile_report": ".modport/out/early-compile.json", "early_compile_log": ".modport/out/early-compile.log"},
        {"locked_manifest": ".modport/in/locked-manifest.json", "build_preparation_result": ".modport/in/build-preparation-result.json", "codemod_report": ".modport/in/codemod.json"},
        req_git=True, ignored=BUILD_IGNORED_PATHS, mounts=build_cache_mounts_factory,
    ),
    "migration_inventory": _step_cfg(
        _obj(
            {"early_compile": EARLY_COMPILE_OUT_SCHEMA, "scan": MOD_SCAN_OUT_SCHEMA, "codemod": CODEMOD_OUT_SCHEMA, "research": RESEARCH_CLEANUP_OUT_SCHEMA, "project_init": PROJECT_INIT_OUT_SCHEMA, "source": SOURCE_OUT_SCHEMA},
            opt={"base_commit": BUILD_PREP_OUT_SCHEMA},
        ),
        INVENTORY_OUT_SCHEMA,
        {"migration_inventory": ".modport/out/migration-inventory.json"},
        {
            "mod_scan_report": ".modport/in/mod-scan.json", "early_compile_report": ".modport/in/early-compile.json",
            "early_compile_log": ".modport/in/early-compile.log", "dependency_symbols": ".modport/in/dependency-symbols.json",
            "source_manifest": ".modport/in/source-manifest.json", "research_index": ".modport/in/research-index.md",
            "project_init_doc": ".modport/in/project-init.md",
        },
        req_git=True,
    ),
    "implementation": _step_cfg(
        _obj({"plan": MIGRATION_PLAN_OUT_SCHEMA, "inventory": INVENTORY_OUT_SCHEMA, "env": ENV_OUT_SCHEMA}, opt={"base_commit": BUILD_PREP_OUT_SCHEMA}),
        IMPL_OUT_SCHEMA,
        {"normalized_dev_plan": ".modport/out/development-plan.json"},
        {
            "development_plan_raw": ".modport/in/development-plan.json", "migration_plan_doc": ".modport/in/migration-plan.md",
            "dependency_plan_doc": ".modport/in/dependency-plan.md", "migration_inventory": ".modport/in/migration-inventory.json",
            "locked_manifest": ".modport/in/locked-manifest.json",
        },
        req_git=True,
    ),
    "goal_prepare": _step_cfg(
        _obj({"impl": IMPL_OUT_SCHEMA, "plan": MIGRATION_PLAN_OUT_SCHEMA, "deps": {"type": "array", "items": CODER_OUT_SCHEMA}, "unit": S_NE}, opt={"inventory": INVENTORY_OUT_SCHEMA, "base": BUILD_PREP_OUT_SCHEMA}),
        GOAL_OUT_SCHEMA,
        {"coder_goal": ".modport/out/coder-goal.json"},
        {
            "normalized_dev_plan": ".modport/in/development-plan.json", "migration_plan_doc": ".modport/in/migration-plan.md",
            "dependency_plan_doc": ".modport/in/dependency-plan.md", "migration_inventory": ".modport/in/migration-inventory.json",
        },
        req_git=True,
    ),
    "development_integrate": _step_cfg(
        _obj({"impl": IMPL_OUT_SCHEMA, "coders": {"type": "array", "items": CODER_OUT_SCHEMA, "minItems": 1}, "units": {"type": "array", "items": S_NE, "minItems": 1}}, opt={"base": BUILD_PREP_OUT_SCHEMA, "base_commit": BUILD_PREP_OUT_SCHEMA}),
        INTEGRATE_OUT_SCHEMA,
        {"integration_report": ".modport/out/integration-report.json"}, {"normalized_dev_plan": ".modport/in/development-plan.json"},
        req_git=True, prod_git=True,
    ),
    "target_build": _step_cfg(
        _obj({"candidate": CANDIDATE_CLEANUP_SCHEMA, "env": ENV_OUT_SCHEMA, "source": SOURCE_OUT_SCHEMA}, opt={"base_commit": CANDIDATE_CLEANUP_SCHEMA}),
        TARGET_BUILD_OUT_SCHEMA,
        {
            "primary_jar": ".modport/out/primary-mod.jar", "packaged_jars_manifest": ".modport/out/packaged-jars.json",
            "manifest_alignment_report": ".modport/out/manifest-alignment-report.json", "target_build_log": ".modport/out/target-build.log",
        },
        {"locked_manifest": ".modport/in/locked-manifest.json", "source_manifest": ".modport/in/source-manifest.json"},
        req_git=True, ignored=BUILD_IGNORED_PATHS, mounts=build_cache_mounts_factory,
    ),
    "acceptance_preflight": _step_cfg(
        _obj({"dev": BUILD_OR_DEV_SCHEMA, "env": ENV_OUT_SCHEMA}, opt={"base_commit": {}}), PREFLIGHT_OUT_SCHEMA,
        {"preflight_report": ".modport/out/acceptance-preflight.json"},
        {"locked_manifest": ".modport/in/locked-manifest.json", "manifest_alignment_report": ".modport/in/manifest-alignment-report.json", "packaged_jars_manifest": ".modport/in/packaged-jars.json"},
        req_git=True,
    ),
    "acceptance_build": _step_cfg(
        _obj({"preflight": PREFLIGHT_OUT_SCHEMA, "build": BUILD_OR_DEV_SCHEMA, "env": ENV_OUT_SCHEMA, "source": SOURCE_OUT_SCHEMA}, opt={"base_commit": {}}),
        SERVER_PROBE_OUT_SCHEMA,
        {"neoforge_server_probe_report": ".modport/out/neoforge-server-probe-report.json"},
        {"primary_jar": ".modport/in/primary-mod.jar", "packaged_jars_manifest": ".modport/in/packaged-jars.json", "locked_manifest": ".modport/in/locked-manifest.json", "source_manifest": ".modport/in/source-manifest.json"},
        req_git=True,
    ),
    "client_smoke": _step_cfg(
        _obj({"server_probe": SERVER_PROBE_OUT_SCHEMA, "build": BUILD_OR_DEV_SCHEMA, "env": ENV_OUT_SCHEMA, "source": SOURCE_OUT_SCHEMA}, opt={"base_commit": {}}),
        CLIENT_PROBE_OUT_SCHEMA,
        {"neoforge_client_probe_report": ".modport/out/neoforge-client-probe-report.json"},
        {"primary_jar": ".modport/in/primary-mod.jar", "packaged_jars_manifest": ".modport/in/packaged-jars.json", "locked_manifest": ".modport/in/locked-manifest.json"},
        req_git=True,
    ),
    "delivery": _step_cfg(
        _obj({"source": SOURCE_OUT_SCHEMA, "env": ENV_OUT_SCHEMA, "build": BUILD_OR_DEV_SCHEMA, "preflight": PREFLIGHT_OUT_SCHEMA}, opt={"server_probe": SERVER_PROBE_OUT_SCHEMA, "client_probe": CLIENT_PROBE_OUT_SCHEMA, "final_cleanup": FINAL_CLEANUP_OUT_SCHEMA, "base_commit": {}}),
        DELIVERY_OUT_SCHEMA,
        {"delivery_report": ".modport/out/delivery-report.json"},
        {
            "primary_jar": ".modport/in/primary-mod.jar", "packaged_jars_manifest": ".modport/in/packaged-jars.json",
            "manifest_alignment_report": ".modport/in/manifest-alignment-report.json",
            "locked_manifest": ".modport/in/locked-manifest.json", "source_manifest": ".modport/in/source-manifest.json",
        },
        req_git=True,
    ),
    "artifact_test_execute": _step_cfg(
        _obj({"source": SOURCE_OUT_SCHEMA, "env": ENV_OUT_SCHEMA}), ARTIFACT_EXEC_OUT_SCHEMA,
        {
            "artifact_alignment_report": ".modport/out/manifest-alignment-report.json",
            "artifact_server_probe": ".modport/out/neoforge-server-probe-report.json",
            "artifact_client_probe": ".modport/out/neoforge-client-probe-report.json",
        },
        {"handoff_jar": ".modport/in/handoff.jar", "locked_manifest": ".modport/in/locked-manifest.json", "source_manifest": ".modport/in/source-manifest.json"},
        req_git=True,
    ),
    "artifact_test_report": _step_cfg(
        _obj({"executed": ARTIFACT_EXEC_OUT_SCHEMA, "source": SOURCE_OUT_SCHEMA, "env": ENV_OUT_SCHEMA}), ARTIFACT_REPORT_OUT_SCHEMA,
        {"artifact_verification_report": ".modport/out/artifact-verification-report.json"},
        {"artifact_alignment_report": ".modport/in/manifest-alignment-report.json", "artifact_server_probe": ".modport/in/neoforge-server-probe-report.json", "artifact_client_probe": ".modport/in/neoforge-client-probe-report.json"},
    ),
    "skill_lookup": _step_cfg(
        _obj({"source": SOURCE_OUT_SCHEMA, "env": ENV_OUT_SCHEMA}), SKILL_LOOKUP_OUT_SCHEMA,
        {"skill_lookup_manifest": ".modport/out/skill-lookup.json"},
        {"source_meta": ".modport/in/source.json", "locked_manifest": ".modport/in/locked-manifest.json"},
    ),
    "skill_publish": _step_cfg(
        _obj({"lookup": SKILL_LOOKUP_OUT_SCHEMA, "platform_diff": SKILL_DIFF_OUT_SCHEMA, "java_diff": SKILL_DIFF_OUT_SCHEMA}), SKILL_PUBLISH_OUT_SCHEMA,
        {"published_skills_receipt": ".modport/out/skill-publish.json"},
        {"platform_skill_archive": ".modport/in/platform-skill.zip", "java_skill_archive": ".modport/in/java-skill.zip", "skill_lookup_manifest": ".modport/in/skill-lookup.json"},
    ),
}

MODPORT_AGENT_SPEC: dict[str, Any] = {
    "version": 1,
    "defaults": {
        "runtime": {"name": "bash", "model": "bailian/deepseek-v4-flash-0731", "reasoning": "xhigh"},
        "session": {"mode": "keyed"},
        "concurrency": {"application": 8},
        "files": {"mode": "tools", "read": ["."], "write": ["."]},
        "tools": {"shell": True},
        "budget": {"seconds": 43200, "agent_calls": 256, "model_turns": 256, "tokens": None, "call_depth": 8},
    },
    "agents": {
        "research_cleanup": {
            "prompt_text": "Summarize repository structure and key migration entrypoints into .modport/research-index.md.",
            "input": {"schema": _obj({"source": SOURCE_OUT_SCHEMA})},
            "output": {"schema": RESEARCH_CLEANUP_OUT_SCHEMA, "declared": {"research_index": ".modport/research-index.md"}},
            "consumed_artifacts": {"source_meta": ".modport/in/source.json", "source_manifest": ".modport/in/source-manifest.json"},
            "requires_git_commit": True, "produces_git_commit": False,
            "writable_paths": [".modport/research-index.md"], "reworkable": False, "session_mode": "new",
        },
        "background": {
            "prompt_text": "Document mod architecture, loader hooks, and migration uncertainties in .modport/background.md.",
            "input": {"schema": _obj({"source": SOURCE_OUT_SCHEMA}, opt={"codemod": CODEMOD_OUT_SCHEMA})},
            "output": {"schema": BACKGROUND_OUT_SCHEMA, "declared": {"background_doc": ".modport/background.md"}},
            "consumed_artifacts": {"source_meta": ".modport/in/source.json"},
            "requires_git_commit": True, "produces_git_commit": False,
            "writable_paths": [".modport/background.md"], "reworkable": False, "session_mode": "new",
        },
        "migration_plan": {
            "prompt_text": "Produce .modport/dependency-plan.md, .modport/migration-plan.md, and .modport/development-plan.json with disjoint owned_paths.",
            "input": {"schema": _obj({"inventory": INVENTORY_OUT_SCHEMA, "env": ENV_OUT_SCHEMA, "skills": SKILL_RESOLVE_OUT_SCHEMA}, opt={"base_commit": BUILD_PREP_OUT_SCHEMA})},
            "output": {
                "schema": MIGRATION_PLAN_OUT_SCHEMA,
                "declared": {"dependency_plan_doc": ".modport/dependency-plan.md", "migration_plan_doc": ".modport/migration-plan.md", "development_plan_raw": ".modport/development-plan.json"},
            },
            "consumed_artifacts": {"migration_inventory": ".modport/in/migration-inventory.json", "locked_manifest": ".modport/in/locked-manifest.json", "resolved_skills": ".modport/in/resolved-skills.json"},
            "requires_git_commit": True, "produces_git_commit": False,
            "writable_paths": [".modport/dependency-plan.md", ".modport/migration-plan.md", ".modport/development-plan.json"],
            "reworkable": True, "session_mode": "keyed",
        },
        "coder": {
            "prompt_text": "Migrate only files matching your unit owned_paths and write .modport/goal-reports/report.json.",
            "input": {"schema": _obj({"impl": IMPL_OUT_SCHEMA, "goal": GOAL_OUT_SCHEMA, "deps": {"type": "array", "items": CODER_OUT_SCHEMA}, "env": ENV_OUT_SCHEMA, "unit": S_NE}, opt={"base": BUILD_PREP_OUT_SCHEMA})},
            "output": {"schema": CODER_OUT_SCHEMA, "declared": {"coder_goal_report": ".modport/goal-reports/report.json", "working_goal_state": {"path": ".modport/working-goal.json", "required": False}}},
            "consumed_artifacts": {"coder_goal": ".modport/in/coder-goal.json", "normalized_dev_plan": ".modport/in/development-plan.json", "locked_manifest": ".modport/in/locked-manifest.json"},
            "requires_git_commit": True, "produces_git_commit": True,
            "forbidden_paths": [".modport/in/**", ".git/**", "gradle/wrapper/gradle-wrapper.jar"],
            "ignored_paths": list(BUILD_IGNORED_PATHS), "reworkable": True, "session_mode": "keyed",
        },
        "code_cleanup": {
            "prompt_text": "Simplify and polish integrated migration code without altering behavior; write .modport/code-cleanup.md.",
            "input": {"schema": _obj({"integrated": INTEGRATE_OUT_SCHEMA, "plan": MIGRATION_PLAN_OUT_SCHEMA, "env": ENV_OUT_SCHEMA})},
            "output": {"schema": CLEANUP_OUT_SCHEMA, "declared": {"code_cleanup_report": ".modport/code-cleanup.md"}},
            "consumed_artifacts": {"integration_report": ".modport/in/integration-report.json", "migration_plan_doc": ".modport/in/migration-plan.md"},
            "requires_git_commit": True, "produces_git_commit": True,
            "forbidden_paths": [".modport/in/**", ".git/**"], "ignored_paths": list(BUILD_IGNORED_PATHS),
            "reworkable": True, "session_mode": "keyed",
        },
        "code_review": {
            "prompt_text": "Review target build, alignment evidence, and migrated code; call submit_decision with action ok or rework.",
            "input": {"schema": _obj({"build": TARGET_BUILD_OUT_SCHEMA}, opt={"cleaned": CLEANUP_OUT_SCHEMA, "integrated": INTEGRATE_OUT_SCHEMA, "coders": {"type": "array", "items": CODER_OUT_SCHEMA}, "final_cleanup": FINAL_CLEANUP_OUT_SCHEMA, "candidate": CANDIDATE_CLEANUP_SCHEMA})},
            "output": {"schema": DECISION_SCHEMA, "declared": {"code_review_report": {"path": ".modport/code-review.json", "required": False}}},
            "consumed_artifacts": {"manifest_alignment_report": ".modport/in/manifest-alignment-report.json", "target_build_log": ".modport/in/target-build.log"},
            "requires_git_commit": True, "produces_git_commit": False,
            "writable_paths": [".modport/code-review.json"], "tools": {"shell": False},
            "reworkable": False, "session_mode": "new",
        },
        "final_cleanup": {
            "prompt_text": "Perform final post-smoke code cleanup if needed and write .modport/final-cleanup.md.",
            "input": {"schema": _obj({"smoke": CLIENT_PROBE_OUT_SCHEMA, "build": BUILD_OR_DEV_SCHEMA}, opt={"base_commit": {}})},
            "output": {"schema": FINAL_CLEANUP_OUT_SCHEMA, "declared": {"final_cleanup_report": ".modport/final-cleanup.md"}},
            "consumed_artifacts": {"neoforge_client_probe_report": ".modport/in/neoforge-client-probe-report.json", "manifest_alignment_report": ".modport/in/manifest-alignment-report.json"},
            "requires_git_commit": True, "produces_git_commit": True,
            "forbidden_paths": [".modport/in/**", ".git/**"], "ignored_paths": list(BUILD_IGNORED_PATHS),
            "reworkable": True, "session_mode": "keyed",
        },
        "platform_diff": {
            "prompt_text": "Author platform migration skill archive and manifest under .modport/out/.",
            "input": {"schema": _obj({"lookup": SKILL_LOOKUP_OUT_SCHEMA, "env": ENV_OUT_SCHEMA})},
            "output": {"schema": _obj({"kind": {"type": "string", "const": "platform"}, "skill_id": S_NE, "rule_count": I_NN}), "declared": {"platform_skill_archive": ".modport/out/platform-skill.zip", "platform_skill_manifest": ".modport/out/platform-manifest.json"}},
            "consumed_artifacts": {"skill_lookup_manifest": ".modport/in/skill-lookup.json", "locked_manifest": ".modport/in/locked-manifest.json"},
            "requires_git_commit": False, "produces_git_commit": False, "reworkable": True, "session_mode": "keyed",
        },
        "java_diff": {
            "prompt_text": "Author Java version migration skill archive and manifest under .modport/out/.",
            "input": {"schema": _obj({"lookup": SKILL_LOOKUP_OUT_SCHEMA, "env": ENV_OUT_SCHEMA})},
            "output": {"schema": _obj({"kind": {"type": "string", "const": "java"}, "skill_id": S_NE, "rule_count": I_NN}), "declared": {"java_skill_archive": ".modport/out/java-skill.zip", "java_skill_manifest": ".modport/out/java-manifest.json"}},
            "consumed_artifacts": {"skill_lookup_manifest": ".modport/in/skill-lookup.json", "locked_manifest": ".modport/in/locked-manifest.json"},
            "requires_git_commit": False, "produces_git_commit": False, "reworkable": True, "session_mode": "keyed",
        },
        "platform_skill_review": {
            "prompt_text": "Review platform skill archive and manifest; call submit_decision with action ok or rework.",
            "input": {"schema": _obj({"candidate": SKILL_DIFF_OUT_SCHEMA, "lookup": SKILL_LOOKUP_OUT_SCHEMA})},
            "output": {"schema": DECISION_SCHEMA, "declared": {"platform_review_report": {"path": "review.json", "required": False}}},
            "consumed_artifacts": {"platform_skill_archive": ".modport/in/platform-skill.zip", "platform_skill_manifest": ".modport/in/platform-manifest.json"},
            "requires_git_commit": False, "produces_git_commit": False, "tools": {"shell": False}, "reworkable": False, "session_mode": "new",
        },
        "java_skill_review": {
            "prompt_text": "Review Java skill archive and manifest; call submit_decision with action ok or rework.",
            "input": {"schema": _obj({"candidate": SKILL_DIFF_OUT_SCHEMA, "lookup": SKILL_LOOKUP_OUT_SCHEMA})},
            "output": {"schema": DECISION_SCHEMA, "declared": {"java_review_report": {"path": "review.json", "required": False}}},
            "consumed_artifacts": {"java_skill_archive": ".modport/in/java-skill.zip", "java_skill_manifest": ".modport/in/java-manifest.json"},
            "requires_git_commit": False, "produces_git_commit": False, "tools": {"shell": False}, "reworkable": False, "session_mode": "new",
        },
        "supervisor": {
            "prompt_text": "Diagnose branch faults, periodic progress checks, or operator questions and call submit_decision when deciding.",
            "input": {"schema": SUPERVISOR_INPUT_SCHEMA},
            "output": {"schema": DECISION_SCHEMA, "declared": {}},
            "consumed_artifacts": {}, "requires_git_commit": False, "produces_git_commit": False,
            "tools": {"shell": False}, "reworkable": False, "session_mode": "keyed",
        },
    },
}

from .prompts import role_prompt_text

for _role_name, _role_cfg in MODPORT_AGENT_SPEC["agents"].items():
    _role_cfg["prompt_text"] = role_prompt_text(_role_name)

AGENT_ROLES: dict[str, Role] = roles_from_spec(MODPORT_AGENT_SPEC)
for _cache_role in ("coder", "code_cleanup", "final_cleanup"):
    AGENT_ROLES[_cache_role]._cache_mounts = build_cache_mounts_factory


def _make_placeholder_step(stage_name: str, spec_kwargs: Mapping[str, Any]) -> StepHandle:
    def _unimplemented(ctx: StepContext, *args: Any, **kwargs: Any) -> Any:
        del ctx, args, kwargs
        raise NotImplementedError(f"@step {stage_name!r} implementation module has not been loaded")

    _unimplemented.__name__ = f"step_{stage_name}"
    return step(name=stage_name, reworkable=False, session_mode="new", **dict(spec_kwargs))(_unimplemented)


STEPS: dict[str, StepHandle] = {name: _make_placeholder_step(name, cfg) for name, cfg in STEP_SPECS.items()}


def triad_step(stage_name: str) -> Callable[[Callable[..., Any]], StepHandle]:
    """Bind a deterministic Python implementation onto the authoritative Triad ``StepHandle``."""
    if stage_name not in STEPS:
        raise KeyError(f"unknown deterministic @step {stage_name!r}")
    handle = STEPS[stage_name]

    def _bind(fn: Callable[..., Any]) -> StepHandle:
        handle.fn = fn
        handle._wants_ctx = StepHandle._detect_wants_ctx(fn)
        functools.update_wrapper(handle, fn)
        return handle

    return _bind


def ensure_steps_loaded() -> dict[str, StepHandle]:
    """Import all 8 domain @step modules so all 22 deterministic StepHandles are bound."""
    from . import (  # noqa: F401
        analysis_stages,
        artifact_verification,
        build_environment,
        deterministic_stages,
        development,
        goal_planning,
        handlers,
        skill_runtime,
    )

    return STEPS


def run_dir_from_ctx(ctx: StepContext) -> Path:
    """Resolve the ModPort Run root directory from an active SDK StepContext."""
    state_dir = ctx.blobs.root.resolve().parent.parent
    if state_dir.name == "sdk" and state_dir.parent.name == ".modport":
        return state_dir.parent.parent
    return state_dir


def expected_roles_for_mode(
    workflow_mode: str = "migration",
    validation_scope: str = "full",
    exact_scan_versions: bool = True,
) -> set[str]:
    """Return the exact set of stage/role callables expected to execute in a clean run of the given mode."""
    del exact_scan_versions
    if workflow_mode == "artifact_verification":
        return {"source", "environment", "artifact_test_execute", "artifact_test_report"}
    if workflow_mode == "skill_generation":
        return {
            "source", "environment", "skill_lookup",
            "platform_diff", "platform_skill_review",
            "java_diff", "java_skill_review", "skill_publish",
        }
    base = {
        "source", "research_cleanup", "skill_resolve", "mod_scan", "codemod",
        "background", "preparation", "environment", "project_init", "build_prepare",
        "early_compile", "migration_inventory", "migration_plan", "implementation",
        "goal_prepare", "coder", "development_integrate", "code_cleanup",
        "target_build", "code_review", "acceptance_preflight", "delivery",
    }
    if validation_scope == "full":
        base |= {"acceptance_build", "client_smoke", "final_cleanup"}
    return base
