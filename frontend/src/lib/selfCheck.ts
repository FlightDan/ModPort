const STORAGE_PREFIX = 'modport.selfcheck.v1.';

export const DEFAULT_SELF_CHECK_KEYS = [
  'custom_gameplay_semantics',
  'gui_visual_layout_and_interaction',
  'multiplayer_and_edge_case_interactions',
] as const;

export function loadSelfCheckState(runId: string): Record<string, boolean> {
  if (!runId || typeof window === 'undefined') return {};
  try {
    const raw = window.localStorage.getItem(STORAGE_PREFIX + runId);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return {};
    const out: Record<string, boolean> = {};
    for (const [k, v] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof v === 'boolean') out[k] = v;
    }
    return out;
  } catch {
    return {};
  }
}

export function saveSelfCheckState(runId: string, state: Record<string, boolean>): void {
  if (!runId || typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(STORAGE_PREFIX + runId, JSON.stringify(state));
  } catch {
    // Ignore storage quota / private-mode restrictions
  }
}

export function toggleSelfCheckItem(runId: string, itemKey: string): Record<string, boolean> {
  const current = loadSelfCheckState(runId);
  const next = { ...current, [itemKey]: !current[itemKey] };
  saveSelfCheckState(runId, next);
  return next;
}
