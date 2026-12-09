# ModPort Agent Rules (`workflow v1`)

## Workspace & Sandbox Boundaries
- Edit only your assigned workspace and owned paths. Never modify host evidence, `.modport/` host artifacts, or external checkouts.
- Read Run artifacts (`artifacts/`) only via `modport_sandbox_read_run_artifact` (use `offset`/`limit` for large files); workspace file tools and `/workspace` shell commands cannot read host `artifacts/` paths.
- Execute project code only via `modport_sandbox_run_project_command` when your assignment permits execution. Read-only, review, and planning stages must not execute project code.
- Use `modport_sandbox_read_source_archive` (`context="original"` or `"target"`, `source_kind="platform"` or `"loader"`) for locked platform/loader sources; call `modport_sandbox_prepare_source_archive` if original NeoForge text is absent. Never treat original source reading as runtime acceptance.
- Launch all nested Gradle via `MODPORT_GRADLE_PYTHON` with `[MODPORT_GRADLE_LAUNCHER, "--", <wrapper>, <args>]`, preserving `MODPORT_GRADLE_USER_HOME`, `MODPORT_PROJECT_CACHE_ROOT`, `MODPORT_GRADLE_BUILD_CACHE`, and `MODPORT_TARGET_RUNTIME_DIR`.

## Deterministic Hard Gates & Pending Verification Policy
- Original mod functionality is user-confirmed; host replaces LLM-written behavior tests with deterministic hard gates: compilation + packaging, static manifest alignment (`source_manifest` vs `worktree` vs packaged JAR vs runtime registries), headless NeoForge server startup/registry/block/item probe (`acceptance_build`), and NeoForge Xvfb client startup/title probe (`client_smoke`).
- Preserve every source mod ID, registration ID, datapack entry (1.21+/26.1 singular directories such as `recipe/`, `loot_table/`, `tags/block/`), client item definition (`assets/<modid>/items/<id>.json`), and lang key. Never stub mechanics, insert `TODO` placeholders, or delete features to pass compilation.
- Keep `acceptance_status: "unverified"` with explicit `pending_verification` items for custom gameplay semantics, GUI interactions, and multiplayer edge cases.

## Prohibited Verification & Fabrication
- Never add SHA-1, SHA-256, checksum, or fingerprint verification gates unless explicitly requested. Never fabricate passing checks, logs, or reports.

## Decisions, Rework & Handoffs
- Reviewers and supervisors submit terminal decisions via `modport_rework_submit_decision` (use `modport_rework_list_rework_targets` first when requesting `action="rework"`). Prose alone never schedules rework or stops a task.
- Reserve `action="stop"` for host-confirmed budget exhaustion or conclusively proved unrecoverable errors/software bugs.
- Coders complete assigned edits and return a handoff without waiting for host integration; subagent delegation (`task`) requires English prompts, disjoint file ownership, and the parent's deadline/budget.
- Never place credentials or private reasoning in prompts, evidence, or logs.
