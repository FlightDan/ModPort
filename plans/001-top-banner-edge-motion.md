# 001 — Animate TopBanner enter and exit from the top edge without shifting main content

- **Status**: DONE
- **Commit**: 0e108ba5
- **Severity**: HIGH
- **Category**: Missed opportunities
- **Estimated scope**: 3 files (`frontend/src/index.css`, `frontend/src/App.tsx`, `frontend/src/components/Shell/SidebarRail.tsx`), ~75 lines changed

## Problem

`TopBanner` is the only global notification surface in ModPort (used across Workbench, Supervisor, Launchpad, Settings, and all Modals via `notify(...)`). Today it is conditionally rendered as a normal flex child at the top of `<main>`, so every notification teleports into existence in `0ms` and abruptly pushes the entire `<main>` viewport down by ~36px, then snaps it back up on dismiss.

```tsx
/* frontend/src/App.tsx:389-391 — current */
      <main id="main-content" className="flex flex-1 flex-col min-w-0 min-h-0 overflow-hidden">
        <TopBanner banner={banner} onDismiss={() => setBanner(null)} />
```

```tsx
/* frontend/src/components/Shell/SidebarRail.tsx:394-426 — current */
export function TopBanner({
  banner,
  onDismiss,
}: {
  banner: { kind: 'info' | 'success' | 'error' | 'warning'; text: string } | null;
  onDismiss: () => void;
}) {
  if (!banner) return null;
  return (
    <div
      role="status"
      className={cn(
        'flex items-center justify-between gap-3 border-b px-4 py-2 text-[12px] shrink-0',
        banner.kind === 'success' && 'border-[#2e5e54] bg-[#182623] text-[#4ba391]',
        banner.kind === 'error' && 'border-[#693532] bg-[#281a19] text-[#e58d89]',
        banner.kind === 'warning' && 'border-[#624d2b] bg-[#241f15] text-[#c2964f]',
        banner.kind === 'info' && 'border-[#2c2e2c] bg-[#1b1c1b] text-[#ecece8]',
      )}
    >
      <span className="inline-flex items-center gap-2 min-w-0">
        <ShieldCheck className="h-3.5 w-3.5 shrink-0 opacity-80" />
        <span className="break-words">{banner.text}</span>
      </span>
      <button
        type="button"
        onClick={onDismiss}
        className="text-[11px] opacity-75 hover:opacity-100 shrink-0"
      >
        ×
      </button>
    </div>
  );
}
```

## Target

