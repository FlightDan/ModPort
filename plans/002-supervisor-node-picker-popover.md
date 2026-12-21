# 002 — Anchor and animate SupervisorView attach-node popover from its trigger

- **Status**: DONE
- **Commit**: 0e108ba5
- **Severity**: MEDIUM
- **Category**: Physicality & origin
- **Estimated scope**: 2 files (`frontend/src/index.css`, `frontend/src/components/Supervisor/SupervisorView.tsx`), ~55 lines changed

## Problem

In `SupervisorView`, clicking "+ Reference workbench node" (`+ 引用操作台节点`) conditionally mounts an upward-positioned floating menu (`left-0 bottom-full mb-1.5 z-20`) with zero animation and no spatial connection to its trigger button. It teleports over the chat thread on open and vanishes abruptly on close, and its menu item hover highlight is ungated on touch devices.

```tsx
/* frontend/src/components/Supervisor/SupervisorView.tsx:249-298 — current */
              <div className="flex flex-wrap items-center gap-2 relative">
                <button
                  type="button"
                  onClick={() => setPickerOpen((v) => !v)}
                  className="foundry-btn rounded-[4px] border border-[#2c2e2c] bg-[#161716] px-2.5 py-1 text-[11.5px] text-[#a3a7a2] hover:border-[#3d403d] hover:text-[#ecece8]"
                >
                  {t('supervisor.attachNode')}
                </button>

                {attachedTask && (
                  <span className="inline-flex items-center gap-1.5 rounded-[4px] border border-[#2e5e54] bg-[#182623] px-2.5 py-1 text-[11.5px] text-[#4ba391]">
                    <span className="truncate max-w-[260px]">{attachedTask.label}</span>
                    <button
                      type="button"
                      aria-label={t('supervisor.removeAttachment')}
                      onClick={() => onChangeAttachedNodeId(null)}
                      className="hover:text-[#ecece8]"
                    >
                      <X className="h-3 w-3" />
                    </button>
                  </span>
                )}

                {pickerOpen && (
                  <div className="absolute left-0 bottom-full mb-1.5 z-20 w-72 max-h-56 overflow-y-auto rounded-[6px] border border-[#3d403d] bg-[#1b1c1b] p-1 shadow-xl">
                    {tasks.length === 0 ? (
                      <div className="p-2 text-[11.5px] text-[#747873]">
                        {t('supervisor.noNodesToAttach')}
                      </div>
                    ) : (
                      tasks.map((tk) => (
                        <button
                          key={tk.id}
                          type="button"
                          onClick={() => {
                            onChangeAttachedNodeId(tk.id);
                            setPickerOpen(false);
                          }}
                          className="flex w-full items-center justify-between gap-2 rounded-[4px] px-2.5 py-1.5 text-left text-[12px] text-[#ecece8] hover:bg-[#272927]"
                        >
                          <span className="truncate">{tk.label}</span>
                          <span className="font-mono text-[10.5px] text-[#747873] shrink-0">
                            {tk.stageId}
                          </span>
                        </button>
                      ))
                    )}
                  </div>
                )}
              </div>
```

## Target

Keep the popover container mounted and transition it from `transform-origin: bottom left` (anchored directly to the trigger button beneath it) starting from `scale(0.96)` + `translateY(4px)` + `opacity: 0` (never `scale(0)`), using CSS transitions so rapid toggles retarget mid-flight:

```css
/* target in frontend/src/index.css */
.foundry-popover-up {
  transform-origin: bottom left;
  opacity: 0;
  transform: translateY(4px) scale(0.96);
  pointer-events: none;
  visibility: hidden;
  transition:
    transform 120ms var(--ease-out),
    opacity 120ms var(--ease-out),
    visibility 0ms linear 120ms;
}

.foundry-popover-up[data-open='true'] {
  opacity: 1;
  transform: translateY(0) scale(1);
  pointer-events: auto;
  visibility: visible;
  transition:
    transform 160ms var(--ease-out),
    opacity 140ms var(--ease-out),
    visibility 0ms linear 0ms;
}

.foundry-popover-item {
  transition: background-color 120ms ease;
}

@media (hover: hover) and (pointer: fine) {
  .foundry-popover-item:hover {
    background-color: var(--bg-hover);
  }
}

@media (prefers-reduced-motion: reduce) {
  .foundry-popover-up {
    transform: none;
    transition:
      opacity 120ms var(--ease-out),
      visibility 0ms linear 120ms;
  }
  .foundry-popover-up[data-open='true'] {
    transform: none;
    transition:
      opacity 120ms var(--ease-out),
      visibility 0ms linear 0ms;
  }
}
```

Where `--ease-out` is `cubic-bezier(0.23, 1, 0.32, 1)` (`frontend/src/index.css:65`) and `--bg-hover` is `#272927` (`frontend/src/index.css:42`).

## Repo conventions to follow

- Easing and surface tokens live in `:root` in `frontend/src/index.css:36-69` (`--ease-out: cubic-bezier(0.23, 1, 0.32, 1)`, `--bg-hover: #272927`).
- Modal entrance exemplar in `frontend/src/index.css:128-137` scales from `0.96` to `1` (never `0`). Popovers differ from modals: they scale from their trigger edge (`transform-origin: bottom left`), use CSS transitions instead of `@keyframes` for interruptibility, and stay within the 125–200ms small-popover budget (`160ms` enter / `120ms` exit).
- Reduced-motion rules live in `@media (prefers-reduced-motion: reduce)` at `frontend/src/index.css:178-190`. Keep reduced-motion gentler (`opacity` fade, no scale/translate) rather than `0.01ms`.

