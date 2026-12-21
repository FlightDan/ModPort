# ModPort Animation Improvement Plans

Self-contained implementation plans for the 6 vetted motion opportunities in ModPort 2.0.0 (`frontend/src/`), stamped at commit `0e108ba5`.

Each plan can be handed directly to an executing agent with zero prior conversation context (e.g. `improve-animations execute plans/001-top-banner-edge-motion.md`).

## Plans

| # | Plan | Title | Severity | Status |
| --- | --- | --- | --- | --- |
| 001 | [001-top-banner-edge-motion.md](001-top-banner-edge-motion.md) | Animate `TopBanner` enter and exit from the top edge without shifting main content | HIGH | DONE |
| 002 | [002-supervisor-node-picker-popover.md](002-supervisor-node-picker-popover.md) | Anchor and animate `SupervisorView` attach-node popover from its trigger | MEDIUM | DONE |
| 003 | [003-provider-remove-hold-to-confirm.md](003-provider-remove-hold-to-confirm.md) | Add hold-to-confirm `clip-path` fill on destructive Remove connection button | HIGH | DONE |
| 004 | [004-tasklist-prior-stages-accordion.md](004-tasklist-prior-stages-accordion.md) | Smoothly expand and collapse `TaskListPane` prior-stages accordion with rotating chevron | MEDIUM | DONE |
| 005 | [005-providers-card-disclosure.md](005-providers-card-disclosure.md) | Transition `ProvidersTab` card expand/collapse with measured height and rotating chevron | MEDIUM | DONE |
| 006 | [006-mobile-sidebar-backdrop-sync.md](006-mobile-sidebar-backdrop-sync.md) | Synchronize `SidebarRail` mobile backdrop scrim with drawer slide transition | MEDIUM | DONE |

## Recommended execution order

1. **001** (`TopBanner` top-edge overlay) — highest app-wide leverage; eliminates the 36px main-pane jump on every save/copy/error across all views.
2. **003** (`ProvidersTab` hold-to-confirm remove) — high-leverage safety guard against accidental single-click deletion of configured providers and model catalogs.
3. **002** (`SupervisorView` attach-node popover) — fixes the only floating popover in the app with proper trigger origin (`bottom left`) and interruptible open/close.
4. **004** (`TaskListPane` prior-stages accordion) — introduces the shared `.foundry-chevron` rotation class and eliminates snapping on the primary Workbench screen.
5. **005** (`ProvidersTab` card disclosure) — reuses `.foundry-chevron` and eliminates the ~350px layout snap when expanding provider cards in Settings.
6. **006** (`SidebarRail` mobile drawer scrim sync) — introduces `--ease-drawer` and fixes the torn backdrop flash on `<768px` Remote Web Monitor viewports.

## Dependencies and shared files

- **No hard functional dependencies**, except two lightweight shared-file orderings to avoid merge conflicts if executed in parallel:
  - `frontend/src/components/Shell/SidebarRail.tsx`: touched by **001** (`TopBanner`, lines 394–426) and **006** (`SidebarRail` scrim/drawer, lines 65–78) — run **001 → 006** sequentially.
  - `frontend/src/components/Settings/ProvidersTab.tsx`: touched by **003** (`removeProvider` button, lines 170–177) and **005** (provider card toggle & body, lines 143–196) — run **003 → 005** sequentially.
  - `frontend/src/index.css`: touched by all 6 plans; **004** and **005** share the `.foundry-chevron` rule (whichever runs second reuses the existing rule rather than duplicating it).
- **Independent plans** that touch unique component files: **002** (`SupervisorView.tsx`) and **004** (`TaskListPane.tsx`).
- **Build output note**: `pnpm --dir frontend run build` emits into `src/modport/ui_static/`. If running multiple plans sequentially before a single commit, run `typecheck` and `test` after each plan and run `build` once after the final plan (or after each plan if reviewing isolated worktrees).
