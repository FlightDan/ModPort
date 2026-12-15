# ModPort

[![Language: Simplified Chinese / English](https://img.shields.io/badge/Language-简体中文%20%2F%20English-blue)](#getting-started)
[![Desktop download: Windows](https://img.shields.io/badge/Desktop-Windows-0078D4)](https://github.com/FlightDan/ModPort/releases)
[![Desktop download: Linux](https://img.shields.io/badge/Desktop-Linux-FCC624?logo=linux&logoColor=black)](https://github.com/FlightDan/ModPort/releases)
[![License: AGPL-3.0-only](https://img.shields.io/badge/License-AGPL--3.0--only-green)](LICENSE)

[简体中文](README.md) | [English](README.en.md)

**Tired of maintaining multiple versions? Keep your focus on one main branch. Give ModPort a try.**

When Minecraft updates, your mod may need to move too. That means researching API changes, updating code, fixing build errors, and checking in-game behavior. ModPort helps you work through those recurring steps so you can spend more time on the features you want to build.

ModPort is an AI-agent-powered tool for migrating Minecraft mods from Forge to NeoForge. It organizes the full migration process into fine-grained tasks, parallel work, and layered oversight to make automated migrations easier to manage and use model budgets thoughtfully.

- **Move independent work forward in parallel.** Split a migration into clear tasks so agents can research and update separate areas at the same time, then connect the work through dependencies, integration, and verification.
- **Choose a model for each kind of work.** Use a more capable model for planning and complex decisions, and a more economical model for well-scoped execution. Configure models and reasoning effort by role and stage to focus your budget where it matters.
- **Coordinate work and follow its progress.** Dispatcher SDK manages task dependencies, execution budgets, and recovery, with independent review and supervisor agents to reduce the effort of tracking handoffs and handling interruptions.

**Less time maintaining versions, more time creating.**

[Download ModPort](https://github.com/FlightDan/ModPort/releases) · [See a migration case](#real-migration-case) · [Documentation](docs/README.md) · [Feedback and suggestions](https://github.com/FlightDan/ModPort/issues)

## Getting started

Windows and Linux users can download the desktop bundle for their platform from **[GitHub Releases](https://github.com/FlightDan/ModPort/releases)**.

| Platform | How to start |
| --- | --- |
| Windows | Extract the package to a local folder and run `ModPort.exe` |
| Linux | Extract the package to a local folder and run `./ModPort` |

The desktop bundle includes Python and Dispatcher SDK (using the embedded `DurableAgentRuntime` by default; OpenCode is optional). You will also need **Git, a JDK suitable for your project version, and access to a model service**. Linux project execution requires bubblewrap; client tests also require Xvfb. The environment check will point out missing dependencies.

1. **Configure a model.** Open “Configure Models” in the top-right corner and enter the API address, key, and model. You can choose separate models for complex tasks and routine coding, or use one model for both.
2. **Choose a project.** Provide the source repository and a branch, tag, or commit, or choose a local source directory. Confirm the source and target versions, then choose a development workspace.
3. **Set a budget and start the migration.** Follow task progress, model usage, and Supervisor chat on the execution page. Open the working directory to inspect source changes and build results.

The interface supports Simplified Chinese and English, and you can switch languages at any time from the top-right corner. The desktop app supervises migrations through systemd on Linux or Task Scheduler on Windows. Once a background task has started successfully, closing the window does not cancel it; reopen the app to check its progress. See the [desktop documentation](docs/DESKTOP.md) for environment requirements.

Platform dependencies, background execution, and current verification limits are described in the [desktop documentation](docs/DESKTOP.md). A Windows package is available, while native startup, recovery, and sandbox behavior still need full verification. macOS testing is on the roadmap below. To build from source, see the [build guide](docs/BUILDING.md).

## Real migration case

### ScalingHealth → NeoForge

**[ScalingHealth-NeoForge](https://github.com/ModPortMC/ScalingHealth-NeoForge)** is a real migration case completed with ModPort. Browse the migrated source to see what a mod project can look like after moving to NeoForge.

👉 **[Explore the ScalingHealth migration](https://github.com/ModPortMC/ScalingHealth-NeoForge)**

If you have used ModPort for a migration, you are welcome to share it here so more familiar mods can appear.

## Parallel workflow and layered oversight

A migration involves version research, dependency adaptation, code changes, and behavior verification. Some tasks are independent while others depend on earlier work. ModPort organizes these relationships into an executable workflow so agents can move forward within clearly defined scopes.

**[Dispatcher SDK](https://github.com/FlightDan/dispatcher-sdk)** manages execution and scheduling. ModPort handles the migration process, task context, and artifact handoffs, running agent tasks via the embedded `DurableAgentRuntime` by default (with an optional OpenCode adapter). Each coding task has its own agent, which can use subagents within its permissions and budget.

| Area | What it does |
| --- | --- |
| Research and planning | Read source code and version references, extract static manifests, and break the migration into dependent tasks |
| Parallel coding | Make changes in separate workspaces and deliver work for integration |
| Integration and hard gates | Integrate changes, clean up code, build and package, and run static manifest alignment plus generic NeoForge server/client probes |
| Independent review and supervision | Review changes, investigate failures or stalled work, and request repairs or recovery through the workflow |

The design aims to address three things: **less serial waiting, fewer manual handoffs, and managed model costs.** You can configure models and reasoning effort for planning, coding, supervision, review, and summaries. Use more capability for complex decisions and economical models for well-scoped tasks. Actual costs depend on project complexity, model pricing, and the number of repair attempts.

Budgets, progress, and recovery records are maintained throughout execution. Background supervision observes model responses and substantive progress, and routes issues through diagnosis and recovery while retaining the original time limit and cumulative budget. See the [workflow guide](docs/WORKFLOW.md) for details.

## More useful features

- **Local source and separate workspaces.** Start from a remote repository or a local directory. Choose a Git worktree, a directory copy, or direct editing in the original directory after explicit confirmation. Local source is also sent to the configured model service.
- **Reusable migration knowledge.** Use migration rules, skills, and community Wiki research packs to provide version-specific context for new tasks. You can review research drafts and contribute them to the community. See [Wiki knowledge and contributions](docs/WIKI_KNOWLEDGE.md).
- **Conflict repair and recovery.** When integration encounters an actual conflict, an agent works on it in an isolated workspace before returning to the original integration stage. Recovery after a driver or supervisor crash retains the original deadline and cumulative budget; the execution page shows scheduling state and observed process state separately.
- **Deterministic hard gates and pending verification.** Host executes compilation/packaging, static manifest alignment, and generic NeoForge server/client probes directly; passing all gates marks `hard_gates_status: passed` while keeping `acceptance_status: unverified` and `pending_verification` items for custom gameplay semantics that still require manual verification.
- **LAN / remote progress monitor.** Enable the built-in progress monitor from the desktop settings page to view saved Runs and submit rework from phones or other devices using a temporary token. See the details below for security guidance.

<details>
<summary><strong>Data locations and remote monitor security</strong></summary>

By default, the desktop app stores data in the OS application data directory (Tauri `app_data_dir`); set `MODPORT_DESKTOP_DATA_ROOT` to override it. `MODPORT_DATA_ROOT`, `MODPORT_OUTPUT_ROOT`, and `MODPORT_SKILL_STORE` can also override the default data, Run, and migration skill directories. For testing or local AI, enable the global unlimited-budget toggle in desktop settings or set `MODPORT_UNLIMITED_BUDGET=1` (retaining rework-round and disk safety guards).

Run data may contain source code, logs, private model settings, and migration results, so keep it in a private directory and do not sync it to public storage.

The built-in remote progress monitor physically isolates API-key mutations and project creation routes, allowing only progress observation and explicit rework submission. For remote access across networks, use a trusted HTTPS reverse proxy or SSH tunnel instead of exposing unencrypted HTTP to an untrusted network.

</details>

Learn more: [Desktop documentation](docs/DESKTOP.md) · [Workflow](docs/WORKFLOW.md) · [Run evidence](docs/EVIDENCE_PROTOCOL.md) · [Documentation index](docs/README.md)

## Roadmap

- [ ] **macOS testing:** verify installation, startup, migration execution, and recovery.
- [ ] **Broader automatic conflict repair:** cover more complex conflict scenarios and further reduce manual intervention.

If you are a mod developer and have a version, migration scenario, or feature you would like to see supported, please get in touch through **[GitHub Issues](https://github.com/FlightDan/ModPort/issues)**. You are also welcome to submit a PR and contribute code, documentation, or migration knowledge.

See the [contribution guide](CONTRIBUTING.md) for ways to contribute. For private vulnerability reports, see [security guidance](SECURITY.md).

## License

Copyright © 2026 [FlightDan](https://github.com/FlightDan/). ModPort is licensed under **[AGPL-3.0-only](LICENSE)**. Third-party components and their terms are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

ModPort's license does not automatically apply to migrated or modified mods or other files. Their licensing depends on the relevant source, dependencies, and project licenses. See the [attribution notice](ATTRIBUTION.md) for details.

If you like, you can add this acknowledgment to a migrated project: **“This project was migrated using ModPort.”**