Position `TopBanner` as a top-edge overlay inside `<main className="relative ...">` at `z-[25]` (above page content and `SupervisorView`'s `z-20` popover, strictly below the mobile drawer scrim at `z-30`, mobile drawer at `z-40`, and modals at `z-50`). Keep the banner wrapper mounted and animate via CSS transitions (never `@keyframes`) so rapid notifications and mid-flight dismissals retarget cleanly from their current position:

```css
/* target in frontend/src/index.css */
.foundry-banner {
  opacity: 0;
  transform: translateY(-100%);
  pointer-events: none;
  visibility: hidden;
  transition:
    transform 160ms var(--ease-out),
    opacity 160ms var(--ease-out),
    visibility 0ms linear 160ms;
}

.foundry-banner[data-open='true'] {
  opacity: 1;
  transform: translateY(0);
  pointer-events: auto;
  visibility: visible;
  transition:
    transform 220ms var(--ease-out),
    opacity 180ms var(--ease-out),
    visibility 0ms linear 0ms;
}

.foundry-banner-dismiss {
  opacity: 0.75;
  transition: opacity 140ms ease;
}

@media (hover: hover) and (pointer: fine) {
  .foundry-banner-dismiss:hover {
    opacity: 1;
  }
}

@media (prefers-reduced-motion: reduce) {
  .foundry-banner {
    transform: none;
    transition:
      opacity 140ms var(--ease-out),
      visibility 0ms linear 140ms;
  }
  .foundry-banner[data-open='true'] {
    transform: none;
    transition:
      opacity 140ms var(--ease-out),
      visibility 0ms linear 0ms;
  }
}
```

Where `--ease-out` is already `cubic-bezier(0.23, 1, 0.32, 1)` in `frontend/src/index.css:65`.

## Repo conventions to follow

- Global easing tokens and `.foundry-*` motion classes live in `frontend/src/index.css`; `--ease-out: cubic-bezier(0.23, 1, 0.32, 1);` is already defined at `frontend/src/index.css:65`.
- Reduced-motion overrides are scoped to explicit `.foundry-*` classes at the bottom of `frontend/src/index.css:178-190`. Keep reduced-motion gentler (`opacity` fade, no vertical travel) rather than nuking `.foundry-banner` to `0.01ms`.
- Exemplar of existing token usage: `.foundry-btn` at `frontend/src/index.css:109-114` uses `var(--ease-out)` on `transform` and color properties without `transition: all`.
- Class composition uses `cn(...)` imported from `../ui/Primitives` (already imported in `frontend/src/components/Shell/SidebarRail.tsx:4`).

## Steps

1. In `frontend/src/index.css`, directly below the `.status-dot-running` rule (around line 146), add the `.foundry-banner`, `.foundry-banner[data-open='true']`, `.foundry-banner-dismiss`, and `@media (hover: hover) and (pointer: fine)` rules shown in Target above. Inside the existing `@media (prefers-reduced-motion: reduce)` block (`frontend/src/index.css:178-190`), append the reduced-motion `.foundry-banner` and `.foundry-banner[data-open='true']` overrides shown in Target (do NOT add `.foundry-banner` to the `0.01ms !important` selector list).
2. In `frontend/src/App.tsx:389`, add `relative` to `<main>` so `TopBanner` anchors to the top edge of the main content area without shifting layout:
   ```tsx
   <main id="main-content" className="relative flex flex-1 flex-col min-w-0 min-h-0 overflow-hidden">
   ```
3. In `frontend/src/components/Shell/SidebarRail.tsx`, import `useEffect` and `useState` from `'react'` at the top of the file, and update `TopBanner` (`lines 394-426`) to retain the last banner while closing and clear it on `onTransitionEnd`:
   ```tsx
   export function TopBanner({
     banner,
     onDismiss,
   }: {
     banner: { kind: 'info' | 'success' | 'error' | 'warning'; text: string } | null;
     onDismiss: () => void;
   }) {
     const [retained, setRetained] = useState(banner);

     useEffect(() => {
       if (banner) {
         setRetained(banner);
       }
     }, [banner]);

     const isOpen = Boolean(banner);
     const active = banner ?? retained;

     return (
       <div
         role={active ? 'status' : undefined}
         aria-live="polite"
         aria-hidden={!isOpen}
         data-open={isOpen ? 'true' : 'false'}
         onTransitionEnd={(ev) => {
           if (
             ev.target === ev.currentTarget &&
             !banner &&
             (ev.propertyName === 'transform' || ev.propertyName === 'opacity')
           ) {
             setRetained(null);
           }
         }}
         className={cn(
           'foundry-banner absolute inset-x-0 top-0 z-[25] flex items-center justify-between gap-3 border-b px-4 py-2 text-[12px] shadow-lg',
           active?.kind === 'success' && 'border-[#2e5e54] bg-[#182623] text-[#4ba391]',
           active?.kind === 'error' && 'border-[#693532] bg-[#281a19] text-[#e58d89]',
           active?.kind === 'warning' && 'border-[#624d2b] bg-[#241f15] text-[#c2964f]',
           (!active || active.kind === 'info') && 'border-[#2c2e2c] bg-[#1b1c1b] text-[#ecece8]',
         )}
       >
         <span className="inline-flex items-center gap-2 min-w-0">
           <ShieldCheck className="h-3.5 w-3.5 shrink-0 opacity-80" />
           <span className="break-words">{active?.text ?? ''}</span>
         </span>
         <button
           type="button"
           tabIndex={isOpen ? 0 : -1}
           disabled={!isOpen}
           aria-label="Dismiss notification"
           onClick={onDismiss}
           className="foundry-banner-dismiss shrink-0 px-1 text-[11px]"
         >
           ×
         </button>
       </div>
     );
   }
   ```

## Boundaries

- Do NOT modify `SidebarRail` or `MobileBar` in `frontend/src/components/Shell/SidebarRail.tsx` (lines 1-392).
- Do NOT change how `notify(...)` or `banner` state is triggered in `frontend/src/App.tsx` (only add `relative` on `<main>` at line 389).
- Do NOT add auto-dismiss timers, toast queues, or external libraries (e.g. Sonner).
- Do NOT use `transition: all` or `@keyframes`.
- If a step does not match the code you find (drift since commit `0e108ba5`), STOP and report instead of improvising.

## Verification

- **Mechanical**:
  - `pnpm --dir frontend run typecheck` — exits 0 with zero TypeScript errors.
  - `pnpm --dir frontend run test` — exits 0 with all Vitest suites passing.
  - `pnpm --dir frontend run build` — exits 0 (note: writes static assets to `src/modport/ui_static/`).
- **Feel check**: run the UI (`pnpm --dir frontend run dev` or desktop preview), trigger notifications (e.g. Settings → Discard / Save, or Copy URL in EnvironmentTab), and confirm:
  - The banner slides smoothly down from the top edge (`translateY(-100%)` → `0`) while the Workbench/Settings header below stays completely stationary (zero vertical layout jump).
  - Clicking `×` sends the banner smoothly back up into the top edge (same edge as entry).
  - Clicking `×` and immediately re-triggering a notification mid-exit smoothly reverses direction from the current position without restarting from `-100%`.
  - On narrow (`<768px`) viewports, opening the mobile sidebar drawer (`z-40`) and its scrim (`z-30`) paints cleanly above an open `TopBanner` (`z-[25]`).
  - In DevTools Animations panel at `10%` playback speed, confirm enter is `220ms` transform / `180ms` opacity with `cubic-bezier(0.23, 1, 0.32, 1)` and exit is `160ms`.
  - In DevTools Rendering panel, enable `prefers-reduced-motion: reduce` and confirm the banner fades in/out over `140ms` in place with zero vertical movement.
- **Done when**: all mechanical checks pass, zero `<main>` layout shift occurs on notification enter/exit, exit uses the same top edge, and reduced-motion preserves gentle opacity feedback.