## Steps

1. In `frontend/src/index.css`, add `.foundry-popover-up`, `.foundry-popover-up[data-open='true']`, `.foundry-popover-item`, and its `@media (hover: hover) and (pointer: fine)` hover rule below `.status-dot-running` (around line 146). Inside the existing `@media (prefers-reduced-motion: reduce)` block (`frontend/src/index.css:178-190`), append the reduced-motion `.foundry-popover-up` and `.foundry-popover-up[data-open='true']` rules shown in Target (do NOT add `.foundry-popover-up` to the `0.01ms !important` list).
2. In `frontend/src/components/Supervisor/SupervisorView.tsx:250-256`, add `aria-expanded={pickerOpen}` and `aria-haspopup="listbox"` to the trigger button:
   ```tsx
   <button
     type="button"
     aria-expanded={pickerOpen}
     aria-haspopup="listbox"
     onClick={() => setPickerOpen((v) => !v)}
     className="foundry-btn rounded-[4px] border border-[#2c2e2c] bg-[#161716] px-2.5 py-1 text-[11.5px] text-[#a3a7a2] hover:border-[#3d403d] hover:text-[#ecece8]"
   >
     {t('supervisor.attachNode')}
   </button>
   ```
3. In `frontend/src/components/Supervisor/SupervisorView.tsx:272-297`, replace the conditional `{pickerOpen && (...)}` block with the always-mounted `.foundry-popover-up` container and update option buttons to use `.foundry-popover-item` and `tabIndex={pickerOpen ? 0 : -1}` so closed items are unreachable by keyboard focus:
   ```tsx
   <div
     role="listbox"
     aria-hidden={!pickerOpen}
     data-open={pickerOpen ? 'true' : 'false'}
     className="foundry-popover-up absolute left-0 bottom-full mb-1.5 z-20 w-72 max-h-56 overflow-y-auto rounded-[6px] border border-[#3d403d] bg-[#1b1c1b] p-1 shadow-xl"
   >
     {tasks.length === 0 ? (
       <div className="p-2 text-[11.5px] text-[#747873]">
         {t('supervisor.noNodesToAttach')}
       </div>
     ) : (
       tasks.map((tk) => (
         <button
           key={tk.id}
           type="button"
           role="option"
           aria-selected={attachedNodeId === tk.id}
           tabIndex={pickerOpen ? 0 : -1}
           onClick={() => {
             onChangeAttachedNodeId(tk.id);
             setPickerOpen(false);
           }}
           className="foundry-popover-item flex w-full items-center justify-between gap-2 rounded-[4px] px-2.5 py-1.5 text-left text-[12px] text-[#ecece8]"
         >
           <span className="truncate">{tk.label}</span>
           <span className="font-mono text-[10.5px] text-[#747873] shrink-0">
             {tk.stageId}
           </span>
         </button>
       ))
     )}
   </div>
   ```

## Boundaries

- Do NOT animate message thread items (`SupervisorView.tsx:150-234`) or `Cmd/Ctrl+Enter` sending (`SupervisorView.tsx:82-87`) — keyboard-initiated actions must remain instantaneous.
- Do NOT animate the `attachedTask` chip (`SupervisorView.tsx:258-270`).
- Do NOT install Radix Popover or any new dependencies.
- Do NOT use `transition: all` or `@keyframes`.
- If a step does not match the code you find (drift since commit `0e108ba5`), STOP and report instead of improvising.

## Verification

- **Mechanical**:
  - `pnpm --dir frontend run typecheck` — exits 0 with zero TypeScript errors.
  - `pnpm --dir frontend run test` — exits 0 with all Vitest suites passing.
  - `pnpm --dir frontend run build` — exits 0 (writes static assets to `src/modport/ui_static/`).
- **Feel check**: open SupervisorView on a run with tasks, click "+ Reference workbench node" (`+ 引用操作台节点`), and confirm:
  - The popover grows smoothly upward from its bottom-left corner right above the trigger button — NOT from center and never from `scale(0)`.
  - Rapidly clicking the trigger button mid-open smoothly reverses and retargets without restarting from zero or flickering.
  - Clicking an option closes the popover cleanly in `120ms`; pressing `Tab` while closed never focuses hidden options.
  - In DevTools Animations panel at `10%` playback speed, confirm `transform-origin` is `0% 100%` (`bottom left`), enter is `160ms` transform / `140ms` opacity with `cubic-bezier(0.23, 1, 0.32, 1)`, and exit is `120ms`.
  - In DevTools Rendering panel, toggle `prefers-reduced-motion: reduce` and confirm the popover fades smoothly over `120ms` with zero scale or vertical shift.
  - Emulate a touch device in DevTools and confirm tapping items does not leave sticky hover highlights.
- **Done when**: all mechanical checks pass, popover scales from `bottom left` with interruptible CSS transitions within 160ms/120ms, hover is media-query gated, and reduced-motion retains opacity feedback.
