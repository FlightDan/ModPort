import type { ModelConfig, ModelSelection, ModelSelectionBase, ProviderSpec } from '../api/types';

export interface CatalogModelEntry {
  id: string;
  providerId: string;
  modelId: string;
  efforts: string[];
}

export interface InvalidModelRef {
  target: string;
  scope: 'default' | 'role' | 'stage';
  key: string;
  isFallback: boolean;
  model: string;
  reasoningEffort: string;
  reason: 'missing_model' | 'unsupported_effort' | 'duplicate_fallback';
}

export interface ReconcileSummary {
  modelConfig: ModelConfig;
  changed: boolean;
  migratedRoles: string[];
  clearedFallbacks: number;
  removedStages: string[];
  adjustedEfforts: number;
  replacementModel: string | null;
}

const BARE_BAILIAN_MODELS = new Set(['deepseek-v4-flash-0731', 'deepseek-v4.1-flash']);

export function canonicalizeModelId(model: string): string {
  const cleaned = (model ?? '').trim();
  if (!cleaned) return '';
  if (cleaned.includes('/')) return cleaned;
  if (BARE_BAILIAN_MODELS.has(cleaned)) return `bailian/${cleaned}`;
  return `openai/${cleaned}`;
}

export function buildModelCatalog(providers: ProviderSpec[]): CatalogModelEntry[] {
  return providers.flatMap((p) =>
    p.models.map((m) => ({
      id: `${p.id}/${m.id}`,
      providerId: p.id,
      modelId: m.id,
      efforts: m.reasoning_efforts.length ? m.reasoning_efforts : ['none'],
    })),
  );
}

export function findCatalogEntry(
  catalog: CatalogModelEntry[],
  modelId: string | null | undefined,
): CatalogModelEntry | undefined {
  if (!modelId) return undefined;
  const exact = catalog.find((c) => c.id === modelId);
  if (exact) return exact;
  const canonical = canonicalizeModelId(modelId);
  if (canonical !== modelId) {
    return catalog.find((c) => c.id === canonical);
  }
  return undefined;
}

export function isValidSelectionBase(
  item: ModelSelectionBase | null | undefined,
  catalog: CatalogModelEntry[],
): boolean {
  if (!item) return false;
  const entry = findCatalogEntry(catalog, item.model);
  if (!entry) return false;
  return entry.efforts.includes(item.reasoning_effort);
}

function sameSelectionBase(a: ModelSelectionBase, b: ModelSelectionBase): boolean {
  return (
    canonicalizeModelId(a.model) === canonicalizeModelId(b.model) &&
    a.reasoning_effort === b.reasoning_effort
  );
}

/**
 * Inspect default, all roles, and all stages to surface the active fallback.
 * Prioritizes returning an invalid fallback if any slot holds one so it can never hide
 * behind an unset `default.fallback` (which happens whenever `default` matched the fallback).
 */
export function findActiveFallback(
  modelConfig: ModelConfig,
  catalog: CatalogModelEntry[],
): ModelSelectionBase | null {
  const candidates: ModelSelectionBase[] = [];
  if (modelConfig.default?.fallback) {
    candidates.push(modelConfig.default.fallback);
  }
  for (const sel of Object.values(modelConfig.roles ?? {})) {
    if (sel?.fallback) candidates.push(sel.fallback);
  }
  for (const sel of Object.values(modelConfig.stages ?? {})) {
    if (sel?.fallback) candidates.push(sel.fallback);
  }
  if (candidates.length === 0) return null;
  const invalid = candidates.find((fb) => !isValidSelectionBase(fb, catalog));
  return invalid ?? candidates[0];
}

