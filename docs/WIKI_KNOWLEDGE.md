# Migration knowledge and contributions

ModPort uses [modport-wiki-for-agents](https://github.com/FlightDan/modport-wiki-for-agents) as optional, version-specific research. It supports saved Wiki references, offline research packs, editable contribution drafts and GitHub CLI sign-in.

External contributor fork routing and native Windows credential/process behavior remain unverified.

## Read and cite

Use exact source and target Minecraft, loader and Java versions. ModPort selects
matching research material; adjacent versions or an unknown loader version do
not count as a match. Wiki findings supplement research and do not establish
project acceptance. Check disputed claims against the cited official sources.

The selected catalogue, pages, revision and primary source URLs are saved under
the Run's `artifacts/wiki/`, and version-matched entries are indexed into the Run's
lightweight GraphRAG database (`artifacts/context-graph.sqlite3`; cached packs also
build `wiki-graph.sqlite3`). Agents can query matched entries and optional
`(subject, predicate, object)` `triples` on demand via `query_context_graph`
(BM25 search and symbol/edge traversal) without bloating prompts. Updating the
local cache affects later Runs and does not replace an existing Run's saved material.
Missing or unavailable research is reported as a diagnostic; ordinary research continues.

CLI migration and standalone skill requests accept `--wiki-revision REVISION`
and `--no-wiki`. Omit both to use supplementary research by default. Reading
research does not use your GitHub contributor credentials. When retrieval is
unavailable, ModPort can use the saved local research cache.

## Review and submit a draft

New portable findings recorded by research agents are automatically exported after the assignment. Approved generic findings from independent gap review are also exported. A missing or invalid optional contribution file produces a local diagnostic, without failing the migration. Re-exporting the same finding origin preserves user edits.

1. Open **研究贡献 / Research contributions** in the desktop header, or use the current Run's contribution button to recover its local exports.
2. Select a draft and review its exact version pair, editable research JSON, PR title and optional notes. Save changes before submitting.
3. Select **登录 GitHub / Sign in to GitHub**. GitHub CLI displays a device code and opens the official browser login. Confirm the account shown after login.
4. Select **提交 Draft PR / Submit Draft PR**. The host submits only the portable contribution files using that account's fork and branch. The upstream owner uses an owned branch. The draft remains locally available after a failure; retry resumes the recorded submission rather than deliberately creating a second PR.

Starting submission freezes that draft's content and account, including when a later request fails. Retry preserves that transaction. To revise a finding after submission starts, export it and prepare a separate reviewed manual PR; this first UI does not provide a duplicate-draft action. Review and save before submitting.

GitHub CLI must be installed and available on the desktop host. The first version does not bundle it or implement a separate OAuth app. Authentication uses an application-specific GitHub CLI configuration. The system credential store may share account slots with other CLI installations; the host checks the configured and observed account before submission. If a credential store is unavailable, GitHub CLI can store credentials in the private authentication directory. The UI describes this behavior; it does not guarantee keyring storage.

Authentication, private finding origins and submission receipts remain outside Run inputs and exported drafts. No authentication or upload tool is given to a research agent. Exported files exclude credentials, private project paths, Run/task identifiers and project acceptance results. These filters are a practical guard, so users still review the draft before explicitly submitting it.

## Local CLI tools

```sh
modport wiki drafts
modport wiki export --run-dir /path/to/run
modport wiki export-draft --id UUID --output /path/to/research-draft.json
modport wiki update
modport wiki update --revision research-v0.1.0
modport wiki import-pack --file /path/to/research-v0.1.0.zip
```

The desktop's **更新本地 Wiki / Update local Wiki** button performs the same download as `wiki update`. A complete update saves the catalogue and research bodies; a failed update preserves the previous cache. Importing a research pack selects the latest local cache. New online Runs still try the selected remote revision first and use the cache when retrieval is unavailable or host network tools are disabled. There is no user-facing offline-only flag in this first version. GitHub login and assisted submission are desktop actions.
