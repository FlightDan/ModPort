# 004 — Smoothly expand and collapse TaskListPane prior-stages accordion with rotating chevron

- **Status**: DONE
- **Commit**: 0e108ba5
- **Severity**: MEDIUM
- **Category**: Missed opportunities
- **Estimated scope**: 2 files (`frontend/src/index.css`, `frontend/src/components/Workbench/TaskListPane.tsx`), ~65 lines changed

## Problem

On the primary Workbench screen (`TaskListPane.tsx`), the "Completed prior stages" (`已完成前置阶段`) section conditionally mounts and unmounts its task list in `0ms` and swaps `<ChevronDown>` / `<ChevronRight>` with zero rotation transition. Toggling it snaps the bottom of the scrollable task pane abruptly, making it harder to keep spatial context in long runs. In addition, the collapsed-stage rows use ungated Tailwind `hover:bg-[#1b1c1b]`.

```tsx
/* frontend/src/components/Workbench/TaskListPane.tsx:1-2 — current */
import { Check, ChevronDown, ChevronRight } from 'lucide-react';
import { useState } from 'react';
```

```tsx
/* frontend/src/components/Workbench/TaskListPane.tsx:172-215 — current */
        {priorCompleted.length > 0 && (
          <div className="mt-2 border-t border-[#2c2e2c] pt-3">
            <button
              type="button"
              onClick={() => setPriorOpen((v) => !v)}
              className="flex w-full items-center justify-between text-[12px] text-[#747873] hover:text-[#a3a7a2]"
            >
              <span className="inline-flex items-center gap-1.5">
                {priorOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
                <span>{t('workbench.priorStages')}</span>
              </span>
              <span className="font-mono text-[11px]">
                {t('workbench.priorCompleted', { count: priorCompleted.length })}
              </span>
            </button>

            {priorOpen && (
              <div className="mt-2 flex flex-col divide-y divide-[#2c2e2c]/60">
                {priorCompleted.map((task) => (
                  <button
                    key={task.id}
                    type="button"
                    onClick={() => onSelectTask(task.id)}
                    className={cn(
                      'flex w-full items-center justify-between gap-3 py-2 px-2 text-left text-[12px] rounded-[4px] transition-colors',
                      selectedTaskId === task.id ? 'bg-[#222422] text-[#ecece8]' : 'hover:bg-[#1b1c1b]',
                    )}
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      <Check className="h-3.5 w-3.5 shrink-0 text-[#747873]" />
                      <span className="truncate text-[#a3a7a2]">{task.label}</span>
                      {task.detail && (
                        <span className="hidden sm:inline truncate text-[11.5px] text-[#747873]">
                          {task.detail}
                        </span>
                      )}
                    </div>
                    <span className="font-mono text-[11px] text-[#747873] shrink-0">{task.stageId}</span>
                  </button>
                ))}
              </div>
            )}
          </div>
        )}
```

## Target

Use a single `<ChevronRight>` icon that rotates `0deg` → `90deg` over `180ms var(--ease-out)` and an interruptible CSS `grid-template-rows: 0fr` → `1fr` + `opacity` accordion wrapper over `200ms var(--ease-out)`. Using `grid-template-rows` keeps the transition pure CSS (zero stale pixel heights when SSE appends newly completed stages while open) and seamlessly retargets on rapid clicks:

```css
/* target in frontend/src/index.css */
.foundry-chevron {
  transform: rotate(0deg);
  transition: transform 180ms var(--ease-out);
}

.foundry-chevron[data-open='true'] {
  transform: rotate(90deg);
}

.foundry-accordion {
  display: grid;
  grid-template-rows: 0fr;
  opacity: 0;
  visibility: hidden;
  transition:
    grid-template-rows 200ms var(--ease-out),
    opacity 160ms var(--ease-out),
    visibility 0ms linear 200ms;
}

.foundry-accordion[data-open='true'] {
  grid-template-rows: 1fr;
  opacity: 1;
  visibility: visible;
  transition:
    grid-template-rows 200ms var(--ease-out),
    opacity 180ms var(--ease-out),
    visibility 0ms linear 0ms;
}

.foundry-accordion-inner {
  min-height: 0;
  overflow: hidden;
}

.foundry-prior-row {
  transition: background-color 140ms ease, color 140ms ease;
}

@media (hover: hover) and (pointer: fine) {
  .foundry-prior-row:not([data-selected='true']):hover {
    background-color: var(--bg-bench);
  }
}

@media (prefers-reduced-motion: reduce) {
  .foundry-chevron {
    transition-duration: 0.01ms;
  }
  .foundry-accordion {
    transition:
      opacity 120ms var(--ease-out),
      visibility 0ms linear 120ms;
  }
  .foundry-accordion[data-open='true'] {
    transition:
      opacity 120ms var(--ease-out),
      visibility 0ms linear 0ms;
  }
}
```

Where `--ease-out` is `cubic-bezier(0.23, 1, 0.32, 1)` (`frontend/src/index.css:65`) and `--bg-bench` is `#1b1c1b` (`frontend/src/index.css:40`).

## Repo conventions to follow

- Global tokens and `.foundry-*` motion helpers live in `frontend/src/index.css`; `--ease-out` is defined at `frontend/src/index.css:65` and `--bg-bench` at `frontend/src/index.css:40`.
- Exemplar of existing CSS transform transition: `.foundry-btn` (`frontend/src/index.css:109-114`) transitions explicit properties with `var(--ease-out)` and avoids `transition: all`.
- `cn(...)` from `../ui/Primitives` is already imported in `frontend/src/components/Workbench/TaskListPane.tsx:12`.