export function findInvalidModelRefs(
  modelConfig: ModelConfig,
  providers: ProviderSpec[],
): InvalidModelRef[] {
  const catalog = buildModelCatalog(providers);
  const invalid: InvalidModelRef[] = [];

  const checkSelection = (
    scope: 'default' | 'role' | 'stage',
    key: string,
    sel: ModelSelection | undefined,
  ) => {
    if (!sel) return;
    const prefix = scope === 'default' ? 'default' : `${scope === 'role' ? 'roles' : 'stages'}.${key}`;
    const entry = findCatalogEntry(catalog, sel.model);
    if (!entry) {
      invalid.push({
        target: prefix,
        scope,
        key,
        isFallback: false,
        model: sel.model,
        reasoningEffort: sel.reasoning_effort,
        reason: 'missing_model',
      });
    } else if (!entry.efforts.includes(sel.reasoning_effort)) {
      invalid.push({
        target: prefix,
        scope,
        key,
        isFallback: false,
        model: entry.id,
        reasoningEffort: sel.reasoning_effort,
        reason: 'unsupported_effort',
      });
    }

    if (sel.fallback) {
      const fbEntry = findCatalogEntry(catalog, sel.fallback.model);
      if (!fbEntry) {
        invalid.push({
          target: `${prefix}.fallback`,
          scope,
          key,
          isFallback: true,
          model: sel.fallback.model,
          reasoningEffort: sel.fallback.reasoning_effort,
          reason: 'missing_model',
        });
      } else if (!fbEntry.efforts.includes(sel.fallback.reasoning_effort)) {
        invalid.push({
          target: `${prefix}.fallback`,
          scope,
          key,
          isFallback: true,
          model: fbEntry.id,
          reasoningEffort: sel.fallback.reasoning_effort,
          reason: 'unsupported_effort',
        });
      } else if (sameSelectionBase(sel, sel.fallback)) {
        invalid.push({
          target: `${prefix}.fallback`,
          scope,
          key,
          isFallback: true,
          model: fbEntry.id,
          reasoningEffort: sel.fallback.reasoning_effort,
          reason: 'duplicate_fallback',
        });
      }
    }
  };

  checkSelection('default', 'default', modelConfig.default);
  for (const [roleKey, sel] of Object.entries(modelConfig.roles ?? {})) {
    checkSelection('role', roleKey, sel);
  }
  for (const [stageKey, sel] of Object.entries(modelConfig.stages ?? {})) {
    checkSelection('stage', stageKey, sel);
  }
  return invalid;
}

function pickReplacement(
  modelConfig: ModelConfig,
  catalog: CatalogModelEntry[],
): ModelSelectionBase | null {
  if (catalog.length === 0) return null;

  const trySelection = (sel: ModelSelection | undefined): ModelSelectionBase | null => {
    if (!sel) return null;
    const entry = findCatalogEntry(catalog, sel.model);
    if (!entry) return null;
    const effort = entry.efforts.includes(sel.reasoning_effort)
      ? sel.reasoning_effort
      : entry.efforts[0] || 'none';
    return { model: entry.id, reasoning_effort: effort };
  };

  const preferredOrder: Array<ModelSelection | undefined> = [
    modelConfig.default,
    modelConfig.roles?.coder,
    ...Object.values(modelConfig.roles ?? {}),
  ];
  for (const candidate of preferredOrder) {
    const valid = trySelection(candidate);
    if (valid) return valid;
  }
  const first = catalog[0];
  return { model: first.id, reasoning_effort: first.efforts[0] || 'none' };
}

/**
 * Reconciles `modelConfig` against the current `providers` list so every primary
 * selection, fallback, and stage override references a configured model and effort.
 */
