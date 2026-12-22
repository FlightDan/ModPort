# Third-party notices

ModPort's AGPL-3.0-only declaration applies to the project as a whole, subject
to the licenses and notices of the separately identified material below.
It does not replace those licenses or claim ownership of third-party work.

## Bundled source material

| Component | Location | Upstream | License |
| --- | --- | --- | --- |
| ModPort adaptation of Code Simplifier | `src/modport/vendor_skills/code-simplifier/` | https://github.com/anthropics/claude-plugins-official/tree/main/plugins/code-simplifier | Apache-2.0; accompanying `LICENSE` and `NOTICE` |

Code Simplifier has been adapted for ModPort's migration scope and host
execution boundaries; its upstream Apache-2.0 text is preserved alongside the
adaptation. Upstream license locations were checked on 2026-10-06.

## Runtime dependencies

The Windows AppContainer JVM agent includes ASM 9.9.1 (BSD-3-Clause,
https://asm.ow2.io/). The notice is in `src/modport/windows_java/LICENSE`
and in the agent's `META-INF/ASM-LICENSE`.

`dispatcher-sdk==0.9.0.dev2` is a separate Apache-2.0 project.

> Agent Dispatcher SDK\
> Copyright 2026 The Agent Dispatcher Authors\
> This product includes software developed by the Agent Dispatcher contributors.

The Python wheel declares the dependency; it does not embed the SDK. The
desktop bundle includes the matching SDK source and retains its `LICENSE`
and `NOTICE` in `licenses/`. See [docs/BUILDING.md](docs/BUILDING.md) for the
required SDK build inputs.

ModPort also declares open-source Python runtime dependencies installed from
PyPI wheels under their respective upstream permissive terms: `pydantic` (MIT),
`click` (BSD-3-Clause), `httpx` (BSD-3-Clause), `packaging` (Apache-2.0 OR
BSD-2-Clause), `psutil` (BSD-3-Clause), `tree-sitter` (MIT),
`tree-sitter-java` (MIT), `tree-sitter-kotlin` (MIT), `fastapi` (MIT),
`uvicorn` (BSD-3-Clause), `textual` (MIT), `rich` (MIT), and `tomli` (MIT, on
Python < 3.11).

## Frontend and desktop shell

The unified UI bundle (`src/modport/ui_static/`) is built from `frontend/` using
open-source JavaScript/TypeScript packages (including React, React Flow, Dagre,
Radix UI, TanStack Query, i18next, Lucide, Tailwind CSS, and IBM Plex fonts under
their respective MIT / OFL-1.1 licenses).

Desktop bundles use Tauri v2 (Apache-2.0 OR MIT) with the host OS WebView
(WebKitGTK on Linux, WebView2 on Windows, WKWebView on macOS), and additionally
contain embedded Python and optionally OpenCode, each under its own upstream
terms. Preserve the license and third-party notice files shipped in their
official runtime archives. The desktop assembly script also copies the supplied
OpenCode license into `licenses/OpenCode-LICENSE.txt`. The complete runtime
archives, including their notices, must accompany a binary distribution.
ModPort's license does not relicense these runtimes.

Runtime download inputs and build requirements are documented in
[docs/BUILDING.md](docs/BUILDING.md). A source-only ModPort distribution does
not include those runtime binaries or the SDK checkout.

## Migrated projects and downloaded tools

Minecraft, Forge, NeoForge, Fabric, mods, JDKs, Gradle distributions and other
downloaded dependencies are not covered by ModPort's license. Their own terms
apply. Local migration instances, source archives, caches, credentials and
historical validation records are not part of the public source distribution.
