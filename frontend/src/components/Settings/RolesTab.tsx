import { AlertCircle } from 'lucide-react';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { ModelConfig, ModelSelection, ProviderSpec } from '../../api/types';
import {
  buildModelCatalog,
  canonicalizeModelId,
  findActiveFallback,
  findCatalogEntry,
  findInvalidModelRefs,
  isValidSelectionBase,
  reconcileModelConfig,
} from '../../lib/modelSettings';
import { Button, Select, cn } from '../ui/Primitives';

export function RolesTab({
  providers,
  modelConfig,
  onChangeModelConfig,
  onOpenStageOverrides,
}: {
  providers: ProviderSpec[];
  modelConfig: ModelConfig;
  onChangeModelConfig: (next: ModelConfig) => void;
  onOpenStageOverrides: () => void;
}) {
  const { t } = useTranslation();
  const [defaultExpanded, setDefaultExpanded] = useState(false);

  const catalog = buildModelCatalog(providers);
  const invalidRefs = findInvalidModelRefs(modelConfig, providers);
  const hasInvalidStages = invalidRefs.some((ref) => ref.scope === 'stage');
  const currentFallback = findActiveFallback(modelConfig, catalog);
  const validGlobalFallback =
    currentFallback && isValidSelectionBase(currentFallback, catalog) ? currentFallback : null;

  function roleSelection(roleKey: string): ModelSelection {
    if (roleKey === 'default') return modelConfig.default;
    const explicit = modelConfig.roles?.[roleKey];
    if (explicit) return explicit;
    if (roleKey === 'subagent') return modelConfig.roles?.coder ?? modelConfig.default;
    if (roleKey === 'contract_review' || roleKey === 'supervisor') {
      return modelConfig.roles?.planner ?? modelConfig.default;
    }
    return modelConfig.default;
  }

  function buildUpdatedSelection(roleKey: string, modelId: string, effort?: string): ModelSelection {
    const entry = findCatalogEntry(catalog, modelId);
    const resolvedModel = entry ? entry.id : modelId;
    const allowed = entry?.efforts ?? ['none'];
    const prev = roleSelection(roleKey);
    const desiredEffort = effort ?? prev.reasoning_effort;
    const nextEffort =
      desiredEffort && allowed.includes(desiredEffort) ? desiredEffort : allowed[0] || 'none';
    const prevFallback =
      prev.fallback && isValidSelectionBase(prev.fallback, catalog) ? prev.fallback : null;
    const candidateFallback = prevFallback ?? validGlobalFallback;
    const keepFallback =
      candidateFallback &&
      !(
        canonicalizeModelId(candidateFallback.model) === canonicalizeModelId(resolvedModel) &&
        candidateFallback.reasoning_effort === nextEffort
      );
    return {
      model: resolvedModel,
      reasoning_effort: nextEffort,
      ...(keepFallback ? { fallback: candidateFallback } : {}),
    };
  }

  const coderSel = roleSelection('coder');
  const defaultMatchesCoder =
    canonicalizeModelId(modelConfig.default.model) === canonicalizeModelId(coderSel.model) &&
    modelConfig.default.reasoning_effort === coderSel.reasoning_effort;
  const isDefaultInheriting =
    !defaultExpanded &&
    defaultMatchesCoder &&
    isValidSelectionBase(modelConfig.default, catalog);
  const stageOverrideCount = Object.keys(modelConfig.stages ?? {}).length;

  function updateRole(roleKey: string, modelId: string, effort?: string) {
    const nextSel = buildUpdatedSelection(roleKey, modelId, effort);
    if (roleKey === 'default') {
      setDefaultExpanded(true);
      const nextRoles = modelConfig.roles?.coder
        ? modelConfig.roles
        : { ...(modelConfig.roles ?? {}), coder: modelConfig.default };
      onChangeModelConfig({ ...modelConfig, default: nextSel, roles: nextRoles });
    } else if (roleKey === 'coder' && isDefaultInheriting) {
      onChangeModelConfig({
        ...modelConfig,
        default: nextSel,
        roles: { ...(modelConfig.roles ?? {}), coder: nextSel },
      });
    } else {
      onChangeModelConfig({
        ...modelConfig,
        roles: { ...(modelConfig.roles ?? {}), [roleKey]: nextSel },
      });
    }
  }

  function inheritRole(
    roleKey: 'subagent' | 'default' | 'contract_review' | 'supervisor',
    syncFrom: 'coder' | 'planner',
  ) {
    if (roleKey === 'default') {
      const sourceSel = roleSelection(syncFrom);
      const nextSel = buildUpdatedSelection('default', sourceSel.model, sourceSel.reasoning_effort);
      setDefaultExpanded(false);
      if (
        modelConfig.default.model !== nextSel.model ||
        modelConfig.default.reasoning_effort !== nextSel.reasoning_effort ||
        modelConfig.default.fallback?.model !== nextSel.fallback?.model ||
        modelConfig.default.fallback?.reasoning_effort !== nextSel.fallback?.reasoning_effort
      ) {
        onChangeModelConfig({ ...modelConfig, default: nextSel });
      }
      return;
    }
    const nextRoles = { ...(modelConfig.roles ?? {}) };
    delete nextRoles[roleKey];
    onChangeModelConfig({ ...modelConfig, roles: nextRoles });
  }

  function overrideRole(
    roleKey: 'subagent' | 'default' | 'contract_review' | 'supervisor',
    syncFrom: 'coder' | 'planner',
  ) {
    if (roleKey === 'default') {
      setDefaultExpanded(true);
      return;
    }
    const sourceSel = roleSelection(syncFrom);
    updateRole(roleKey, sourceSel.model, sourceSel.reasoning_effort);
  }

  function applyGlobalFallback(modelId: string, effort?: string) {
    const entry = modelId ? findCatalogEntry(catalog, modelId) : undefined;
    const resolvedModel = entry ? entry.id : modelId;
    const allowed = entry?.efforts ?? ['none'];
    const desiredEffort = effort ?? currentFallback?.reasoning_effort;
    const fb = resolvedModel
      ? {
          model: resolvedModel,
          reasoning_effort:
            desiredEffort && allowed.includes(desiredEffort) ? desiredEffort : allowed[0] || 'none',
        }
      : null;

    const patchSel = (sel: ModelSelection): ModelSelection => {
      if (
        !fb ||
        (canonicalizeModelId(sel.model) === canonicalizeModelId(fb.model) &&
          sel.reasoning_effort === fb.reasoning_effort)
      ) {
        return { model: sel.model, reasoning_effort: sel.reasoning_effort };
      }
      return { model: sel.model, reasoning_effort: sel.reasoning_effort, fallback: fb };
    };

    const nextRoles: Record<string, ModelSelection> = {};
    for (const [k, v] of Object.entries(modelConfig.roles ?? {})) {
      nextRoles[k] = patchSel(v);
    }
    const nextStages: Record<string, ModelSelection> = {};
    for (const [k, v] of Object.entries(modelConfig.stages ?? {})) {
      nextStages[k] = patchSel(v);
    }
    onChangeModelConfig({
      ...modelConfig,
      default: patchSel(modelConfig.default),
      roles: nextRoles,
      stages: nextStages,
    });
  }

  function renderModelAndEffortSelects(roleKey: string, sel: ModelSelection) {
    const matchedEntry = findCatalogEntry(catalog, sel.model);
    const isModelMissing = !matchedEntry;
    const modelValue = matchedEntry ? matchedEntry.id : sel.model;
    const efforts = matchedEntry ? matchedEntry.efforts : [];
    const isEffortInvalid = !efforts.includes(sel.reasoning_effort);
    const invalidCls = 'border-oxide-rule bg-oxide-tint text-oxide-text';

    return (
      <>
        <Select
          value={modelValue}
          onChange={(e) => updateRole(roleKey, e.target.value)}
          className={cn('font-mono', isModelMissing && invalidCls)}
        >
          {isModelMissing && (
            <option value={sel.model}>
              {t('settings.modelUnavailableOption', { model: sel.model })}
            </option>
          )}
          {catalog.map((c) => (
            <option key={c.id} value={c.id}>
              {c.id}
            </option>
          ))}
        </Select>
        <Select
          disabled={isModelMissing}
          value={sel.reasoning_effort}
          onChange={(e) => updateRole(roleKey, modelValue, e.target.value)}
          className={cn('font-mono', isEffortInvalid && invalidCls)}
        >
          {isEffortInvalid && (
            <option value={sel.reasoning_effort}>
              {t('settings.effortUnavailableOption', { effort: sel.reasoning_effort })}
            </option>
          )}
          {efforts.map((ef) => (
            <option key={ef} value={ef}>
              {ef}
            </option>
          ))}
        </Select>
      </>
    );
  }

  function renderRoleRow(roleKey: 'planner' | 'coder' | 'summary') {
    const sel = roleSelection(roleKey);
    return (
      <div
        key={roleKey}
        data-role={roleKey}
        className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_240px_140px] items-center gap-3 py-3.5"
      >
        <div className="min-w-0">
          <div className="text-[13px] font-semibold text-ink-primary">
            {t(`settings.roles.${roleKey}`)}
          </div>
          <div className="mt-0.5 text-[11.5px] text-ink-muted">
            {t(`settings.roles.${roleKey}Desc`)}
          </div>
        </div>
        {renderModelAndEffortSelects(roleKey, sel)}
      </div>
    );
  }

  function renderInheritableRoleRow(
    roleKey: 'subagent' | 'default' | 'contract_review' | 'supervisor',
    syncFrom: 'coder' | 'planner',
  ) {
    const sourceSel = roleSelection(syncFrom);
    const isInheriting =
      roleKey === 'default' ? isDefaultInheriting : !modelConfig.roles?.[roleKey];

    if (isInheriting) {
      return (
        <div
          key={roleKey}
          data-role={roleKey}
          className="py-3.5 flex flex-wrap items-center justify-between gap-3"
        >
          <div className="min-w-0">
            <div className="text-[13px] font-semibold text-ink-primary">
              {t(`settings.roles.${roleKey}`)}
            </div>
            <div className="mt-0.5 text-[11.5px] text-ink-muted">
              {t(`settings.roles.${roleKey}Desc`)}
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <span className="font-mono text-[11.5px] text-ink-muted">
              {t(syncFrom === 'coder' ? 'settings.inheritingCoder' : 'settings.inheritingPlanner', {
                model: sourceSel.model,
                effort: sourceSel.reasoning_effort,
              })}
            </span>
            <Button size="sm" onClick={() => overrideRole(roleKey, syncFrom)}>
              {t('settings.overrideModel')}
            </Button>
          </div>
        </div>
      );
    }

    return (
      <div
        key={roleKey}
        data-role={roleKey}
        className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_240px_140px] items-center gap-3 py-3.5"
      >
        <div className="min-w-0 flex items-center justify-between gap-3">
          <div className="min-w-0 flex-1">
            <div className="text-[13px] font-semibold text-ink-primary">
              {t(`settings.roles.${roleKey}`)}
            </div>
            <div className="mt-0.5 text-[11.5px] text-ink-muted">
              {t(`settings.roles.${roleKey}Desc`)}
            </div>
          </div>
          <Button
            size="sm"
            className="shrink-0"
            disabled={roleKey === 'default' && !isValidSelectionBase(sourceSel, catalog)}
            onClick={() => inheritRole(roleKey, syncFrom)}
          >
            {t(syncFrom === 'coder' ? 'settings.sameAsCoder' : 'settings.sameAsPlanner')}
          </Button>
        </div>
        {renderModelAndEffortSelects(roleKey, roleSelection(roleKey))}
      </div>
    );
  }

  const fbEntry = currentFallback ? findCatalogEntry(catalog, currentFallback.model) : undefined;
  const isFbModelMissing = Boolean(currentFallback && !fbEntry);
  const fbModelValue = fbEntry ? fbEntry.id : (currentFallback?.model ?? '');
  const fbEfforts = fbEntry ? fbEntry.efforts : [];
  const isFbEffortInvalid = Boolean(
    currentFallback && !fbEfforts.includes(currentFallback.reasoning_effort),
  );
  const invalidSelectCls = 'border-oxide-rule bg-oxide-tint text-oxide-text';

  return (
    <div className="flex flex-col gap-4">
      {invalidRefs.length > 0 && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 rounded-[6px] border border-oxide-rule bg-oxide-tint px-4 py-3 text-[12px] text-oxide-text"
        >
          <div className="flex items-center gap-2 min-w-0">
            <AlertCircle className="h-4 w-4 shrink-0" />
            <span>{t('settings.invalidRefsNotice', { count: invalidRefs.length })}</span>
          </div>
          <Button
            size="sm"
            variant="danger"
            disabled={catalog.length === 0}
            onClick={() => {
              const summary = reconcileModelConfig(modelConfig, providers);
              if (summary.changed) {
                onChangeModelConfig(summary.modelConfig);
              }
            }}
          >
            {t('settings.autoFixInvalidRefs')}
          </Button>
        </div>
      )}
      {/* Group 1: Planning & Architecture */}
      <section className="rounded-[6px] border border-rule bg-bench px-5 py-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2 border-b border-rule pb-3">
          <h3 className="text-[13.5px] font-semibold text-ink-primary">
            {t('settings.roleGroups.planning')}
          </h3>
          <span className="text-[11.5px] text-ink-muted">{t('settings.roleGroups.planningDesc')}</span>
        </div>
        <div className="divide-y divide-rule/60">{renderRoleRow('planner')}</div>
      </section>

      {/* Group 2: Coding & Parallel Execution */}
      <section className="rounded-[6px] border border-rule bg-bench px-5 py-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2 border-b border-rule pb-3">
          <h3 className="text-[13.5px] font-semibold text-ink-primary">
            {t('settings.roleGroups.coding')}
          </h3>
          <span className="text-[11.5px] text-ink-muted">{t('settings.roleGroups.codingDesc')}</span>
        </div>
        <div className="divide-y divide-rule/60">
          {renderRoleRow('coder')}
          {renderInheritableRoleRow('subagent', 'coder')}
          {renderInheritableRoleRow('default', 'coder')}
        </div>
      </section>

      {/* Group 3: Review, Supervision & Summary */}
      <section className="rounded-[6px] border border-rule bg-bench px-5 py-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2 border-b border-rule pb-3">
          <h3 className="text-[13.5px] font-semibold text-ink-primary">
            {t('settings.roleGroups.review')}
          </h3>
          <span className="text-[11.5px] text-ink-muted">{t('settings.roleGroups.reviewDesc')}</span>
        </div>
        <div className="divide-y divide-rule/60">
          {renderInheritableRoleRow('contract_review', 'planner')}
          {renderInheritableRoleRow('supervisor', 'planner')}
          {renderRoleRow('summary')}
        </div>
      </section>

      {/* Global Fallback & Per-stage Overrides */}
      <section className="rounded-[6px] border border-rule bg-bench px-5 py-4 flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-[13.5px] font-semibold text-ink-primary">
              {t('settings.fallbackTitle')}
            </h3>
            <p className="mt-0.5 text-[11.5px] text-ink-muted">{t('settings.fallbackDesc')}</p>
          </div>
          <Button
            size="sm"
            variant={hasInvalidStages ? 'danger' : 'default'}
            onClick={onOpenStageOverrides}
          >
            {t('settings.stageOverrides', { count: stageOverrideCount })}
          </Button>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-[minmax(0,1fr)_160px] gap-2">
          <Select
            value={fbModelValue}
            onChange={(e) => applyGlobalFallback(e.target.value)}
            className={cn('font-mono', isFbModelMissing && invalidSelectCls)}
          >
            <option value="">{t('settings.fallbackNone')}</option>
            {isFbModelMissing && currentFallback && (
              <option value={currentFallback.model}>
                {t('settings.modelUnavailableOption', { model: currentFallback.model })}
              </option>
            )}
            {catalog.map((c) => (
              <option key={c.id} value={c.id}>
                {c.id}
              </option>
            ))}
          </Select>
          <Select
            disabled={!currentFallback || isFbModelMissing}
            value={currentFallback?.reasoning_effort ?? 'none'}
            onChange={(e) =>
              currentFallback && applyGlobalFallback(fbModelValue, e.target.value)
            }
            className={cn('font-mono', isFbEffortInvalid && invalidSelectCls)}
          >
            {isFbEffortInvalid && currentFallback && (
              <option value={currentFallback.reasoning_effort}>
                {t('settings.effortUnavailableOption', { effort: currentFallback.reasoning_effort })}
              </option>
            )}
            {(fbEfforts.length ? fbEfforts : ['none']).map((ef) => (
              <option key={ef} value={ef}>
                {ef}
              </option>
            ))}
          </Select>
        </div>
      </section>
    </div>
  );
}