export function reconcileModelConfig(
  modelConfig: ModelConfig,
  providers: ProviderSpec[],
): ReconcileSummary {
  const catalog = buildModelCatalog(providers);
  const replacement = pickReplacement(modelConfig, catalog);
  if (!replacement) {
    return {
      modelConfig,
      changed: false,
      migratedRoles: [],
      clearedFallbacks: 0,
      removedStages: [],
      adjustedEfforts: 0,
      replacementModel: null,
    };
  }

  let changed = false;
  const migratedRoles: string[] = [];
  let clearedFallbacks = 0;
  const removedStages: string[] = [];
  let adjustedEfforts = 0;

  const reconcileFallback = (
    primary: ModelSelectionBase,
    fallback: ModelSelectionBase | null | undefined,
  ): ModelSelectionBase | undefined => {
    if (!fallback) return undefined;
    const fbEntry = findCatalogEntry(catalog, fallback.model);
    if (!fbEntry) {
      changed = true;
      clearedFallbacks += 1;
      return undefined;
    }
    const nextModel = fbEntry.id;
    let nextEffort = fallback.reasoning_effort;
    if (!fbEntry.efforts.includes(nextEffort)) {
      nextEffort = fbEntry.efforts[0] || 'none';
      changed = true;
      adjustedEfforts += 1;
    }
    const normalizedFb: ModelSelectionBase = { model: nextModel, reasoning_effort: nextEffort };
    if (sameSelectionBase(primary, normalizedFb)) {
      changed = true;
      clearedFallbacks += 1;
      return undefined;
    }
    if (normalizedFb.model !== fallback.model || normalizedFb.reasoning_effort !== fallback.reasoning_effort) {
      changed = true;
    }
    return normalizedFb;
  };

  const reconcilePrimary = (label: string, sel: ModelSelection): ModelSelection => {
    const entry = findCatalogEntry(catalog, sel.model);
    let nextModel: string;
    let nextEffort: string;
    if (!entry) {
      nextModel = replacement.model;
      const repEntry = findCatalogEntry(catalog, replacement.model);
      nextEffort =
        repEntry && repEntry.efforts.includes(sel.reasoning_effort)
          ? sel.reasoning_effort
          : replacement.reasoning_effort;
      changed = true;
      migratedRoles.push(label);
    } else {
      nextModel = entry.id;
      if (nextModel !== sel.model) {
        changed = true;
      }
      if (entry.efforts.includes(sel.reasoning_effort)) {
        nextEffort = sel.reasoning_effort;
      } else {
        nextEffort = entry.efforts[0] || 'none';
        changed = true;
        adjustedEfforts += 1;
      }
    }
    const nextPrimary: ModelSelectionBase = { model: nextModel, reasoning_effort: nextEffort };
    const nextFallback = reconcileFallback(nextPrimary, sel.fallback);
    return nextFallback ? { ...nextPrimary, fallback: nextFallback } : nextPrimary;
  };

  const nextDefault = reconcilePrimary('default', modelConfig.default);

  const nextRoles: Record<string, ModelSelection> = {};
  for (const [roleKey, sel] of Object.entries(modelConfig.roles ?? {})) {
    nextRoles[roleKey] = reconcilePrimary(roleKey, sel);
  }

  const nextStages: Record<string, ModelSelection> = {};
  for (const [stageKey, sel] of Object.entries(modelConfig.stages ?? {})) {
    const entry = findCatalogEntry(catalog, sel.model);
    if (!entry) {
      changed = true;
      removedStages.push(stageKey);
      continue;
    }
    const nextModel = entry.id;
    let nextEffort = sel.reasoning_effort;
    if (!entry.efforts.includes(nextEffort)) {
      nextEffort = entry.efforts[0] || 'none';
      changed = true;
      adjustedEfforts += 1;
    }
    if (nextModel !== sel.model) {
      changed = true;
    }
    const nextPrimary: ModelSelectionBase = { model: nextModel, reasoning_effort: nextEffort };
    const nextFallback = reconcileFallback(nextPrimary, sel.fallback);
    nextStages[stageKey] = nextFallback ? { ...nextPrimary, fallback: nextFallback } : nextPrimary;
  }

  const nextModelConfig: ModelConfig = changed
    ? {
        ...modelConfig,
        default: nextDefault,
        roles: nextRoles,
        stages: nextStages,
      }
    : modelConfig;

  return {
    modelConfig: nextModelConfig,
    changed,
    migratedRoles,
    clearedFallbacks,
    removedStages,
    adjustedEfforts,
    replacementModel: migratedRoles.length > 0 ? replacement.model : null,
  };
}

/**
 * Rewrites provider or model references when a provider ID or model ID is renamed cleanly.
 */
export function rewriteModelReferences(
  modelConfig: ModelConfig,
  mapper: (modelId: string) => string,
): ModelConfig {
  let changed = false;

  const mapBase = <T extends ModelSelectionBase>(item: T): T => {
    const nextModel = mapper(item.model);
    if (nextModel === item.model) return item;
    changed = true;
    return { ...item, model: nextModel };
  };

  const mapSel = (sel: ModelSelection): ModelSelection => {
    const primary = mapBase(sel);
    if (!sel.fallback) return primary;
    const fb = mapBase(sel.fallback);
    if (primary === sel && fb === sel.fallback) return sel;
    return { ...primary, fallback: fb };
  };

  const nextDefault = mapSel(modelConfig.default);
  const nextRoles: Record<string, ModelSelection> = {};
  for (const [k, v] of Object.entries(modelConfig.roles ?? {})) {
    nextRoles[k] = mapSel(v);
  }
  const nextStages: Record<string, ModelSelection> = {};
  for (const [k, v] of Object.entries(modelConfig.stages ?? {})) {
    nextStages[k] = mapSel(v);
  }

  if (!changed) return modelConfig;
  return {
    ...modelConfig,
    default: nextDefault,
    roles: nextRoles,
    stages: nextStages,
  };
}
