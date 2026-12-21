# 003 — Add hold-to-confirm clip-path fill on destructive Remove connection button

- **Status**: DONE
- **Commit**: 0e108ba5
- **Severity**: HIGH
- **Category**: Missed opportunities
- **Estimated scope**: 4 files (`frontend/src/index.css`, `frontend/src/components/Settings/ProvidersTab.tsx`, `frontend/src/i18n/locales/en.json`, `frontend/src/i18n/locales/zh-CN.json`), ~95 lines changed

## Problem

In Settings → Providers (`ProvidersTab.tsx`), each provider card header places a `variant="danger"` "Remove connection" (`移除连接`) button directly across from the expand/collapse toggle with no confirmation modal. A single accidental click immediately deletes the provider's base URL, API key draft, and entire model catalog from the working configuration.

```tsx
/* frontend/src/components/Settings/ProvidersTab.tsx:166-178 — current */
              <div className="flex items-center gap-2.5">
                <span className="font-mono text-[11.5px] text-[#747873]">
                  {t('settings.providerModelCount', { count: provider.models.length })}
                </span>
                <Button
                  size="sm"
                  variant="danger"
                  disabled={providers.length <= 1}
                  onClick={() => removeProvider(pIdx)}
                >
                  {t('settings.removeProvider')}
                </Button>
              </div>
```

## Target

Replace the single-click deletion with a dual-layer `clip-path` hold-to-confirm interaction on the button itself (zero layout width jump, asymmetric timing: slow linear hold fill, fast ease-out snap-back on early release):

```css
/* target in frontend/src/index.css */
.foundry-hold-btn {
  touch-action: none;
}

.foundry-hold-fill {
  clip-path: inset(0 100% 0 0);
  transition: clip-path 200ms var(--ease-out);
}

.foundry-hold-btn[data-holding='true'] .foundry-hold-fill {
  clip-path: inset(0 0 0 0);
  transition: clip-path 1800ms linear;
}

@media (prefers-reduced-motion: reduce) {
  .foundry-hold-fill {
    transition: clip-path 120ms var(--ease-out);
  }
  .foundry-hold-btn[data-holding='true'] .foundry-hold-fill {
    transition: clip-path 1800ms linear;
  }
}
```

Key exact values:
- Fill layer background: `var(--signal-oxide)` (`#c95c57`), text ink: `var(--ink-primary)` (`#ecece8`), identical label text so button width never changes.
- Hold sweep: `clip-path: inset(0 100% 0 0)` → `clip-path: inset(0 0 0 0)` over `1800ms linear` (triggers `onConfirm` at `1800ms`).
- Early-release snap-back: `clip-path: inset(0 100% 0 0)` over `200ms var(--ease-out)` (`cubic-bezier(0.23, 1, 0.32, 1)`).
- Reduced motion: `.foundry-btn` already suppresses `:active` scale (`transform: none`) in `frontend/src/index.css:187-189`; `.foundry-hold-fill` is intentionally kept OUT of the `0.01ms !important` block so the functional `1800ms linear` progress fill still informs the user when deletion will fire, while snap-back shortens to `120ms var(--ease-out)`.

## Repo conventions to follow

- Existing danger palette tokens in `frontend/src/index.css:57-59`: `--signal-oxide: #c95c57`, `--signal-oxide-tint: #281a19`, `--signal-oxide-rule: #693532`, `--ink-primary: #ecece8`, `--ease-out: cubic-bezier(0.23, 1, 0.32, 1)`.
- `Button` in `frontend/src/components/ui/Primitives.tsx:20-44` already applies `.foundry-btn` and forwards extra `className`, `aria-*`, `title`, pointer, and keyboard props to `<button>`.
- **i18n parity invariant**: `frontend/src/test/frontend.test.tsx:34-45` enforces 100% identical keys and interpolation placeholders across `frontend/src/i18n/locales/en.json` and `frontend/src/i18n/locales/zh-CN.json`. Any new key MUST be added to both files under the exact same path.

## Steps

1. In `frontend/src/index.css`, add `.foundry-hold-btn`, `.foundry-hold-fill`, and `.foundry-hold-btn[data-holding='true'] .foundry-hold-fill` below `.status-dot-running` (around line 146). Inside `@media (prefers-reduced-motion: reduce)` (`frontend/src/index.css:178-190`), append the `.foundry-hold-fill` rules shown in Target. Do NOT add `.foundry-hold-fill` to the `animation: none !important; transition-duration: 0.01ms !important;` selector list.
2. Add the accessible hold hint key to BOTH locale files right after `"removeProvider"`:
   - In `frontend/src/i18n/locales/en.json` (after line 336 `"removeProvider": "Remove connection",`):
     ```json
         "removeProviderHoldHint": "Hold for 1.8s to remove connection",
     ```
   - In `frontend/src/i18n/locales/zh-CN.json` (after line 336 `"removeProvider": "移除连接",`):
     ```json
         "removeProviderHoldHint": "长按 1.8 秒以移除连接",
     ```
