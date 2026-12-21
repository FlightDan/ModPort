# 006 — Synchronize SidebarRail mobile backdrop scrim with drawer slide transition

- **Status**: DONE
- **Commit**: 0e108ba5
- **Severity**: MEDIUM
- **Category**: Missed opportunities
- **Estimated scope**: 2 files (`frontend/src/index.css`, `frontend/src/components/Shell/SidebarRail.tsx`), ~40 lines changed

## Problem

On mobile and narrow viewports (`<768px`, such as Remote Web Monitor on phones), `SidebarRail`'s `<aside>` drawer already slides in and out over `200ms` (`transition-transform duration-200`, using Tailwind's weak default easing), while its backdrop scrim `{mobileOpen && (<div ... />)}` mounts and unmounts instantaneously in `0ms`. This produces a visibly torn transition where the dark backdrop flashes on/off while the drawer is still sliding.

```tsx
/* frontend/src/components/Shell/SidebarRail.tsx:63-79 — current */
  return (
    <>
      {mobileOpen && (
        <div
          className="fixed inset-0 z-30 bg-black/60 md:hidden"
          onClick={onCloseMobile}
          aria-hidden="true"
        />
      )}
      <aside
        aria-label={t('app.navAria')}
        className={cn(
          'fixed inset-y-0 left-0 z-40 flex w-[224px] flex-col justify-between border-r border-[#2c2e2c] bg-[#131413] transition-transform duration-200 md:static md:translate-x-0 shrink-0',
          mobileOpen ? 'translate-x-0' : '-translate-x-full',
        )}
      >
```

## Target

Add the `--ease-drawer` curve token to `:root` in `frontend/src/index.css`, keep the mobile backdrop scrim mounted (with `opacity: 0; pointer-events: none; visibility: hidden` when closed), and synchronize both the scrim fade and the `<aside>` slide to `200ms var(--ease-drawer)` (`cubic-bezier(0.32, 0.72, 0, 1)`):

```css
/* target in frontend/src/index.css (:root) */
  --ease-out: cubic-bezier(0.23, 1, 0.32, 1);
  --ease-drawer: cubic-bezier(0.32, 0.72, 0, 1);
```

```css
/* target in frontend/src/index.css */
.foundry-drawer-scrim {
  opacity: 0;
  pointer-events: none;
  visibility: hidden;
  transition:
    opacity 200ms var(--ease-drawer),
    visibility 0ms linear 200ms;
}

.foundry-drawer-scrim[data-open='true'] {
  opacity: 1;
  pointer-events: auto;
  visibility: visible;
  transition:
    opacity 200ms var(--ease-drawer),
    visibility 0ms linear 0ms;
}

.foundry-drawer-panel {
  transition:
    translate 200ms var(--ease-drawer),
    transform 200ms var(--ease-drawer);
}

@media (prefers-reduced-motion: reduce) {
  .foundry-drawer-scrim {
    transition:
      opacity 120ms var(--ease-out),
      visibility 0ms linear 120ms;
  }
  .foundry-drawer-scrim[data-open='true'] {
    transition:
      opacity 120ms var(--ease-out),
      visibility 0ms linear 0ms;
  }
  .foundry-drawer-panel {
    transition-duration: 0.01ms;
  }
}
```

## Repo conventions to follow

- Global easing tokens live in `:root` at `frontend/src/index.css:65` (`--ease-out: cubic-bezier(0.23, 1, 0.32, 1);`). Add `--ease-drawer` directly beneath `--ease-out` rather than hardcoding a `cubic-bezier(...)` inline in JSX.
- Reduced-motion rules live at `frontend/src/index.css:178-190`. Keep reduced-motion gentler (`opacity` `120ms var(--ease-out)` on `.foundry-drawer-scrim`, drop lateral slide on `.foundry-drawer-panel`) rather than zeroing the scrim.
- Exemplar of `.foundry-*` class composition alongside Tailwind utilities: `Button` in `frontend/src/components/ui/Primitives.tsx:26-27` and `FoundryModal` in `frontend/src/components/ui/Primitives.tsx:186-190`.

