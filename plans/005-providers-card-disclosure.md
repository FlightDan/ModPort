# 005 — Transition ProvidersTab card expand/collapse with measured height and rotating chevron

- **Status**: DONE
- **Commit**: 0e108ba5
- **Severity**: MEDIUM
- **Category**: Missed opportunities
- **Estimated scope**: 2 files (`frontend/src/index.css`, `frontend/src/components/Settings/ProvidersTab.tsx`), ~90 lines changed

## Problem

In Settings → Providers (`ProvidersTab.tsx`), each provider card switches between two different layouts: a compact ~48px model-chip summary strip (`!isOpen`) and a ~350px configuration form plus editable models table (`isOpen`). Clicking the header swaps `<ChevronDown>` / `<ChevronRight>` with no rotation and snaps the ~300px+ height change in `0ms`, abruptly pushing all sibling provider cards below it out of view.

```tsx
/* frontend/src/components/Settings/ProvidersTab.tsx:1-2 — current */
import { ChevronDown, ChevronRight, Plus } from 'lucide-react';
import { useState } from 'react';
```

```tsx
/* frontend/src/components/Settings/ProvidersTab.tsx:142-197 — current */
            <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3">
              <button
                type="button"
                onClick={() =>
                  setExpanded((prev) => ({ ...prev, [provider.id]: !isOpen }))
                }
                className="flex items-center gap-2.5 text-left min-w-0"
              >
                <span className="inline-flex h-5 w-5 items-center justify-center rounded-[3px] border border-[#2c2e2c] bg-[#161716] text-[#a3a7a2]">
                  {isOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
                </span>
                <span className="text-[14px] font-semibold text-[#ecece8] truncate">
                  {provider.name || provider.id}
                </span>
                <span className="rounded-[3px] border border-[#2c2e2c] bg-[#161716] px-1.5 py-0.5 font-mono text-[11px] text-[#747873]">
                  {provider.id}
                </span>
                <StatusPill tone={provider.api_key_configured || provider.api_key ? 'patina' : 'neutral'}>
                  {provider.api_key_configured || provider.api_key
                    ? t('settings.providerKeySaved')
                    : t('settings.providerKeyEmpty')}
                </StatusPill>
              </button>
              ...
            </div>

            {!isOpen ? (
              <div className="border-t border-[#2c2e2c]/70 px-4 py-2.5 flex flex-wrap gap-2">
                ...
              </div>
            ) : (
              <div className="border-t border-[#2c2e2c] px-4 py-4 flex flex-col gap-4">
                ...
              </div>
            )}
```

## Target

Rotate a single `<ChevronRight>` icon `0deg` → `90deg` over `180ms var(--ease-out)` and wrap the card's collapsed/expanded body in a measured-height disclosure container (`ResizeObserver` + `useLayoutEffect`) that smoothly transitions `height` over `220ms var(--ease-out)` while fading the incoming view in via `@starting-style` (`opacity: 0` → `1`, `180ms var(--ease-out)`). Measuring via `ResizeObserver` also keeps height accurate when models are added, edited, or imported inside an open provider card:

```css
/* target in frontend/src/index.css */
.foundry-chevron {
  transform: rotate(0deg);
  transition: transform 180ms var(--ease-out);
}

.foundry-chevron[data-open='true'] {
  transform: rotate(90deg);
}

.foundry-disclosure-body {
  overflow: hidden;
  transition: height 220ms var(--ease-out);
}

.foundry-disclosure-pane {
  opacity: 1;
  transition: opacity 180ms var(--ease-out);
}

@starting-style {
  .foundry-disclosure-pane {
    opacity: 0;
  }
}

@media (prefers-reduced-motion: reduce) {
  .foundry-chevron {
    transition-duration: 0.01ms;
  }
  .foundry-disclosure-body {
    transition-duration: 0.01ms;
  }
  .foundry-disclosure-pane {
    transition: opacity 120ms var(--ease-out);
  }
}
```

Where `--ease-out` is `cubic-bezier(0.23, 1, 0.32, 1)` (`frontend/src/index.css:65`). Measured height on accordions is an explicitly permitted exception to the transform/opacity-only rule.

## Repo conventions to follow

- Global tokens and `.foundry-*` motion classes live in `frontend/src/index.css`; `--ease-out` is already defined at `frontend/src/index.css:65`.
- Exemplar of existing explicit-property CSS transitions: `.foundry-btn` at `frontend/src/index.css:109-114` uses `var(--ease-out)` without `transition: all`.
- Reduced-motion overrides live in `@media (prefers-reduced-motion: reduce)` at `frontend/src/index.css:178-190`. Keep reduced-motion gentler (`opacity` `120ms var(--ease-out)` on `.foundry-disclosure-pane` while dropping height travel).
- `.foundry-chevron` is shared with Plan 004 (`TaskListPane.tsx`); define it once in `frontend/src/index.css` if not already present.

## Steps