3. In `frontend/src/components/Settings/ProvidersTab.tsx`, update line 2 from `import { useState } from 'react';` to `import { useCallback, useEffect, useRef, useState } from 'react';` and add a local `HoldToRemoveButton` helper directly above `export function ProvidersTab` (around line 13):
   ```tsx
   const HOLD_CONFIRM_MS = 1800;

   function HoldToRemoveButton({
     label,
     holdHint,
     disabled,
     onConfirm,
   }: {
     label: string;
     holdHint: string;
     disabled: boolean;
     onConfirm: () => void;
   }) {
     const [holding, setHolding] = useState(false);
     const timerRef = useRef<number | null>(null);

     const cancelHold = useCallback(() => {
       if (timerRef.current !== null) {
         window.clearTimeout(timerRef.current);
         timerRef.current = null;
       }
       setHolding(false);
     }, []);

     const startHold = useCallback(() => {
       if (disabled || timerRef.current !== null) return;
       setHolding(true);
       timerRef.current = window.setTimeout(() => {
         timerRef.current = null;
         setHolding(false);
         onConfirm();
       }, HOLD_CONFIRM_MS);
     }, [disabled, onConfirm]);

     useEffect(() => {
       if (disabled) cancelHold();
     }, [cancelHold, disabled]);

     useEffect(() => cancelHold, [cancelHold]);

     return (
       <Button
         size="sm"
         variant="danger"
         disabled={disabled}
         title={holdHint}
         aria-label={`${label} (${holdHint})`}
         data-holding={holding ? 'true' : 'false'}
         className="foundry-hold-btn relative overflow-hidden"
         onPointerDown={(ev) => {
           if (ev.pointerType === 'mouse' && ev.button !== 0) return;
           startHold();
         }}
         onPointerUp={cancelHold}
         onPointerLeave={cancelHold}
         onPointerCancel={cancelHold}
         onBlur={cancelHold}
         onKeyDown={(ev) => {
           if (ev.key === ' ' || ev.key === 'Enter') {
             ev.preventDefault();
             if (!ev.repeat) {
               startHold();
             }
           }
         }}
         onKeyUp={(ev) => {
           if (ev.key === ' ' || ev.key === 'Enter') {
             ev.preventDefault();
             cancelHold();
           }
         }}
       >
         <span className="relative z-[1]">{label}</span>
         <span
           aria-hidden="true"
           className="foundry-hold-fill pointer-events-none absolute inset-0 z-[2] inline-flex items-center justify-center bg-[#c95c57] font-medium text-[#ecece8]"
         >
           {label}
         </span>
       </Button>
     );
   }
   ```
4. In `frontend/src/components/Settings/ProvidersTab.tsx:170-177`, replace the plain `<Button variant="danger">` with `HoldToRemoveButton`:
   ```tsx
   <HoldToRemoveButton
     label={t('settings.removeProvider')}
     holdHint={t('settings.removeProviderHoldHint')}
     disabled={providers.length <= 1}
     onConfirm={() => removeProvider(pIdx)}
   />
   ```

## Boundaries

- Do NOT modify `Button` in `frontend/src/components/ui/Primitives.tsx`.
- Do NOT modify `CancelRunModal` in `frontend/src/components/Modals/AllModals.tsx` (it already has an explicit confirmation dialog).
- Do NOT change the provider expand/collapse toggle (`ProvidersTab.tsx:143-164`) or card body (`ProvidersTab.tsx:181-392`) — that belongs to Plan 005.
- Do NOT change button label width while holding (both base and overlay layers must render the exact same `label`).
- Do NOT add new dependencies.
- If a step does not match the code you find (drift since commit `0e108ba5`), STOP and report instead of improvising.

## Verification

- **Mechanical**:
  - `pnpm --dir frontend run typecheck` — exits 0 with zero TypeScript errors.
  - `pnpm --dir frontend run test` — exits 0, including the `i18n locale parity` test verifying `en.json` and `zh-CN.json` keys match 100%.
  - `pnpm --dir frontend run build` — exits 0 (writes static assets to `src/modport/ui_static/`).
- **Feel check**: open Settings → Providers (ensure at least 2 providers exist via "Add API connection"), test the "Remove connection" button, and confirm:
  - A quick accidental click does NOT delete the provider; the oxide fill peeks slightly and snaps back cleanly in `200ms`.
  - Holding pointer down (or holding `Space`/`Enter` while focused) smoothly sweeps the `#c95c57` overlay from left to right across the button text over `1800ms linear`, and removes the provider right as the fill completes.
  - Releasing halfway (e.g. at 50%) or dragging the pointer off the button cancels deletion and snaps the fill back from 50% to 0% smoothly (`200ms cubic-bezier(0.23, 1, 0.32, 1)`) without jumping to 100%.
  - Verify the timing feels protective rather than tedious in live Tauri/browser usage (if `1800ms` feels slightly long or short in live testing, note it in review — do not silently deviate from the spec).
  - In DevTools Rendering panel, enable `prefers-reduced-motion: reduce` and confirm button press scaling is disabled while the functional `clip-path` fill still sweeps linearly so keyboard/pointer users can see hold progress, snapping back in `120ms` on release.
- **Done when**: all mechanical checks pass, accidental clicks never remove a provider, hold-to-confirm completes cleanly via mouse/touch/keyboard, early release retargets smoothly, and button width never shifts.
