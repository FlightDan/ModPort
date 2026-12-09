# ModPort Evidence Protocol (`workflow v1`)

Shared rubric criteria live in `artifacts/acceptance-rubric.json`; do not copy the rubric into prompts or reports.

## Deterministic Hard Gates
1. **Build & Static Manifest Alignment (`target_build`)**: Host builds the target JAR (`clean`, optional `runData`, `build`), verifies clean git status, extracts the packaged JAR manifest, and runs `align_manifests(source_manifest, target_manifest, jar_manifest, target_minecraft=...)` (`artifacts/manifest-alignment-report.json`). Mismatched mod IDs, missing static registrations, missing `META-INF/neoforge.mods.toml`, `net.minecraftforge` leftovers, malformed JSON, missing lang/asset/datapack entries, or legacy plural datapack paths (`recipes/`, `loot_tables/`, `tags/blocks/`, etc. on MC 1.21+/26.1) fail hard (`manifest_alignment_failed`).
2. **NeoForge Server Probe (`acceptance_build`)**: Host injects the host-owned generic `modport_probe` mod into the isolated CoW server game directory, launches headless `runServer` (plus `runGameTestServer` when native `@GameTest` exists), verifies `ModList` loading, dumps live `BuiltInRegistries`, places/saves mod blocks & `EntityBlock`/`BlockEntity` instances in the overworld, exercises `ItemStack` & `CreativeModeTab` initialization, runs `server.saveEverything`, aligns live registries with static manifests, and scans logs for datapack/resource errors (`artifacts/neoforge-server-probe-report.json`).
3. **NeoForge Client Probe (`client_smoke`)**: Host launches `runClient` under `Xvfb` with `ClientDiagnostics` (`MODPORT_EXECUTION_ID`, `MODPORT_CLIENT_STATE`), handles onboarding transitions cleanly to `TitleScreen`, fails fast on unexpected error screens, verifies client `ModList` + item/tab initialization, and stops cleanly (`artifacts/neoforge-client-probe-report.json`).

## Binary Artifact Verification (`artifact_verification`)
- Verifies the immutable delivered JAR on both static manifest alignment and generic server/client probes inside isolated classpaths without modifying product sources (`artifacts/artifact-verification-report.json`).

## Honest Unverified Semantics & Analysis (`mod_analysis`)
- Passing all hard gates sets `hard_gates_status="passed"` while keeping `acceptance_status="unverified"` with explicit `pending_verification` items (`custom_gameplay_semantics`, `gui_visual_layout_and_interaction`, `multiplayer_and_edge_case_interactions`).
- `mod_analysis` uses `schema_version=2` (`candidates`, `gap_assessments`) with exact catalog `gap_id`s, real baseline-relative `usage_locations`, `applicable=false`/`not_applicable` filtering for unused domains, and separated `knowledge` vs `verification` duties.