## Steps

1. In `frontend/src/index.css`, add `.foundry-chevron`, `.foundry-chevron[data-open='true']` (skip if already added by Plan 005), `.foundry-accordion`, `.foundry-accordion[data-open='true']`, `.foundry-accordion-inner`, `.foundry-prior-row`, and its `@media (hover: hover) and (pointer: fine)` rule below `.status-dot-running` (around line 146). Inside `@media (prefers-reduced-motion: reduce)` (`frontend/src/index.css:178-190`), append the reduced-motion `.foundry-chevron` and `.foundry-accordion` overrides shown in Target (do NOT add `.foundry-accordion` to the `0.01ms !important` block so gentle `120ms` opacity fade remains).
2. In `frontend/src/components/Workbench/TaskListPane.tsx:1`, remove the now-unused `ChevronDown` import:
   ```tsx
   import { Check, ChevronRight } from 'lucide-react';
   ```
3. In `frontend/src/components/Workbench/TaskListPane.tsx:172-215`, replace the prior-stages toggle and conditional `{priorOpen && (...)}` block with the rotating `<ChevronRight>` and always-mounted `.foundry-accordion` wrapper (setting `aria-expanded`, `aria-hidden`, and `tabIndex={priorOpen ? 0 : -1}` on hidden rows):
   ```tsx
        {priorCompleted.length > 0 && (
          <div className="mt-2 border-t border-[#2c2e2c] pt-3">
            <button
              type="button"
              aria-expanded={priorOpen}
              onClick={() => setPriorOpen((v) => !v)}
              className="flex w-full items-center justify-between text-[12px] text-[#747873] hover:text-[#a3a7a2]"
            >
              <span className="inline-flex items-center gap-1.5">
                <ChevronRight
                  data-open={priorOpen ? 'true' : 'false'}
                  className="foundry-chevron h-3.5 w-3.5 shrink-0"
                />
                <span>{t('workbench.priorStages')}</span>
              </span>
              <span className="font-mono text-[11px]">
                {t('workbench.priorCompleted', { count: priorCompleted.length })}
              </span>
            </button>

            <div
              aria-hidden={!priorOpen}
              data-open={priorOpen ? 'true' : 'false'}
              className="foundry-accordion"
            >
              <div className="foundry-accordion-inner">
                <div className="mt-2 flex flex-col divide-y divide-[#2c2e2c]/60">
                  {priorCompleted.map((task) => {
                    const isSelected = selectedTaskId === task.id;
                    return (
                      <button
                        key={task.id}
                        type="button"
                        tabIndex={priorOpen ? 0 : -1}
                        data-selected={isSelected ? 'true' : 'false'}
                        onClick={() => onSelectTask(task.id)}
                        className={cn(
                          'foundry-prior-row flex w-full items-center justify-between gap-3 py-2 px-2 text-left text-[12px] rounded-[4px]',
                          isSelected && 'bg-[#222422] text-[#ecece8]',
                        )}
                      >
                        <div className="flex items-center gap-2 min-w-0">
                          <Check className="h-3.5 w-3.5 shrink-0 text-[#747873]" />
                          <span className="truncate text-[#a3a7a2]">{task.label}</span>
                          {task.detail && (
                            <span className="hidden sm:inline truncate text-[11.5px] text-[#747873]">
                              {task.detail}
                            </span>
                          )}
                        </div>
                        <span className="font-mono text-[11px] text-[#747873] shrink-0">{task.stageId}</span>
                      </button>
                    );
                  })}
                </div>
              </div>
            </div>
          </div>
        )}
   ```

## Boundaries

- Do NOT animate the active stage's `currentTasks` cards (`TaskListPane.tsx:82-169`) — live task lists must remain instant with zero stagger.
- Do NOT modify `WorkbenchView.tsx`, `DockedInspector.tsx`, or `DagTopologyPane.tsx`.
- Do NOT use `transition: all` or `@keyframes`.
- Do NOT add new dependencies.
- If a step does not match the code you find (drift since commit `0e108ba5`), STOP and report instead of improvising.

## Verification

- **Mechanical**:
  - `pnpm --dir frontend run typecheck` — exits 0 with zero TypeScript errors.
  - `pnpm --dir frontend run test` — exits 0 with all Vitest suites passing.
  - `pnpm --dir frontend run build` — exits 0 (writes static assets to `src/modport/ui_static/`).
- **Feel check**: open WorkbenchView on a run at Stage 02+ (so "Completed prior stages" is rendered), toggle the section repeatedly, and confirm:
  - The single chevron rotates cleanly between `0deg` and `90deg` in `180ms` while the list smoothly expands/collapses over `200ms`.
  - Spamming the toggle mid-collapse smoothly reverses direction from the current height without snapping or restarting from zero.
  - When collapsed, pressing `Tab` skips all hidden prior-stage task buttons.
  - In DevTools Animations panel at `10%` playback speed, confirm `grid-template-rows` uses `200ms cubic-bezier(0.23, 1, 0.32, 1)` and chevron `transform` uses `180ms cubic-bezier(0.23, 1, 0.32, 1)`.
  - In DevTools Rendering panel, toggle `prefers-reduced-motion: reduce` and confirm the chevron flips cleanly and rows reveal via a gentle `120ms` opacity fade without height sweep.
- **Done when**: all mechanical checks pass, accordion expand/collapse and chevron rotation are smooth and interruptible, collapsed buttons are untabbable, and hover is gated to fine pointers.
