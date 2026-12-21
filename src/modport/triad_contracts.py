"""Authoritative Immutable Triad schemas, artifact contracts, and declarative Agent spec for ModPort 2.0.0."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import functools
from pathlib import Path
from typing import Any

from dispatcher_sdk.workflows import BuildCacheMount, Role, StepContext, StepHandle, roles_from_spec, step

from .environment_repair import REPAIR_ACTIONS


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
        "handoff_candidate": B_T,
        "adaptive_probe": B_T,
        "max_rework_rounds": I_NN,
        "request": {"type": "object"},
        "run_dir": S_ANY,
    },
)
SOURCE_OUT_SCHEMA = _obj(
    {
        "mod_id": S_NE, "source_commit": S_NE, "source_minecraft": S_ANY,
        "target_minecraft": S_ANY, "source_loader": S_NE, "target_loader": S_NE, "workflow_mode": S_NE,
    },
    opt={
        "source_loader_version": S_ANY,
        "source_java": S_ANY,
        "imported_commit": S_NE,
        "handoff_changed_paths": S_LIST,
    },
)
ENV_OUT_SCHEMA = _obj(
    {"minecraft_version": S_NE, "neoforge_version": S_NE, "java_version": I_POS, "gradle_version": S_NE},
    opt={
        "target_loader": S_ANY,
        "loader_version": S_ANY,
        "scan_complete": B_T,
        "missing_skill_kinds": S_LIST,
        "scan_finding_count": I_NN,
        "mixin_check_complete": B_T,
        "mixin_checked_count": I_NN,
        "mixin_mismatch_count": I_NN,
    },
)
CODEMOD_PREP_OUT_SCHEMA = _obj(
    {
        "applied_changes": I_NN,
        "finding_count": I_NN,
        "preparation_status": S_NE,
        "resolved_kinds": S_LIST,
        "has_gradle_wrapper": B_T,
    },
    opt={
        "scan_complete": B_T,
        "missing_skill_kinds": S_LIST,
        "mixin_check_complete": B_T,
        "mixin_checked_count": I_NN,
        "mixin_mismatch_count": I_NN,
    },
)
BUILD_PREP_OUT_SCHEMA = _obj({
    "product_state": {"type": "string", "enum": ["produced", "empty_valid", "unavailable"]},
    "preparation_status": S_NE,
    "changed_paths": S_LIST,
})
INVENTORY_OUT_SCHEMA = _obj(
    {
        "candidate_id": S_NE,
        "file_count": I_NN,
        "issue_count": I_NN,
        "source_scan_complete": B_T,
    },
    opt={
        "compile_status": {"type": "string", "enum": ["completed", "failed"]},
        "missing_skill_kinds": S_LIST,
        "mixin_check_complete": B_T,
        "mixin_checked_count": I_NN,
        "mixin_mismatch_count": I_NN,
    },
)
MIGRATION_PLAN_OUT_SCHEMA = _obj({"task_count": I_POS, "task_ids": {"type": "array", "items": S_NE, "minItems": 1, "default": ["unit_core"]}})
TASK_SPEC_SCHEMA = _obj(
    {
        "id": {"type": "string", "minLength": 1, "default": "unit_core"},
        "dependencies": {"type": "array", "items": S_NE, "default": []},
        "owned_paths": {"type": "array", "items": S_NE, "minItems": 1, "default": ["src/main/**"]},
    },
    opt={"owned_path_count": I_NN, "owned_paths_truncated": B_T},
)
IMPL_OUT_SCHEMA = _obj({
    "development_base": S_NE,
    "tasks": {"type": "array", "items": TASK_SPEC_SCHEMA, "minItems": 1},
    "unit_ids": {"type": "array", "items": S_NE, "minItems": 1, "default": ["unit_core"]},
})
CODER_OUT_SCHEMA = _obj(
    {"unit": S_NE, "status": {"type": "string", "const": "completed"}, "touched_files": S_LIST},
    opt={"touched_file_count": I_NN, "touched_files_truncated": B_T},
)
INTEGRATE_BUILD_OUT_SCHEMA = _obj(
    {
        "status": {"type": "string", "enum": ["passed", "needs_fix"]},
        "needs_integration_fix": {"type": "boolean", "default": False},
        "merged_head_sha": S_NE,
        "primary_jar_rel": S_NE,
        "jar_count": I_NN,
        "alignment_status": {"type": "string", "enum": ["passed", "failed"]},
    },
    opt={
        "integrated_units": S_LIST,
        "changed_paths": S_LIST,
        "changed_path_count": I_NN,
        "changed_paths_truncated": B_T,
    },
)
TARGET_VERIFY_OUT_SCHEMA = _obj(
    {
        "preflight_status": {"type": "string", "enum": ["passed", "skipped"]},
        "alignment_status": {"type": "string", "enum": ["passed", "failed"]},
        "server_probe_status": {"type": "string", "enum": ["passed", "unverified", "failed"]},
        "client_probe_status": {"type": "string", "enum": ["passed", "unverified", "failed"]},
    },
    opt={
        "java_version": I_POS,
        "forbidden_imports": S_LIST,
        "loaded_mods": S_LIST,
        "reached_title": B_T,
        "probe_source": S_ANY,
        "probe_unverified_checks": S_LIST,
    },
)
PROBE_PREPARE_OUT_SCHEMA = _obj(
    {
        "status": {"type": "string", "enum": ["ready", "needs_adapt"], "default": "ready"},
        "source": S_NE,
        "needs_adapt": {"type": "boolean", "default": False},
        "target_loader": S_NE,
        "target_minecraft": S_ANY,
        "loader_version": S_ANY,
    },
    opt={
        "phase": S_ANY,
        "errors": S_LIST,
        "unverified_checks": S_LIST,
        "host_blocker": B_T,
    },
)
PROBE_ADAPT_OUT_SCHEMA = _obj(
    {
        "status": {"type": "string", "const": "submitted"},
        "target_loader": S_NE,
        "files_written": S_LIST,
    },
    opt={"summary": S_ANY},
)
PROBE_VALIDATE_OUT_SCHEMA = _obj(
    {
        "status": {"type": "string", "enum": ["passed", "failed"], "default": "passed"},
        "phase": S_ANY,
        "errors": S_LIST,
    },
    opt={
        "unverified_checks": S_LIST,
        "log_tail": S_ANY,
        "host_blocker": B_T,
    },
)
PROBE_LOCK_OUT_SCHEMA = _obj(
    {
        "status": {"type": "string", "const": "locked"},
        "locked_dir": S_NE,
        "source": S_NE,
    },
    opt={
        "target_loader": S_ANY,
        "target_minecraft": S_ANY,
        "loader_version": S_ANY,
        "unverified_checks": S_LIST,
    },
)
DEV_SUBWF_OUT_SCHEMA = _obj({
    "units": {"type": "array", "items": S_NE, "minItems": 1},
    "coder_count": I_POS,
    "build": INTEGRATE_BUILD_OUT_SCHEMA,
    "verify": TARGET_VERIFY_OUT_SCHEMA,
})
BUILD_OR_DEV_SCHEMA: dict[str, Any] = {"anyOf": [DEV_SUBWF_OUT_SCHEMA, INTEGRATE_BUILD_OUT_SCHEMA]}
JAR_META_SCHEMA = _obj({"name": S_NE, "relative_path": S_NE, "size_bytes": I_NN})
DELIVERY_OUT_SCHEMA = _obj(
    {
        "status": {"type": "string", "enum": ["succeeded", "unverified"]},
        "hard_gates_status": {"type": "string", "const": "passed"},
        "acceptance_status": {"type": "string", "const": "unverified"},
        "jars": {"type": "array", "items": JAR_META_SCHEMA, "minItems": 1},
    },
    opt={
        "probe_source": S_ANY,
        "probe_unverified_checks": S_LIST,
    },
)
ARTIFACT_REPORT_OUT_SCHEMA = _obj({"status": S_NE, "hard_gates_status": S_NE, "acceptance_status": {"type": "string", "const": "unverified"}})
SKILL_LOOKUP_OUT_SCHEMA = _obj({"requested_kinds": S_LIST, "reusable_kinds": S_LIST, "identities": {"type": "object"}})
SKILL_DIFF_OUT_SCHEMA = _obj({"kind": {"type": "string", "enum": ["platform", "java"]}, "skill_id": S_NE, "rule_count": I_NN})
SKILL_PUBLISH_OUT_SCHEMA = _obj({"published_skills": S_LIST, "store_path": S_NE})
DECISION_SCHEMA = _obj(
    {"action": {"type": "string", "enum": ["ok", "rework", "retry", "wait", "waive", "escalate", "abort"]}},
    opt={
        "target": S_NULL, "targets": {"type": ["array", "null"], "items": S_NE},
        "instructions": S_NULL, "wait_key": S_NULL, "fallback_data": {},
        "report": {"type": ["object", "null"]}, "reason": S_NULL,
        "progress_metric": {"type": ["number", "null"]}, "data": {"type": ["object", "null"]},
    },
)
SUPERVISOR_INPUT_SCHEMA = _obj(
    {},
    opt={
        "kind": S_ANY,
        "ticket_id": S_ANY,
        "role": S_ANY,
        "error": {},
        "message": S_ANY,
        "attachments": {"type": "array", "items": {"type": "object"}},
    },
)


def build_cache_mounts_factory() -> tuple[BuildCacheMount, ...]:
    """Resolve host-shared read-only Gradle/Minecraft caches via O(1) symlink mounts on POSIX.

    Windows AppContainer builds forbid workspace reparse points/junctions and
    instead mount shared caches directly via ``windows_build``.
    """
    import os

    if os.name == "nt":
        return ()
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
CODEMOD_PREPARE_WRITABLE_PATHS = tuple(dict.fromkeys([*CODEMOD_WRITABLE_PATHS, *BUILD_PREP_WRITABLE_PATHS, ".modport/out/**"]))
ENV_PREP_WRITABLE_PATHS = (
    "build.gradle", "build.gradle.kts", "*.gradle", "*.gradle.kts",
    "*/*.gradle", "*/*.gradle.kts", "*/*/*.gradle", "*/*/*.gradle.kts",
    "gradle.properties", "*/gradle.properties", "*/*/gradle.properties",
    "gradle/**", "gradlew", "gradlew.bat", "buildSrc/**",
    "**/neoforge.mods.toml", "**/mods.toml", "**/accesstransformer.cfg", "**/*_at.cfg",
    "**/fabric.mod.json", "**/quilt.mod.json", "**/*.accesswidener", "**/*.classtweaker",
    "**/*.mixins.json", "**/mixins.*.json", "**/pack.mcmeta", "**/META-INF/services/**",
    ".modport/background.md", ".modport/env-prepare.md", ".modport/out/**",
)
ARCHITECT_PLAN_WRITABLE_PATHS = (
    ".modport/dependency-plan.md",
    ".modport/migration-plan.md",
    ".modport/development-plan.json",
)

STEP_SPECS: dict[str, dict[str, Any]] = {
    "source": _step_cfg(
        REQUEST_ENVELOPE_SCHEMA, SOURCE_OUT_SCHEMA,
        {
            "source_meta": ".modport/out/source.json",
            "source_manifest": ".modport/out/source-manifest.json",
            "handoff_jar": {"path": ".modport/out/handoff.jar", "required": False},
            "integration_report": {"path": ".modport/out/integration-report.json", "required": False},
            "migration_plan_doc": {"path": ".modport/out/migration-plan.md", "required": False},
        },
        {}, prod_git=True,
    ),
    "environment": _step_cfg(
        _obj({"source": SOURCE_OUT_SCHEMA}, opt={"repairs": S_LIST}), ENV_OUT_SCHEMA,
        {
            "locked_manifest": ".modport/out/locked-manifest.json",
            "mdk_bundle": ".modport/out/mdk-files.json",
            "deterministic_hints": ".modport/out/deterministic-hints.json",
        },
        {"source_meta": ".modport/in/source.json"},
    ),
    "probe_prepare": _step_cfg(
        _obj({"env": ENV_OUT_SCHEMA, "source": SOURCE_OUT_SCHEMA}, opt={"epoch": I_NN}),
        PROBE_PREPARE_OUT_SCHEMA,
        {
            "probe_contract": ".modport/out/probe-contract.json",
            "probe_reference": ".modport/out/probe-reference.json",
            "probe_validation": ".modport/out/probe-validation.json",
            "probe_bundle": ".modport/out/probe-bundle.json",
        },
        {"locked_manifest": ".modport/in/locked-manifest.json"},
    ),
    "probe_validate": _step_cfg(
        _obj(
            {
                "env": ENV_OUT_SCHEMA,
                "source": SOURCE_OUT_SCHEMA,
                "prep": PROBE_PREPARE_OUT_SCHEMA,
                "candidate": PROBE_ADAPT_OUT_SCHEMA,
            },
            opt={"attempt": I_POS},
        ),
        PROBE_VALIDATE_OUT_SCHEMA,
        {
            "probe_validation": ".modport/out/probe-validation.json",
            "probe_bundle": ".modport/out/probe-bundle.json",
        },
        {
            "locked_manifest": ".modport/in/locked-manifest.json",
            "probe_candidate_bundle": ".modport/in/probe-candidate-bundle.json",
        },
    ),
    "probe_lock": _step_cfg(
        _obj(
            {
                "env": ENV_OUT_SCHEMA,
                "source": SOURCE_OUT_SCHEMA,
                "bundle_source": {"anyOf": [PROBE_PREPARE_OUT_SCHEMA, PROBE_VALIDATE_OUT_SCHEMA]},
            }
        ),
        PROBE_LOCK_OUT_SCHEMA,
        {"probe_lock_manifest": ".modport/out/probe-lock.json"},
        {
            "locked_manifest": ".modport/in/locked-manifest.json",
            "probe_bundle": ".modport/in/probe-bundle.json",
            "probe_validation": ".modport/in/probe-validation.json",
        },
    ),
    "codemod_prepare": _step_cfg(
        _obj({"source": SOURCE_OUT_SCHEMA, "env": ENV_OUT_SCHEMA}),
        CODEMOD_PREP_OUT_SCHEMA,
        {
            "resolved_skills": ".modport/out/resolved-skills.json",
            "mod_scan_report": ".modport/out/mod-scan.json",
            "codemod_report": ".modport/out/codemod.json",
            "codemod_plan": ".modport/out/codemod-plan.json",
            "dependency_symbols": ".modport/out/dependency-symbols.json",
            "project_init_doc": ".modport/out/project-init.md",
            "build_preparation_result": ".modport/out/build-preparation-result.json",
            "mixin_target_check": ".modport/out/mixin-target-check.json",
            "deterministic_hints": ".modport/out/deterministic-hints.json",
        },
        {
            "source_meta": ".modport/in/source.json",
            "source_manifest": ".modport/in/source-manifest.json",
            "locked_manifest": ".modport/in/locked-manifest.json",
            "mdk_bundle": ".modport/in/mdk-files.json",
        },
        req_git=True, prod_git=True, writable=CODEMOD_PREPARE_WRITABLE_PATHS,
    ),
    "compile_inventory": _step_cfg(
        _obj(
            {
                "arch_env": BUILD_PREP_OUT_SCHEMA,
                "codemod": CODEMOD_PREP_OUT_SCHEMA,
                "env": ENV_OUT_SCHEMA,
                "source": SOURCE_OUT_SCHEMA,
            },
            opt={"base_commit": BUILD_PREP_OUT_SCHEMA},
        ),
        INVENTORY_OUT_SCHEMA,
        {
            "migration_inventory": ".modport/out/migration-inventory.json",
            "early_compile_report": ".modport/out/early-compile.json",
            "early_compile_log": ".modport/out/early-compile.log",
        },
        {
            "locked_manifest": ".modport/in/locked-manifest.json",
            "build_preparation_result": ".modport/in/build-preparation-result.json",
            "codemod_report": ".modport/in/codemod.json",
            "mod_scan_report": ".modport/in/mod-scan.json",
            "deterministic_hints": ".modport/in/deterministic-hints.json",
            "dependency_symbols": ".modport/in/dependency-symbols.json",
            "source_manifest": ".modport/in/source-manifest.json",
            "project_init_doc": ".modport/in/project-init.md",
        },
        req_git=True, ignored=BUILD_IGNORED_PATHS, mounts=build_cache_mounts_factory,
    ),
    "plan_lock": _step_cfg(
        _obj({"plan": MIGRATION_PLAN_OUT_SCHEMA, "inventory": INVENTORY_OUT_SCHEMA, "env": ENV_OUT_SCHEMA}, opt={"base_commit": BUILD_PREP_OUT_SCHEMA}),
        IMPL_OUT_SCHEMA,
        {"normalized_dev_plan": ".modport/out/development-plan.json"},
        {
            "development_plan_raw": ".modport/in/development-plan.json",
            "migration_plan_doc": ".modport/in/migration-plan.md",
            "dependency_plan_doc": ".modport/in/dependency-plan.md",
            "migration_inventory": ".modport/in/migration-inventory.json",
            "locked_manifest": ".modport/in/locked-manifest.json",
        },
        req_git=True,
    ),
    "target_integrate_build": _step_cfg(
        _obj(
            {"env": ENV_OUT_SCHEMA, "source": SOURCE_OUT_SCHEMA},
            opt={
                "impl": IMPL_OUT_SCHEMA,
                "coders": {"type": "array", "items": CODER_OUT_SCHEMA},
                "units": {"type": "array", "items": S_NE},
                "candidate": CODER_OUT_SCHEMA,
                "base": {},
                "base_commit": {},
                "allow_soft_build_failure": B_T,
            },
        ),
        INTEGRATE_BUILD_OUT_SCHEMA,
        {
            "integration_report": ".modport/out/integration-report.json",
            "primary_jar": {"path": ".modport/out/primary-mod.jar", "required": False},
            "packaged_jars_manifest": ".modport/out/packaged-jars.json",
            "manifest_alignment_report": ".modport/out/manifest-alignment-report.json",
            "target_build_log": ".modport/out/target-build.log",
        },
        {"locked_manifest": ".modport/in/locked-manifest.json", "source_manifest": ".modport/in/source-manifest.json"},
        req_git=True, prod_git=True, ignored=BUILD_IGNORED_PATHS, mounts=build_cache_mounts_factory,
    ),
    "target_verify": _step_cfg(
        _obj(
            {"source": SOURCE_OUT_SCHEMA, "env": ENV_OUT_SCHEMA},
            opt={"build": BUILD_OR_DEV_SCHEMA, "scope": S_NE, "base_commit": {}, "probe": PROBE_LOCK_OUT_SCHEMA},
        ),
        TARGET_VERIFY_OUT_SCHEMA,
        {
            "preflight_report": {"path": ".modport/out/acceptance-preflight.json", "required": False},
            "artifact_alignment_report": ".modport/out/manifest-alignment-report.json",
            "neoforge_server_probe_report": ".modport/out/neoforge-server-probe-report.json",
            "neoforge_client_probe_report": ".modport/out/neoforge-client-probe-report.json",
        },
        {"locked_manifest": ".modport/in/locked-manifest.json", "source_manifest": ".modport/in/source-manifest.json"},
        req_git=True,
    ),
    "delivery": _step_cfg(
        _obj(
            {"source": SOURCE_OUT_SCHEMA, "env": ENV_OUT_SCHEMA, "build": BUILD_OR_DEV_SCHEMA, "verify": TARGET_VERIFY_OUT_SCHEMA},
            opt={"base_commit": {}},
        ),
        DELIVERY_OUT_SCHEMA,
        {"delivery_report": ".modport/out/delivery-report.json"},
        {
            "locked_manifest": ".modport/in/locked-manifest.json",
            "source_manifest": ".modport/in/source-manifest.json",
        },
        req_git=True,
    ),
    "artifact_test_report": _step_cfg(
        _obj({"executed": TARGET_VERIFY_OUT_SCHEMA, "source": SOURCE_OUT_SCHEMA, "env": ENV_OUT_SCHEMA}),
        ARTIFACT_REPORT_OUT_SCHEMA,
        {"artifact_verification_report": ".modport/out/artifact-verification-report.json"},
        {
            "artifact_alignment_report": ".modport/in/manifest-alignment-report.json",
            "neoforge_server_probe_report": ".modport/in/neoforge-server-probe-report.json",
            "neoforge_client_probe_report": ".modport/in/neoforge-client-probe-report.json",
        },
    ),
    "skill_lookup": _step_cfg(
        _obj({"source": SOURCE_OUT_SCHEMA, "env": ENV_OUT_SCHEMA}), SKILL_LOOKUP_OUT_SCHEMA,
        {"skill_lookup_manifest": ".modport/out/skill-lookup.json"},
        {"source_meta": ".modport/in/source.json", "locked_manifest": ".modport/in/locked-manifest.json"},
    ),
    "skill_publish": _step_cfg(
        _obj(
            {"lookup": SKILL_LOOKUP_OUT_SCHEMA},
            opt={"diffs": {"type": "array", "items": SKILL_DIFF_OUT_SCHEMA}, "platform_diff": SKILL_DIFF_OUT_SCHEMA, "java_diff": SKILL_DIFF_OUT_SCHEMA},
        ),
        SKILL_PUBLISH_OUT_SCHEMA,
        {"published_skills_receipt": ".modport/out/skill-publish.json"},
        {"skill_lookup_manifest": ".modport/in/skill-lookup.json"},
    ),
}

MODPORT_AGENT_SPEC: dict[str, Any] = {
    "version": 1,
    "defaults": {
        "runtime": {"name": "durable", "model": "bailian/deepseek-v4-flash-0731", "reasoning": "xhigh"},
        "session": {"mode": "keyed"},
        "concurrency": {"application": 8},
        "files": {"mode": "tools", "read": ["."], "write": ["."]},
        "tools": {"shell": True},
        "budget": {"seconds": 43200, "agent_calls": 256, "model_turns": 256, "tokens": None, "call_depth": 8},
    },
    "agents": {
        "architect": {
            "prompt_text": "Continuous migration architect across build adaptation and unit DAG planning.",
            "session": {"mode": "keyed", "key": "architect"},
            "session_mode": "keyed",
            "input": {"schema": _obj({"codemod": CODEMOD_PREP_OUT_SCHEMA, "env": ENV_OUT_SCHEMA, "source": SOURCE_OUT_SCHEMA}, opt={"base_commit": {}})},
            "output": {
                "schema": BUILD_PREP_OUT_SCHEMA,
                "declared": {
                    "build_preparation_result": ".modport/out/build-preparation-result.json",
                    "background_doc": ".modport/background.md",
                    "env_prepare_doc": ".modport/env-prepare.md",
                },
            },
            "consumed_artifacts": {
                "locked_manifest": ".modport/in/locked-manifest.json",
                "mdk_bundle": ".modport/in/mdk-files.json",
                "build_preparation_result": ".modport/in/build-preparation-result.json",
                "deterministic_hints": ".modport/in/deterministic-hints.json",
                "project_init_doc": ".modport/in/project-init.md",
                "source_meta": ".modport/in/source.json",
                "source_manifest": ".modport/in/source-manifest.json",
            },
            "requires_git_commit": True,
            "produces_git_commit": True,
            "writable_paths": list(ENV_PREP_WRITABLE_PATHS),
            "forbidden_paths": [".modport/in/**", ".git/**", "gradle/wrapper/gradle-wrapper.jar"],
            "ignored_paths": [*BUILD_IGNORED_PATHS, "run/**", "runs/**"],
            "reworkable": True,
        },
        "coder": {
            "prompt_text": "Migrate assigned unit owned_paths or on-demand integration seams and write .modport/goal-reports/report.json.",
            "input": {"schema": _obj({"impl": IMPL_OUT_SCHEMA, "deps": {"type": "array", "items": CODER_OUT_SCHEMA}, "env": ENV_OUT_SCHEMA, "unit": S_NE}, opt={"base": {}})},
            "output": {"schema": CODER_OUT_SCHEMA, "declared": {"coder_goal_report": {
                "path": ".modport/goal-reports/report.json", "handoff_on_rework": True, "handoff_max_chars": 3000,
            }}},
            "consumed_artifacts": {"normalized_dev_plan": ".modport/in/development-plan.json", "locked_manifest": ".modport/in/locked-manifest.json"},
            "requires_git_commit": True,
            "produces_git_commit": True,
            "forbidden_paths": [".modport/in/**", ".git/**", "gradle/wrapper/gradle-wrapper.jar"],
            "ignored_paths": list(BUILD_IGNORED_PATHS),
            "reworkable": True,
            "session_mode": "keyed",
        },
        "code_review": {
            "prompt_text": "Review target build, alignment, probe reports, and migrated code; call decide with action ok or rework.",
            "input": {"schema": _obj({"build": INTEGRATE_BUILD_OUT_SCHEMA, "verify": TARGET_VERIFY_OUT_SCHEMA}, opt={"coders": {"type": "array", "items": CODER_OUT_SCHEMA}, "candidate": CODER_OUT_SCHEMA, "base_commit": {}})},
            "output": {"schema": DECISION_SCHEMA, "declared": {"code_review_report": {"path": ".modport/code-review.json", "required": False}}},
            "consumed_artifacts": {
                "manifest_alignment_report": ".modport/in/manifest-alignment-report.json",
                "target_build_log": ".modport/in/target-build.log",
                "neoforge_server_probe_report": ".modport/in/neoforge-server-probe-report.json",
                "neoforge_client_probe_report": ".modport/in/neoforge-client-probe-report.json",
            },
            "requires_git_commit": True,
            "produces_git_commit": False,
            "writable_paths": [".modport/code-review.json"],
            "tools": {"shell": False},
            "reworkable": False,
            "session_mode": "new",
        },
        "skill_diff": {
            "prompt_text": "Author platform or Java migration skill archive and manifest under .modport/out/.",
            "input": {"schema": _obj({"lookup": SKILL_LOOKUP_OUT_SCHEMA, "env": ENV_OUT_SCHEMA, "kind": {"type": "string", "enum": ["platform", "java"]}})},
            "output": {
                "schema": SKILL_DIFF_OUT_SCHEMA,
                "declared": {
                    "skill_archive": ".modport/out/skill.zip",
                    "skill_manifest": ".modport/out/skill-manifest.json",
                },
            },
            "consumed_artifacts": {"skill_lookup_manifest": ".modport/in/skill-lookup.json", "locked_manifest": ".modport/in/locked-manifest.json"},
            "requires_git_commit": False,
            "produces_git_commit": False,
            "reworkable": True,
            "session_mode": "keyed",
        },
        "skill_review": {
            "prompt_text": "Review migration skill archive and manifest; call decide with action ok or rework.",
            "input": {"schema": _obj({"candidate": SKILL_DIFF_OUT_SCHEMA, "lookup": SKILL_LOOKUP_OUT_SCHEMA, "kind": {"type": "string", "enum": ["platform", "java"]}})},
            "output": {"schema": DECISION_SCHEMA, "declared": {"skill_review_report": {"path": "review.json", "required": False}}},
            "consumed_artifacts": {
                "skill_archive": ".modport/in/skill.zip",
                "skill_manifest": ".modport/in/skill-manifest.json",
                "skill_lookup_manifest": ".modport/in/skill-lookup.json",
            },
            "requires_git_commit": False,
            "produces_git_commit": False,
            "tools": {"shell": False},
            "reworkable": False,
            "session_mode": "new",
        },
        "probe_adapter": {
            "prompt_text": "Author or adapt target-version probe files under probe/ satisfying .modport/in/probe-contract.json.",
            "session": {"mode": "keyed", "key": "probe_adapter"},
            "session_mode": "keyed",
            "input": {
                "schema": _obj(
                    {
                        "validation": {"anyOf": [PROBE_PREPARE_OUT_SCHEMA, PROBE_VALIDATE_OUT_SCHEMA]},
                        "env": ENV_OUT_SCHEMA,
                        "prep": PROBE_PREPARE_OUT_SCHEMA,
                    },
                    opt={"attempt": I_POS, "feedback": S_ANY},
                )
            },
            "output": {
                "schema": PROBE_ADAPT_OUT_SCHEMA,
                "declared": {
                    "probe_candidate_bundle": ".modport/out/probe-candidate-bundle.json",
                },
            },
            "consumed_artifacts": {
                "locked_manifest": ".modport/in/locked-manifest.json",
                "probe_contract": ".modport/in/probe-contract.json",
                "probe_reference": ".modport/in/probe-reference.json",
                "probe_validation": ".modport/in/probe-validation.json",
            },
            "requires_git_commit": False,
            "produces_git_commit": False,
            "tools": {"shell": False},
            "writable_paths": ["probe/**", ".modport/out/**"],
            "forbidden_paths": [".modport/in/**", ".git/**"],
            "reworkable": False,
        },
        "environment_repair": {
            "input": {"schema": _obj({"diagnostic": S_NE, "allowed_actions": S_LIST, "attempted": S_LIST})},
            "output": {"schema": _obj({
                "action": {"type": "string", "enum": [*REPAIR_ACTIONS, "escalate"]},
                "reason": {"type": "string", "minLength": 1, "maxLength": 512},
            }, extra=False), "declared": {}},
            "consumed_artifacts": {},
            "requires_git_commit": False,
            "produces_git_commit": False,
            "files": {"mode": "tools", "read": [], "write": []},
            "tools": {"shell": False, "network": False},
            "reworkable": False,
            "session_mode": "new",
        },
        "supervisor": {
            "prompt_text": "Diagnose branch faults, pre-park escalation/stagnation audits, periodic progress checks, or operator questions.",
            "input": {"schema": SUPERVISOR_INPUT_SCHEMA},
            "output": {"schema": DECISION_SCHEMA, "declared": {}},
            "consumed_artifacts": {},
            "requires_git_commit": False,
            "produces_git_commit": False,
            "tools": {"shell": False},
            "reworkable": False,
            "session_mode": "new",
        },
    },
}

from .prompts import role_prompt_text

for _role_name, _role_cfg in MODPORT_AGENT_SPEC["agents"].items():
    _role_cfg["prompt_text"] = role_prompt_text(_role_name)

AGENT_ROLES: dict[str, Role] = roles_from_spec(MODPORT_AGENT_SPEC)
for _cache_role in ("architect", "coder"):
    AGENT_ROLES[_cache_role]._cache_mounts = build_cache_mounts_factory

# Bind phase-specific Triad contracts onto shared continuous Roles without altering system prompt or tools
AGENT_ROLES["architect"].bind_phase("env_adapt")
AGENT_ROLES["architect"].bind_phase(
    "plan_author",
    input_schema=_obj(
        {"inventory": INVENTORY_OUT_SCHEMA, "env": ENV_OUT_SCHEMA, "codemod": CODEMOD_PREP_OUT_SCHEMA},
        opt={"base_commit": BUILD_PREP_OUT_SCHEMA},
    ),
    output_schema=MIGRATION_PLAN_OUT_SCHEMA,
    declared_artifacts={
        "dependency_plan_doc": ".modport/dependency-plan.md",
        "migration_plan_doc": ".modport/migration-plan.md",
        "development_plan_raw": ".modport/development-plan.json",
    },
    consumed_artifacts={
        "migration_inventory": ".modport/in/migration-inventory.json",
        "locked_manifest": ".modport/in/locked-manifest.json",
        "resolved_skills": ".modport/in/resolved-skills.json",
    },
    requires_git_commit=True,
    produces_git_commit=False,
    writable_paths=ARCHITECT_PLAN_WRITABLE_PATHS,
    forbidden_paths=(".modport/in/**", ".git/**"),
    ignored_paths=(*BUILD_IGNORED_PATHS, "run/**", "runs/**"),
)
AGENT_ROLES["coder"].bind_phase(
    "__integrate__",
    input_schema=_obj(
        {"env": ENV_OUT_SCHEMA, "unit": {"type": "string", "const": "__integrate__"}},
        opt={"integrated": INTEGRATE_BUILD_OUT_SCHEMA, "impl": IMPL_OUT_SCHEMA, "source": SOURCE_OUT_SCHEMA, "base_commit": {}},
    ),
    output_schema=CODER_OUT_SCHEMA,
    consumed_artifacts={
        "locked_manifest": ".modport/in/locked-manifest.json",
        "integration_report": ".modport/in/integration-report.json",
    },
    requires_git_commit=True,
    produces_git_commit=True,
    forbidden_paths=(".modport/in/**", ".git/**", "gradle/wrapper/gradle-wrapper.jar"),
    ignored_paths=BUILD_IGNORED_PATHS,
    cache_mounts=build_cache_mounts_factory,
)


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
    """Import all domain @step modules so all 11 deterministic StepHandles are bound."""
    from . import (  # noqa: F401
        analysis_stages,
        artifact_verification,
        build_environment,
        deterministic_stages,
        development,
        goal_planning,
        handlers,
        probe_lifecycle,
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
    handoff_candidate: bool = False,
    adaptive_probe: bool | None = None,
) -> set[str]:
    """Return the exact set of stage/role callables expected to execute in a clean run of the given mode."""
    del exact_scan_versions
    use_probe = (
        bool(adaptive_probe)
        if adaptive_probe is not None
        else (workflow_mode in {"migration", "artifact_verification"} and validation_scope != "compile_package")
    )
    probe_roles = {"probe_prepare_pipeline", "probe_prepare", "probe_lock"} if use_probe else set()
    if workflow_mode == "artifact_verification":
        return {"source", "environment", "target_verify", "artifact_test_report"} | probe_roles
    if workflow_mode == "skill_generation":
        return {
            "source", "environment", "skill_lookup",
            "skill_diff", "skill_review", "skill_publish",
        }
    if handoff_candidate:
        return {
            "source", "environment", "coder",
            "target_integrate_build", "target_verify", "code_review", "delivery",
        } | probe_roles
    return {
        "source", "environment", "codemod_prepare", "architect",
        "compile_inventory", "plan_lock", "coder",
        "target_integrate_build", "target_verify", "code_review", "delivery",
    } | probe_roles