1. In `frontend/src/index.css`, add `.foundry-chevron`, `.foundry-chevron[data-open='true']` (skip if already added by Plan 004), `.foundry-disclosure-body`, `.foundry-disclosure-pane`, and the `@starting-style` block shown in Target below `.status-dot-running` (around line 146). Inside `@media (prefers-reduced-motion: reduce)` (`frontend/src/index.css:178-190`), append the `.foundry-chevron`, `.foundry-disclosure-body`, and `.foundry-disclosure-pane` rules shown in Target (do NOT add `.foundry-disclosure-pane` to the `0.01ms !important` block).
2. In `frontend/src/components/Settings/ProvidersTab.tsx`:
   - Remove the unused `ChevronDown` import on line 1 (`import { ChevronRight, Plus } from 'lucide-react';`).
   - Ensure `React` (or `type ReactNode`), `useLayoutEffect`, `useRef`, and `useState` are imported from `'react'` (preserve any additional hooks added if Plan 003 was already executed).
   - Add a local `ProviderCardBody` component directly above `export function ProvidersTab`:
     ```tsx
     function ProviderCardBody({
       stateKey,
       children,
     }: {
       stateKey: string;
       children: React.ReactNode;
     }) {
       const innerRef = useRef<HTMLDivElement | null>(null);
       const [height, setHeight] = useState<number | null>(null);

       useLayoutEffect(() => {
         const el = innerRef.current;
         if (!el) return undefined;
         const measure = () => {
           const next = Math.ceil(el.getBoundingClientRect().height);
           setHeight((prev) => (prev === next ? prev : next));
         };
         measure();
         if (typeof ResizeObserver === 'undefined') return undefined;
         const ro = new ResizeObserver(measure);
         ro.observe(el);
         return () => ro.disconnect();
       }, [stateKey]);

       return (
         <div
           className="foundry-disclosure-body"
           style={height === null ? undefined : { height: `${height}px` }}
         >
           <div ref={innerRef}>
             <div key={stateKey} className="foundry-disclosure-pane">
               {children}
             </div>
           </div>
         </div>
       );
     }
     ```
3. In `frontend/src/components/Settings/ProvidersTab.tsx:143-152`, add `aria-expanded={isOpen}` to the header toggle button and replace the swapped chevron icons with the single rotating `<ChevronRight>`:
   ```tsx
              <button
                type="button"
                aria-expanded={isOpen}
                onClick={() =>
                  setExpanded((prev) => ({ ...prev, [provider.id]: !isOpen }))
                }
                className="flex items-center gap-2.5 text-left min-w-0"
              >
                <span className="inline-flex h-5 w-5 items-center justify-center rounded-[3px] border border-[#2c2e2c] bg-[#161716] text-[#a3a7a2]">
                  <ChevronRight
                    data-open={isOpen ? 'true' : 'false'}
                    className="foundry-chevron h-3.5 w-3.5"
                  />
                </span>
   ```
4. In `frontend/src/components/Settings/ProvidersTab.tsx:181-392`, wrap the `{!isOpen ? (...) : (...)}` branch inside `<ProviderCardBody stateKey={isOpen ? 'open' : 'closed'}>`:
   ```tsx
            <ProviderCardBody stateKey={isOpen ? 'open' : 'closed'}>
              {!isOpen ? (
                <div className="border-t border-[#2c2e2c]/70 px-4 py-2.5 flex flex-wrap gap-2">
                  {/* existing collapsed model chips unchanged */}
                </div>
              ) : (
                <div className="border-t border-[#2c2e2c] px-4 py-4 flex flex-col gap-4">
                  {/* existing expanded provider form & models table unchanged */}
                </div>
              )}
            </ProviderCardBody>
   ```

## Boundaries

- Do NOT modify the "Remove connection" button at `ProvidersTab.tsx:170-177` (that belongs to Plan 003; keep whichever version is currently present).
- Do NOT animate individual rows inside the models table (`ProvidersTab.tsx:268-354`).
- Do NOT modify `SettingsView.tsx`, `RolesTab.tsx`, `BillingTab.tsx`, or `EnvironmentTab.tsx`.
- Do NOT add new dependencies (e.g. Framer Motion).
- Do NOT use `transition: all` or `@keyframes`.
- If a step does not match the code you find (drift since commit `0e108ba5`), STOP and report instead of improvising.

## Verification

- **Mechanical**:
  - `pnpm --dir frontend run typecheck` — exits 0 with zero TypeScript errors.
  - `pnpm --dir frontend run test` — exits 0 with all Vitest suites passing.
  - `pnpm --dir frontend run build` — exits 0 (writes static assets to `src/modport/ui_static/`).
- **Feel check**: open Settings → Providers with 2+ providers (click "Add API connection" if needed), expand/collapse cards, and confirm:
  - Clicking a collapsed card smoothly glides its height from the compact chip row (~48px) to the full form (~350px) in `220ms`, smoothly pushing lower cards down instead of snapping them off-screen, while the chevron rotates `90deg` in `180ms`.
  - Clicking the header again mid-expansion smoothly reverses height from the current interpolated value back to the collapsed strip without snapping or clipping text after settling.
  - Clicking "Add model" / "Remove" inside an expanded card updates card height cleanly via `ResizeObserver` without clipping the action bar at the bottom.
  - Check live feel in Tauri WebView / browser: if `height` transition causes noticeable jitter on large model lists (e.g. 20+ imported models), note it in review rather than exceeding `250ms`.
  - In DevTools Animations panel at `10%` playback speed, confirm `.foundry-disclosure-body` transitions `height` with `220ms cubic-bezier(0.23, 1, 0.32, 1)` and `.foundry-disclosure-pane` fades `opacity` over `180ms`.
  - In DevTools Rendering panel, toggle `prefers-reduced-motion: reduce` and confirm height changes immediately with zero sweep while the swapped content retains a gentle `120ms` opacity fade.
- **Done when**: all mechanical checks pass, provider expand/collapse transitions smoothly and interruptibly without clipping dynamic model rows, and reduced-motion drops height travel while keeping opacity feedback.