## Steps

1. In `frontend/src/index.css:65`, add `--ease-drawer: cubic-bezier(0.32, 0.72, 0, 1);` directly below `--ease-out: cubic-bezier(0.23, 1, 0.32, 1);`.
2. In `frontend/src/index.css`, add `.foundry-drawer-scrim`, `.foundry-drawer-scrim[data-open='true']`, and `.foundry-drawer-panel` below `.status-dot-running` (around line 146). Inside `@media (prefers-reduced-motion: reduce)` (`frontend/src/index.css:178-190`), append the reduced-motion overrides for `.foundry-drawer-scrim`, `.foundry-drawer-scrim[data-open='true']`, and `.foundry-drawer-panel` shown in Target (do NOT add `.foundry-drawer-scrim` to the `0.01ms !important` list).
3. In `frontend/src/components/Shell/SidebarRail.tsx:65-78`, replace the conditional scrim mount with the always-mounted `.foundry-drawer-scrim` element and swap `transition-transform duration-200` on `<aside>` for `foundry-drawer-panel`:
   ```tsx
      <div
        data-open={mobileOpen ? 'true' : 'false'}
        className="foundry-drawer-scrim fixed inset-0 z-30 bg-black/60 md:hidden"
        onClick={onCloseMobile}
        aria-hidden="true"
      />
      <aside
        aria-label={t('app.navAria')}
        className={cn(
          'foundry-drawer-panel fixed inset-y-0 left-0 z-40 flex w-[224px] flex-col justify-between border-r border-[#2c2e2c] bg-[#131413] md:static md:translate-x-0 shrink-0',
          mobileOpen ? 'translate-x-0' : '-translate-x-full',
        )}
      >
   ```

## Boundaries

- Do NOT modify `TopBanner` (`SidebarRail.tsx:394-426`) — that belongs to Plan 001.
- Do NOT animate sidebar run-item selection or nested Workbench/Supervisor sub-items (`SidebarRail.tsx:145-235`) — core navigation must remain instant.
- Do NOT change desktop (`md:` / `>=768px`) layout or visibility of `<aside>` (`md:static md:translate-x-0` must remain intact, and scrim stays `md:hidden`).
- Do NOT add swipe-to-dismiss gestures or new dependencies.
- If a step does not match the code you find (drift since commit `0e108ba5`), STOP and report instead of improvising.

## Verification

- **Mechanical**:
  - `pnpm --dir frontend run typecheck` — exits 0 with zero TypeScript errors.
  - `pnpm --dir frontend run test` — exits 0 with all Vitest suites passing.
  - `pnpm --dir frontend run build` — exits 0 (writes static assets to `src/modport/ui_static/`).
- **Feel check**: open the UI in DevTools responsive viewport at `390×844` (`<768px`), tap the hamburger button in `MobileBar` and the backdrop scrim, and confirm:
  - The dark scrim fades in and out in lockstep with the `200ms` drawer slide — no `0ms` black flash on open or sudden cut on close.
  - Tapping the scrim mid-open reverses both the drawer and the scrim smoothly from their current progress without jumping.
  - When closed, clicking anywhere on the main page works normally (`pointer-events: none` on `.foundry-drawer-scrim`), and at desktop width (`>=768px`) the scrim stays hidden (`md:hidden`) and the rail stays docked.
  - In DevTools Animations panel at `10%` playback speed, confirm both `.foundry-drawer-scrim` (`opacity`) and `.foundry-drawer-panel` (`transform`) run for `200ms` with `cubic-bezier(0.32, 0.72, 0, 1)`.
  - In DevTools Rendering panel, toggle `prefers-reduced-motion: reduce` and confirm the drawer appears/dismisses without sliding while the scrim still gently fades over `120ms`.
- **Done when**: all mechanical checks pass, mobile scrim and drawer track each other smoothly and interruptibly at `200ms var(--ease-drawer)`, closed scrim never intercepts clicks, and reduced-motion drops slide movement while retaining opacity feedback.
