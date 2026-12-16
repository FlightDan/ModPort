# Migration knowledge and contributions

ModPort uses [modport-wiki-for-agents](https://github.com/FlightDan/modport-wiki-for-agents) as optional, version-ranged migration knowledge. It combines zero-token pre-agent mechanical codemods with a lightweight, zero-embedding Subject-Predicate-Object (S-P-O) GraphRAG index and one-click pure-JSON contributions.

## Dual-track consumption: mechanical codemods and S-P-O GraphRAG

ModPort splits community migration knowledge into two tracks inside each version-ranged research pack (`schema_version: 2`, backward-compatible with `schema_version: 1`):

1. **Track 1 — Pre-agent mechanical rules (`codemod_rules`)**:
   - Unambiguous 1:1 renames (`java_import`, `json_field`, `path_rename`) matched against the Run's `(source -> target)` version range (`applies_to`).
   - Executed deterministically during `codemod_prepare` before any LLM agent runs, consuming zero prompt tokens.
   - For `java_import` rules, ModPort checks the locked target platform/loader JARs first and skips any rule whose target class does not exist in the locked target artifacts.
2. **Track 2 — Controlled S-P-O GraphRAG (`entries`)**:
   - Non-trivial API transitions, multi-class paradigm shifts, and silent runtime/probe traps indexed into SQLite + FTS5 (`artifacts/context-graph.sqlite3` and cached `wiki-graph.sqlite3`) without requiring any local embedding LLM.
   - Controlled predicates (`replaced_by`, `removed_in`, `signature_changed_to`, `requires_registration`, `moved_to_package`, `split_into`, `pitfall_when`, `bus_changed_to`, `serialized_via`), CamelCase/package code tokenization, and `error_signatures` support both deterministic zero-turn unit pre-injection (`_modport_wiki_pitfalls`) and on-demand 0–2 hop `query_context_graph` queries.

Wiki material supplements migration efficiency and never establishes project acceptance. Missing or unavailable Wiki material never blocks a Run.

## One-click distillation and pure-JSON contribution

1. In a migration instance with locked versions, select **一键提炼迁移并贡献到社区 Wiki / Distill & contribute to Community Wiki** in the workbench top bar.
2. The dual-pane contribution dialog opens:
   - **Left pane (Live extraction session)**: streams the distillation session as ModPort isolates private project packages/mod IDs, scans public platform API transitions and compiler/probe fix trajectories, distills dual-track rules and S-P-O triples, and runs local deterministic privacy validation.
   - **Right pane (Extraction scope & pure JSON)**: explains what is extracted, guarantees zero user/project code, file paths, credentials or identity metadata, and previews the exact read-only JSON payload.
3. Select **仅提交纯 JSON 到社区 Wiki / Submit pure JSON to Community Wiki**. ModPort transmits only the validated JSON document to the configured Wiki inbox Worker (`MODPORT_WIKI_WORKER_URL`), or queues it in the local private outbox when offline or before a Worker endpoint is configured.

## Maintainer aggregation and local Wiki cache

Maintainers or CI can merge incoming submission JSONs (`inbox/`, `contributions/`, `platform/`, `java/`), deduplicate S-P-O triples, infer version ranges from `observed_in`, automatically demote conflicting or non-1:1 `codemod_rules` into `conflicts.json`, and render a human-readable version-range overview Markdown (`OVERVIEW.md`):

```sh
modport wiki build-pack \
  --library /path/to/wiki-checkout \
  --revision research-v0.2.0 \
  --output /path/to/research-v0.2.0.zip \
  --index-output /path/to/wiki-checkout/index.json \
  --codemod-output /path/to/wiki-checkout/codemod-rules.json \
  --conflicts-output /path/to/wiki-checkout/conflicts.json \
  --overview-output /path/to/wiki-checkout/OVERVIEW.md \
  --merge-submissions
```

Use **更新本地 Wiki / Update local Wiki** in the desktop dialog (or `modport wiki update` / `modport wiki import-pack --file ...`) to refresh the local cache for subsequent Runs.
