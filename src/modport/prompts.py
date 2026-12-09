"""Static declarative role prompt definitions for the 12 ModPort 2.0.0 AI Roles."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .coder_readability import AUTHORING_STAGES, CORE_REQUIREMENTS

READONLY_ROLES = frozenset({
    "research_cleanup",
    "background",
    "migration_plan",
    "code_review",
    "platform_skill_review",
    "java_skill_review",
    "supervisor",
})

WEAK_PROTOCOL_ROLES = frozenset({
    "research_cleanup",
    "background",
    "code_cleanup",
    "final_cleanup",
})

STAGE_PROMPTS: dict[str, str] = {
    "research_cleanup": (
        "Inspect the checked-out source repository and materialized .modport/in/source.json "
        "and .modport/in/source-manifest.json. Write a concise repository structure and entrypoint "
        "index to .modport/research-index.md, then return JSON {summary, key_files}."
    ),
    "background": (
        "Inspect the checked-out source repository and .modport/in/source.json. "
        "Summarize mod architecture, loader hooks, registrations, mixins, and migration uncertainties "
        "in .modport/background.md, then return JSON {summary, uncertainties}. "
        "Never generate or execute source test harnesses."
    ),
    "migration_plan": (
        "Using .modport/in/migration-inventory.json, .modport/in/locked-manifest.json, and "
        ".modport/in/resolved-skills.json, author three coordinated planning artifacts: "
        ".modport/dependency-plan.md, .modport/migration-plan.md, and .modport/development-plan.json. "
        "Partition implementation tasks with acyclic dependencies and strictly disjoint owned_paths globs "
        "so parallel coder[unit] workers never touch overlapping files. Return JSON {task_count, task_ids}."
    ),
    "coder": (
        "Migrate ONLY files matching your assigned unit owned_paths in .modport/in/coder-goal.json "
        "against the target platform in .modport/in/locked-manifest.json. Do not modify .modport/in/**, "
        "unrelated units, or wrapper binaries. Record verified outcomes in .modport/goal-reports/report.json "
        "and return JSON {unit, status: 'completed', touched_files}."
    ),
    "code_cleanup": (
        "Review .modport/in/integration-report.json and .modport/in/migration-plan.md across the integrated "
        "codebase. Apply bounded readability and dead-code cleanups without changing runtime semantics, "
        "follow vendor_skills/code-simplifier/SKILL.md principles, write .modport/code-cleanup.md, "
        "and return JSON {modified, summary}."
    ),
    "code_review": (
        "Audit the migrated code tree alongside .modport/in/manifest-alignment-report.json and "
        ".modport/in/target-build.log. Verify descriptor alignment, mixin declarations, API migration "
        "completeness, and absence of skipped or fabricated checks. Call submit_decision with action='ok' "
        "when verified, or submit_decision(action='rework', target=..., instructions=...) to direct bounded fixes."
    ),
    "final_cleanup": (
        "Inspect .modport/in/neoforge-client-probe-report.json and .modport/in/manifest-alignment-report.json "
        "after runtime smoke verification. Perform only minimal post-smoke polish if needed following "
        "vendor_skills/code-simplifier/SKILL.md, write .modport/final-cleanup.md, and return JSON "
        "{worktree_modified, summary}."
    ),
    "platform_diff": (
        "Using .modport/in/skill-lookup.json and .modport/in/locked-manifest.json, author a portable "
        "version-exact platform migration skill bundle. Write .modport/out/platform-manifest.json and "
        ".modport/out/platform-skill.zip, then return JSON {kind: 'platform', skill_id, rule_count}."
    ),
    "java_diff": (
        "Using .modport/in/skill-lookup.json and .modport/in/locked-manifest.json, author a portable "
        "version-exact Java migration skill bundle. Write .modport/out/java-manifest.json and "
        ".modport/out/java-skill.zip, then return JSON {kind: 'java', skill_id, rule_count}."
    ),
    "platform_skill_review": (
        "Independently audit .modport/in/platform-skill.zip and .modport/in/platform-manifest.json "
        "for version accuracy, regex safety, and evidence quality. Call submit_decision with action='ok' "
        "or submit_decision(action='rework', target='platform_diff', instructions=...)."
    ),
    "java_skill_review": (
        "Independently audit .modport/in/java-skill.zip and .modport/in/java-manifest.json "
        "for JDK version accuracy, regex safety, and evidence quality. Call submit_decision with action='ok' "
        "or submit_decision(action='rework', target='java_diff', instructions=...)."
    ),
    "supervisor": (
        "Inspect branch fault diagnostics, periodic progress summaries, or operator questions. "
        "For workflow supervision incidents, call submit_decision with action in "
        "('retry', 'rework', 'wait', 'waive', 'escalate', 'abort', 'ok')."
    ),
}


def stage_protocol_tier(stage: str) -> str:
    return "weak" if stage in WEAK_PROTOCOL_ROLES else "strong"


def stage_rule_keys(stage: str) -> tuple[str, ...]:
    if stage in {"background", "research_cleanup"}:
        return ()
    if stage in {"platform_diff", "java_diff", "platform_skill_review", "java_skill_review"}:
        return ("evidence_protocol",)
    if stage in {"migration_plan"}:
        return ("agent_rules", "evidence_protocol")
    return ("agent_rules",)


def _load_bundled_rule_excerpt(rule_key: str) -> str:
    rel = "rules/AGENT_RULES.md" if rule_key == "agent_rules" else "rules/EVIDENCE_PROTOCOL.md"
    path = Path(__file__).resolve().parent / rel
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8").strip()


def role_prompt_text(stage: str) -> str:
    """Assemble the static in-memory prompt_text for one declarative AgentApp Role."""
    base = STAGE_PROMPTS.get(stage, f"Execute role {stage}.")
    sections = [base]
    if stage in AUTHORING_STAGES:
        sections.append(CORE_REQUIREMENTS)
    if stage in {"code_cleanup", "final_cleanup"}:
        simplifier = Path(__file__).resolve().parent / "vendor_skills/code-simplifier/SKILL.md"
        if simplifier.is_file():
            sections.append("Reference skill: vendor_skills/code-simplifier/SKILL.md")
    for rk in stage_rule_keys(stage):
        excerpt = _load_bundled_rule_excerpt(rk)
        if stage in READONLY_ROLES and excerpt:
            excerpt = "\n".join(ln for ln in excerpt.splitlines() if "MODPORT_TARGET_RUNTIME_DIR" not in ln)
        if excerpt:
            sections.append(excerpt)
    if stage not in READONLY_ROLES:
        sections.append(
            "Route runtime game directories through MODPORT_TARGET_RUNTIME_DIR (shared by prerequisite versions across migrations; "
            "Reuse existing worlds by default) and MODPORT_GRADLE_LAUNCHER; preserve observable behavior, public APIs, registrations, "
            "resources, persistence, networking, frozen IDs and assertions. Host runs deterministic manifest alignment and generic "
            "NeoForge probes; sandbox execution only."
        )
    sections.append(
        "If runtime input contains `_sdk_rework_feedback`, address every rework instruction and diagnostic before completing."
    )
    return "\n\n".join(s for s in sections if s)


build_role_prompt = role_prompt_text
