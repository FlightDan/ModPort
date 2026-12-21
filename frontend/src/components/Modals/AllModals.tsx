import { CheckCircle2, Copy, Play, RefreshCw, ShieldCheck, Sparkles } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api } from '../../api/client';
import type {
  BillingSettings,
  BootstrapDefaults,
  ModelConfig,
  ModelSelection,
  ProviderSpec,
  RunArtifactResponse,
  RunDetail,
  UnblockTarget,
  WikiDistillSessionResponse,
  WikiDraftDetail,
  WikiDraftSummary,
} from '../../api/types';
import {
  estimateRunCost,
  formatDuration,
  formatMoney,
  formatTokens,
  generateUuidHex,
  lookupPrice,
} from '../../lib/format';
import { normalizeState } from '../../lib/stageMap';
import {
  buildModelCatalog,
  canonicalizeModelId,
  findActiveFallback,
  findCatalogEntry,
  isValidSelectionBase,
} from '../../lib/modelSettings';
import { Button, FoundryModal, Input, Select, StatusPill, Switch, Textarea, cn } from '../ui/Primitives';

const HOUR_PRESETS = [0, 2, 4, 8, 12] as const;
const TOKEN_PRESETS = [0, 2_000_000, 5_000_000, 10_000_000, 20_000_000] as const;

function resolveBlendedCostPerToken(
  run: RunDetail | null,
  billing: BillingSettings | null | undefined,
): number | null {
  if (!run || !billing?.prices) return null;
  const usedTok = run.budget?.used_tokens;
  const costEst = estimateRunCost(run, billing);
  if (
    typeof usedTok === 'number' &&
    usedTok > 0 &&
    costEst.totalUsd != null &&
    Number.isFinite(costEst.totalUsd) &&
    costEst.totalUsd > 0
  ) {
    return costEst.totalUsd / usedTok;
  }
  const refModel = run.model_policy?.roles?.coder?.model || run.model_policy?.default?.model;
  const price = lookupPrice(refModel, billing.prices);
  if (!price) return null;
  const blended =
    (0.25 * (price.input ?? 0) + 0.65 * (price.cache_read ?? 0) + 0.1 * (price.output ?? 0)) /
    1_000_000;
  return blended > 0 && Number.isFinite(blended) ? blended : null;
}

function formatCostInput(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return '0';
  return value >= 1 ? value.toFixed(2) : value.toFixed(4);
}

/* 1. Rework Modal */
export function ReworkModal({
  open,
  onOpenChange,
  run,
  initialTargetIds,
  initialInstructions,
  initialResumeOnly,
  billing,
  defaults,
  onSubmitted,
  onNotify,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  run: RunDetail | null;
  initialTargetIds: string[];
  initialInstructions: string;
  initialResumeOnly?: boolean;
  billing?: BillingSettings | null;
  defaults?: BootstrapDefaults | null;
  onSubmitted: () => void;
  onNotify: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
}) {
  const { t } = useTranslation();
  const [selectedTargets, setSelectedTargets] = useState<string[]>([]);
  const [instructions, setInstructions] = useState('');
  const [resumeOnly, setResumeOnly] = useState(false);
  const [filterQuery, setFilterQuery] = useState('');
  const [switchUnlimited, setSwitchUnlimited] = useState(false);
  const [addHoursInput, setAddHoursInput] = useState('0');
  const [addTokensInput, setAddTokensInput] = useState('0');
  const [addCostInput, setAddCostInput] = useState('0');
  const [busy, setBusy] = useState(false);

  const targets = run?.unblock_action?.available_targets ?? [];
  const recommended = new Set(run?.unblock_action?.recommended_targets ?? []);
  const runStatus = run?.status || run?.state || 'unknown';
  const isSucceeded = runStatus === 'succeeded';
  const blockKind = run?.unblock_action?.block_kind;
  const isBudgetBlock =
    blockKind === 'budget_exhausted' ||
    run?.unblock_action?.disabled_reason === 'budget_or_quota_exhausted';
  const explicitTimeExhausted = Boolean(
    run?.budget?.time_exhausted || run?.unblock_action?.time_exhausted,
  );
  const explicitTokenExhausted = Boolean(
    run?.budget?.token_exhausted || run?.unblock_action?.token_exhausted,
  );
  const timeExhausted =
    explicitTimeExhausted || (isBudgetBlock && !explicitTimeExhausted && !explicitTokenExhausted);
  const tokenExhausted =
    explicitTokenExhausted || (isBudgetBlock && !explicitTimeExhausted && !explicitTokenExhausted);
  const isCurrentlyUnlimited = Boolean(run?.budget?.unlimited_budget);
  const defaultHours =
    billing?.default_max_hours && billing.default_max_hours > 0
      ? Math.round(billing.default_max_hours * 10) / 10
      : defaults?.max_seconds
        ? Math.round((defaults.max_seconds / 3600) * 10) / 10
        : 4;
  const defaultTokens =
    billing?.default_max_tokens && billing.default_max_tokens > 0
      ? Math.round(billing.default_max_tokens)
      : defaults?.max_tokens && defaults.max_tokens > 0
        ? Math.round(defaults.max_tokens)
        : 5_000_000;
  const currency = billing?.currency ?? 'USD';
  const currencySymbol = currency === 'CNY' ? '¥' : '$';
  const ratePerToken = resolveBlendedCostPerToken(run, billing);
  const currentCostEst = estimateRunCost(run, billing);
  const isCancelledOrInterrupted =
    runStatus === 'cancelled' ||
    blockKind === 'user_cancelled' ||
    blockKind === 'driver_interrupted' ||
    blockKind === 'watchdog_breaker' ||
    blockKind === 'budget_exhausted';

  useEffect(() => {
    if (!open) return;
    setFilterQuery('');
    const recInst = run?.unblock_action?.recommended_instructions || '';
    const safeRecInst = recInst === 'user_cancelled' ? '' : recInst;
    setInstructions(initialInstructions || safeRecInst);

    const initUnlimited = Boolean(run?.budget?.unlimited_budget);
    const initHours = !initUnlimited && timeExhausted ? defaultHours : 0;
    const initTokens = !initUnlimited && tokenExhausted ? defaultTokens : 0;
    setSwitchUnlimited(initUnlimited);
    setAddHoursInput(String(initHours));
    setAddTokensInput(String(initTokens));
    setAddCostInput(ratePerToken != null && initTokens > 0 ? formatCostInput(initTokens * ratePerToken) : '0');

    if (initialTargetIds.length > 0) {
      setResumeOnly(false);
      setSelectedTargets(initialTargetIds);
    } else if (!isSucceeded && initialResumeOnly === true) {
      setResumeOnly(true);
      setSelectedTargets([]);
    } else if (!isSucceeded && initialResumeOnly === undefined && isCancelledOrInterrupted && !initialInstructions.trim()) {
      setResumeOnly(true);
      setSelectedTargets([]);
    } else if (run?.unblock_action?.recommended_targets?.length) {
      setResumeOnly(false);
      setSelectedTargets([...run.unblock_action.recommended_targets]);
    } else {
      setResumeOnly(false);
      setSelectedTargets([]);
    }
  }, [
    defaultHours,
    defaultTokens,
    initialInstructions,
    initialResumeOnly,
    initialTargetIds,
    isCancelledOrInterrupted,
    isSucceeded,
    open,
    ratePerToken,
    run,
    timeExhausted,
    tokenExhausted,
  ]);

  function handleHoursChange(raw: string) {
    setAddHoursInput(raw);
  }

  function handleTokensChange(raw: string) {
    setAddTokensInput(raw);
    const parsed = Math.max(0, Math.round(Number(raw.replace(/[_, ]/g, '')) || 0));
    if (ratePerToken != null) {
      setAddCostInput(parsed > 0 ? formatCostInput(parsed * ratePerToken) : '0');
    }
  }

  function handleCostChange(raw: string) {
    setAddCostInput(raw);
    if (ratePerToken != null && ratePerToken > 0) {
      const parsedCost = Math.max(0, Number(raw.replace(/[, ]/g, '')) || 0);
      const estTokens = parsedCost > 0 ? Math.round(parsedCost / ratePerToken) : 0;
      setAddTokensInput(String(estTokens));
    }
  }

  const parsedHours = Number(addHoursInput.trim());
  const parsedAddSeconds =
    !switchUnlimited && Number.isFinite(parsedHours) && parsedHours > 0
      ? Math.min(31_536_000, Math.round(parsedHours * 3600))
      : 0;
  const parsedTokensRaw = Number(addTokensInput.replace(/[_, ]/g, '').trim());
  const parsedAddTokens =
    !switchUnlimited && Number.isFinite(parsedTokensRaw) && parsedTokensRaw > 0
      ? Math.min(100_000_000_000, Math.round(parsedTokensRaw))
      : 0;
  const budgetNeedsExtension =
    !switchUnlimited &&
    ((timeExhausted && parsedAddSeconds <= 0) || (tokenExhausted && parsedAddTokens <= 0));

  function toggleTarget(tg: UnblockTarget) {
    if (!tg.reworkable) {
      setSelectedTargets((prev) => (prev.includes(tg.ticket_id) ? [] : [tg.ticket_id]));
      return;
    }
    const reworkableIds = new Set(targets.filter((item) => item.reworkable).map((item) => item.ticket_id));
    setSelectedTargets((prev) => {
      const clean = prev.filter((id) => reworkableIds.has(id));
      return clean.includes(tg.ticket_id)
        ? clean.filter((id) => id !== tg.ticket_id)
        : [...clean, tg.ticket_id];
    });
  }

  const normalizedQuery = filterQuery.trim().toLowerCase();
  const filteredTargets = normalizedQuery
    ? targets.filter((tg) => {
        const hay = `${tg.label || ''} ${tg.display || ''} ${tg.role || ''} ${tg.state || ''}`.toLowerCase();
        return hay.includes(normalizedQuery);
      })
    : targets;

  const hasStageResetSelected =
    !resumeOnly &&
    selectedTargets.some((tid) => targets.some((tg) => tg.ticket_id === tid && !tg.reworkable));

  async function handleSubmit() {
    if (!run || busy || budgetNeedsExtension) return;
    setBusy(true);
    try {
      await api.submitRework(run.id, {
        target_ticket_ids: !resumeOnly && selectedTargets.length > 0 ? selectedTargets : undefined,
        instructions: !resumeOnly && instructions.trim() ? instructions.trim() : undefined,
        resume_only: resumeOnly,
        operation_id: generateUuidHex(),
        ...(switchUnlimited && !isCurrentlyUnlimited ? { unlimited_budget: true } : {}),
        ...(!switchUnlimited && parsedAddSeconds > 0 ? { additional_seconds: parsedAddSeconds } : {}),
        ...(!switchUnlimited && parsedAddTokens > 0 ? { additional_tokens: parsedAddTokens } : {}),
      });
      onNotify('success', resumeOnly ? t('modals.reworkResumed') : t('modals.reworkSubmitted'));
      onOpenChange(false);
      onSubmitted();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  const submitLabel = resumeOnly
    ? t('modals.reworkSubmitResume')
    : hasStageResetSelected
      ? t('modals.reworkSubmitReset')
      : t('modals.reworkSubmit');

  const timeSummaryText =
    run?.budget?.max_seconds == null
      ? t('modals.budgetUnlimitedTime')
      : run?.budget?.remaining_seconds != null
        ? t('modals.budgetRemainingTime', { time: formatDuration(run.budget.remaining_seconds) })
        : `${Math.round((run.budget.max_seconds / 3600) * 10) / 10}h`;
  const tokenSummaryText =
    run?.budget?.max_tokens == null
      ? t('modals.budgetUnlimitedTokens')
      : `${formatTokens(run.budget.used_tokens ?? 0)} / ${formatTokens(run.budget.max_tokens)}`;

  return (
    <FoundryModal
      open={open}
      onOpenChange={onOpenChange}
      title={t('modals.reworkTitle')}
      description={t('modals.reworkDesc')}
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>{t('app.cancel')}</Button>
          <Button
            variant="primary"
            disabled={busy || !run || budgetNeedsExtension}
            onClick={() => void handleSubmit()}
          >
            {resumeOnly && <Play className="h-3.5 w-3.5" />}
            {submitLabel}
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-4">
        {!isSucceeded && (
          <div className="flex flex-col gap-2">
            <div className="text-[12px] font-medium text-ink-secondary">{t('modals.reworkModeLabel')}</div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2" role="radiogroup" aria-label={t('modals.reworkModeLabel')}>
              <button
                type="button"
                role="radio"
                aria-checked={resumeOnly}
                onClick={() => setResumeOnly(true)}
                className={cn(
                  'flex flex-col items-start gap-1 rounded-[5px] border px-3 py-2.5 text-left transition-colors',
                  resumeOnly
                    ? 'border-patina bg-patina/10 text-ink-primary'
                    : 'border-rule bg-canvas text-ink-secondary hover:border-rule-strong',
                )}
              >
                <span className="inline-flex items-center gap-1.5 text-[12.5px] font-medium text-ink-primary">
                  <Play className="h-3.5 w-3.5 text-patina shrink-0" />
                  <span>{t('modals.reworkModeResume')}</span>
                </span>
                <span className="text-[11px] leading-snug text-ink-muted">
                  {t('modals.reworkModeResumeDesc')}
                </span>
              </button>
              <button
                type="button"
                role="radio"
                aria-checked={!resumeOnly}
                onClick={() => setResumeOnly(false)}
                className={cn(
                  'flex flex-col items-start gap-1 rounded-[5px] border px-3 py-2.5 text-left transition-colors',
                  !resumeOnly
                    ? 'border-patina bg-patina/10 text-ink-primary'
                    : 'border-rule bg-canvas text-ink-secondary hover:border-rule-strong',
                )}
              >
                <span className="inline-flex items-center gap-1.5 text-[12.5px] font-medium text-ink-primary">
                  <RefreshCw className="h-3.5 w-3.5 text-patina shrink-0" />
                  <span>{t('modals.reworkModeTargeted')}</span>
                </span>
                <span className="text-[11px] leading-snug text-ink-muted">
                  {t('modals.reworkModeTargetedDesc')}
                </span>
              </button>
            </div>
          </div>
        )}

        {resumeOnly && !isSucceeded ? (
          <div className="rounded-[5px] border border-patina/30 bg-patina/5 px-3.5 py-3 text-[12px] leading-relaxed text-ink-secondary">
            {t('modals.reworkResumeSummary')}
          </div>
        ) : (
          <>
            <div className="flex flex-col gap-2">
              <div className="flex items-center justify-between gap-2">
                <div className="text-[12px] font-medium text-ink-secondary">{t('modals.reworkTargets')}</div>
                {targets.length > 0 && (
                  <span className="font-mono text-[11px] text-ink-muted tabular-nums">
                    {selectedTargets.length}/{targets.length}
                  </span>
                )}
              </div>
              {targets.length > 0 && (
                <p className="text-[11.5px] leading-relaxed text-ink-muted">
                  {t('modals.reworkTargetsHint')}
                </p>
              )}
              {targets.length > 6 && (
                <Input
                  value={filterQuery}
                  onChange={(e) => setFilterQuery(e.target.value)}
                  placeholder={t('modals.reworkSearchPlaceholder')}
                  className="h-8 text-[12px]"
                />
              )}
              {targets.length === 0 ? (
                <div className="rounded-[4px] border border-rule bg-canvas px-3 py-2.5 text-[12px] text-ink-muted">
                  {t('modals.reworkDefaultStrategy')}
                </div>
              ) : filteredTargets.length === 0 ? (
                <div className="rounded-[4px] border border-rule bg-canvas px-3 py-2.5 text-[12px] text-ink-muted">
                  {t('modals.reworkNoMatchingTargets')}
                </div>
              ) : (
                <div className="flex flex-col gap-1.5 max-h-56 overflow-y-auto pr-0.5">
                  {filteredTargets.map((tg) => {
                    const checked = selectedTargets.includes(tg.ticket_id);
                    const isRec = recommended.has(tg.ticket_id);
                    const displayLabel = tg.label || tg.display || tg.ticket_id;
                    const showDisplaySub = Boolean(tg.display && tg.display !== displayLabel);
                    const normSt = normalizeState(tg.state);
                    return (
                      <label
                        key={tg.ticket_id}
                        className={cn(
                          'flex items-center justify-between gap-2 rounded-[4px] border px-3 py-2 text-[12px] cursor-pointer transition-colors',
                          checked
                            ? 'border-patina bg-patina/8'
                            : 'border-rule bg-canvas hover:border-rule-strong',
                        )}
                      >
                        <span className="inline-flex items-center gap-2 min-w-0">
                          <input
                            type={tg.reworkable ? 'checkbox' : 'radio'}
                            name={tg.reworkable ? undefined : 'rework-stage-reset-target'}
                            checked={checked}
                            onChange={() => toggleTarget(tg)}
                            onClick={(e) => {
                              if (!tg.reworkable && checked) {
                                e.preventDefault();
                                toggleTarget(tg);
                              }
                            }}
                            className="accent-patina shrink-0"
                          />
                          <span className="flex flex-col min-w-0">
                            <span className="truncate text-ink-primary">{displayLabel}</span>
                            {showDisplaySub && (
                              <span className="truncate font-mono text-[10.5px] text-ink-muted">
                                {tg.display}
                              </span>
                            )}
                          </span>
                        </span>
                        <span className="flex items-center gap-1.5 shrink-0">
                          {isRec && <StatusPill tone="patina">{t('modals.reworkRecommended')}</StatusPill>}
                          <span className="rounded-[3px] border border-rule bg-rail px-1.5 py-0.5 text-[10px] text-ink-muted">
                            {tg.reworkable ? t('modals.reworkTagAgent') : t('modals.reworkTagStageReset')}
                          </span>
                          <span className="font-mono text-[11px] text-ink-muted">
                            {t(`status.${normSt}`, { defaultValue: tg.state })}
                          </span>
                        </span>
                      </label>
                    );
                  })}
                </div>
              )}
              {hasStageResetSelected && (
                <div className="rounded-[4px] border border-brass/40 bg-brass/10 px-3 py-2 text-[11.5px] text-ink-secondary">
                  {t('modals.reworkStageResetNotice')}
                </div>
              )}
            </div>

            <div className="flex flex-col gap-1.5">
              <label htmlFor="rework-instructions" className="text-[12px] font-medium text-ink-secondary">
                {t('modals.reworkInstructions')}
              </label>
              <Textarea
                id="rework-instructions"
                rows={4}
                value={instructions}
                onChange={(e) => setInstructions(e.target.value)}
                placeholder={t('modals.reworkPlaceholder')}
              />
            </div>
          </>
        )}
        {/* Execution Budget & In-Place Top-Up */}
        <section
          aria-label={t('modals.budgetSectionTitle')}
          className="rounded-[6px] border border-rule bg-bench p-3.5 flex flex-col gap-3"
        >
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="flex flex-col gap-0.5 min-w-0">
              <div className="text-[12.5px] font-medium text-ink-primary">
                {t('modals.budgetSectionTitle')}
              </div>
              <div className="text-[11px] leading-snug text-ink-muted">
                {t('modals.budgetIdleExcludedHint')}
              </div>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <span className="text-[11.5px] text-ink-secondary">
                {t('modals.budgetSwitchUnlimited')}
              </span>
              <Switch
                checked={switchUnlimited}
                onCheckedChange={(checked) => setSwitchUnlimited(checked)}
                aria-label={t('modals.budgetSwitchUnlimited')}
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 font-mono text-[11px] text-ink-secondary tabular-nums">
            <span>
              {t('modals.budgetCurrentTime')}: <strong className="text-ink-primary font-medium">{timeSummaryText}</strong>
            </span>
            <span>
              {t('modals.budgetCurrentTokens')}: <strong className="text-ink-primary font-medium">{tokenSummaryText}</strong>
            </span>
            {currentCostEst.totalUsd != null && (
              <span>
                {t('modals.budgetCurrentCost')}:{' '}
                <strong className="text-ink-primary font-medium">
                  ~{formatMoney(currentCostEst.totalUsd, currency)}
                </strong>
              </span>
            )}
          </div>

          {(isBudgetBlock || timeExhausted || tokenExhausted) && (
            <div className="rounded-[4px] border border-brass/40 bg-brass/10 px-3 py-2 text-[11.5px] leading-relaxed text-ink-primary">
              {t('modals.budgetExpiredNotice')}
            </div>
          )}

          {!switchUnlimited && (
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-0.5">
              <div className="flex flex-col gap-1.5">
                <label htmlFor="rework-add-hours" className="text-[11.5px] font-medium text-ink-secondary">
                  {t('modals.budgetAddHours')}
                </label>
                <Input
                  id="rework-add-hours"
                  type="number"
                  min={0}
                  step={0.5}
                  value={addHoursInput}
                  onChange={(e) => handleHoursChange(e.target.value)}
                  className="h-8 font-mono text-[12px] tabular-nums"
                />
                <div className="flex flex-wrap gap-1">
                  {HOUR_PRESETS.map((h) => {
                    const active = Math.abs((Number(addHoursInput) || 0) - h) < 0.001;
                    return (
                      <button
                        key={h}
                        type="button"
                        onClick={() => handleHoursChange(String(h))}
                        className={cn(
                          'rounded-[3px] border px-2 py-0.5 font-mono text-[10.5px] tabular-nums transition-colors',
                          active
                            ? 'border-patina bg-patina/12 text-patina'
                            : 'border-rule bg-canvas text-ink-muted hover:border-rule-strong hover:text-ink-secondary',
                        )}
                      >
                        {h === 0 ? '0' : `+${h}h`}
                      </button>
                    );
                  })}
                </div>
              </div>

              <div className="flex flex-col gap-1.5">
                <label htmlFor="rework-add-tokens" className="text-[11.5px] font-medium text-ink-secondary">
                  {t('modals.budgetAddTokens')}
                </label>
                <Input
                  id="rework-add-tokens"
                  type="number"
                  min={0}
                  step={500000}
                  value={addTokensInput}
                  onChange={(e) => handleTokensChange(e.target.value)}
                  className="h-8 font-mono text-[12px] tabular-nums"
                />
                <div className="flex flex-wrap gap-1">
                  {TOKEN_PRESETS.map((tok) => {
                    const active = (Number(addTokensInput.replace(/[_, ]/g, '')) || 0) === tok;
                    return (
                      <button
                        key={tok}
                        type="button"
                        onClick={() => handleTokensChange(String(tok))}
                        className={cn(
                          'rounded-[3px] border px-2 py-0.5 font-mono text-[10.5px] tabular-nums transition-colors',
                          active
                            ? 'border-patina bg-patina/12 text-patina'
                            : 'border-rule bg-canvas text-ink-muted hover:border-rule-strong hover:text-ink-secondary',
                        )}
                      >
                        {tok === 0 ? '0' : `+${tok / 1_000_000}M`}
                      </button>
                    );
                  })}
                </div>
              </div>

              {ratePerToken != null && (
                <div className="sm:col-span-2 flex flex-col gap-1">
                  <label htmlFor="rework-add-cost" className="text-[11.5px] font-medium text-ink-secondary">
                    {t('modals.budgetAddCost', { currency: `${currency} ${currencySymbol}` })}
                  </label>
                  <div className="flex items-center gap-2">
                    <Input
                      id="rework-add-cost"
                      type="number"
                      min={0}
                      step={0.5}
                      value={addCostInput}
                      onChange={(e) => handleCostChange(e.target.value)}
                      className="h-8 max-w-[180px] font-mono text-[12px] tabular-nums"
                    />
                    <span className="text-[11px] text-ink-muted">
                      {t('modals.budgetCostHint', {
                        tokens: formatTokens(parsedAddTokens),
                      })}
                    </span>
                  </div>
                </div>
              )}
            </div>
          )}

          {budgetNeedsExtension && (
            <div className="text-[11.5px] text-oxide-text">
              {t('modals.budgetValidationRequired')}
            </div>
          )}
        </section>
      </div>
    </FoundryModal>
  );
}

/* 2. Redacted Artifact Viewer Modal */
export function ArtifactModal({
  open,
  onOpenChange,
  artifact,
  loading,
  error,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  artifact: RunArtifactResponse | null;
  loading: boolean;
  error: string | null;
}) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);

  let formatted = artifact?.content ?? '';
  if (formatted) {
    try {
      formatted = JSON.stringify(JSON.parse(formatted), null, 2);
    } catch {
      // Keep raw text
    }
  }

  async function handleCopy() {
    if (!formatted) return;
    try {
      await navigator.clipboard.writeText(formatted);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // Ignore clipboard failures
    }
  }

  return (
    <FoundryModal
      open={open}
      onOpenChange={onOpenChange}
      title={artifact?.name || t('inspector.reportsAndFiles')}
      description={
        artifact
          ? `${artifact.relative_path} · ${
              artifact.truncated ? t('modals.artifactTruncated') : t('modals.artifactFull')
            }`
          : undefined
      }
      maxWidthClass="max-w-[780px]"
      footer={
        <>
          <Button size="sm" disabled={!formatted} onClick={() => void handleCopy()}>
            <Copy className="h-3.5 w-3.5" />
            {copied ? t('app.copied') : t('app.copy')}
          </Button>
          <Button size="sm" onClick={() => onOpenChange(false)}>
            {t('app.close')}
          </Button>
        </>
      }
    >
      {loading ? (
        <div className="py-8 text-center text-[12.5px] text-ink-muted">{t('app.loading')}</div>
      ) : error ? (
        <div className="rounded-[4px] border border-oxide-rule bg-oxide-tint p-3 text-[12px] text-oxide-text">
          {error}
        </div>
      ) : (
        <pre className="rounded-[6px] border border-rule bg-rail p-4 font-mono text-[11.5px] text-ink-primary leading-relaxed overflow-x-auto whitespace-pre-wrap break-words max-h-[60dvh]">
          {formatted}
        </pre>
      )}
    </FoundryModal>
  );
}

/* 3. Cancel Run Confirmation Modal */
export function CancelRunModal({
  open,
  onOpenChange,
  runId,
  onCancelled,
  onNotify,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  runId: string | null;
  onCancelled: () => void;
  onNotify: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
}) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);

  async function handleConfirm() {
    if (!runId || busy) return;
    setBusy(true);
    try {
      await api.cancelRun(runId);
      onNotify('info', t('modals.cancelSubmitted'));
      onOpenChange(false);
      onCancelled();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <FoundryModal
      open={open}
      onOpenChange={onOpenChange}
      title={t('modals.cancelTitle')}
      description={t('modals.cancelDesc')}
      maxWidthClass="max-w-[460px]"
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>{t('modals.keepRunning')}</Button>
          <Button variant="danger" disabled={busy || !runId} onClick={() => void handleConfirm()}>
            {t('modals.confirmCancel')}
          </Button>
        </>
      }
    >
      <div className="text-[12px] text-ink-secondary font-mono">{runId}</div>
    </FoundryModal>
  );
}

/* 4. Per-stage Model Overrides Modal */
const OVERRIDABLE_STAGES = [
  'architect',
  'compile_inventory',
  'coder',
  'code_review',
  'probe_adapter',
  'skill_diff',
  'skill_review',
  'artifact_test_report',
] as const;

export function StageOverridesModal({
  open,
  onOpenChange,
  providers,
  modelConfig,
  onChangeStages,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  providers: ProviderSpec[];
  modelConfig: ModelConfig;
  onChangeStages: (stages: Record<string, ModelSelection>) => void;
}) {
  const { t } = useTranslation();
  const catalog = buildModelCatalog(providers);
  const currentStages = modelConfig.stages ?? {};
  const extraStages = Object.keys(currentStages)
    .filter((stage) => !(OVERRIDABLE_STAGES as readonly string[]).includes(stage))
    .sort();
  const displayedStages = [...OVERRIDABLE_STAGES, ...extraStages];
  const activeFallback = findActiveFallback(modelConfig, catalog);
  const validGlobalFallback =
    activeFallback && isValidSelectionBase(activeFallback, catalog) ? activeFallback : null;
  const invalidSelectCls = 'border-oxide-rule bg-oxide-tint text-oxide-text';

  function setStageOverride(stage: string, modelId: string, effort?: string) {
    const next = { ...currentStages };
    if (!modelId) {
      delete next[stage];
    } else {
      const entry = findCatalogEntry(catalog, modelId);
      const resolvedModel = entry ? entry.id : modelId;
      const prev = currentStages[stage];
      const allowed = entry?.efforts ?? ['none'];
      const desiredEffort = effort ?? prev?.reasoning_effort;
      const eff =
        desiredEffort && allowed.includes(desiredEffort) ? desiredEffort : allowed[0] || 'none';
      const candidateFallback = prev?.fallback ?? validGlobalFallback;
      const keepFallback =
        candidateFallback &&
        !(
          canonicalizeModelId(candidateFallback.model) === canonicalizeModelId(resolvedModel) &&
          candidateFallback.reasoning_effort === eff
        );
      next[stage] = {
        model: resolvedModel,
        reasoning_effort: eff,
        ...(keepFallback ? { fallback: candidateFallback } : {}),
      };
    }
    onChangeStages(next);
  }

  return (
    <FoundryModal
      open={open}
      onOpenChange={onOpenChange}
      title={t('modals.stageOverridesTitle')}
      description={t('modals.stageOverridesDesc')}
      maxWidthClass="max-w-[680px]"
      footer={
        <Button variant="primary" onClick={() => onOpenChange(false)}>
          {t('app.done')}
        </Button>
      }
    >
      <div className="flex flex-col gap-2.5">
        {displayedStages.map((stage) => {
          const sel = currentStages[stage];
          const chosenEntry = findCatalogEntry(catalog, sel?.model);
          const isModelMissing = Boolean(sel?.model && !chosenEntry);
          const modelValue = chosenEntry ? chosenEntry.id : (sel?.model || '');
          const efforts = chosenEntry ? chosenEntry.efforts : [];
          const isEffortInvalid = Boolean(sel?.model && !efforts.includes(sel.reasoning_effort));
          return (
            <div
              key={stage}
              className="grid grid-cols-1 sm:grid-cols-[180px_minmax(0,1fr)_120px] items-center gap-2 rounded-[4px] border border-rule bg-canvas p-2.5"
            >
              <span className="font-mono text-[12px] text-ink-primary">{stage}</span>
              <Select
                value={modelValue}
                onChange={(e) => setStageOverride(stage, e.target.value)}
                className={cn('font-mono', isModelMissing && invalidSelectCls)}
              >
                <option value="">{t('modals.inheritRole')}</option>
                {isModelMissing && sel && (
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
                disabled={!sel?.model || isModelMissing}
                value={sel?.reasoning_effort || ''}
                onChange={(e) => setStageOverride(stage, modelValue, e.target.value)}
                className={cn('font-mono', isEffortInvalid && invalidSelectCls)}
              >
                {isEffortInvalid && sel && (
                  <option value={sel.reasoning_effort}>
                    {t('settings.effortUnavailableOption', { effort: sel.reasoning_effort })}
                  </option>
                )}
                {(efforts.length ? efforts : ['none']).map((ef) => (
                  <option key={ef} value={ef}>
                    {ef}
                  </option>
                ))}
              </Select>
            </div>
          );
        })}
      </div>
    </FoundryModal>
  );
}

/* 5. Community Wiki Dual-Pane Distillation & Pure-JSON Contribution Modal */
export function WikiModal({
  open,
  onOpenChange,
  onNotify,
  activeRunId = null,
  autoDistillNonce = 0,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onNotify: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
  activeRunId?: string | null;
  autoDistillNonce?: number;
}) {
  const { t } = useTranslation();
  const [session, setSession] = useState<WikiDistillSessionResponse | null>(null);
  const [drafts, setDrafts] = useState<WikiDraftSummary[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<WikiDraftDetail | null>(null);
  const [busy, setBusy] = useState(false);
  const handledNonceRef = useRef(0);

  async function loadDrafts() {
    try {
      const list = await api.listWikiDrafts();
      setDrafts(list.drafts ?? []);
    } catch {
      // Keep current drafts view on transient poll failures
    }
  }

  async function selectDraft(id: string) {
    setSelectedId(id);
    try {
      const d = await api.getWikiDraft(id);
      setDetail(d);
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    }
  }

  async function handleStartDistill(forceRestart = false) {
    if (!activeRunId) {
      onNotify('warning', t('modals.wikiNoActiveRun'));
      return;
    }
    setBusy(true);
    try {
      const started = await api.startWikiDistill({
        instance_id: activeRunId,
        force_restart: forceRestart,
      });
      setSession(started);
      if (started.draft_id) {
        setSelectedId(started.draft_id);
        setDetail(null);
      }
      await loadDrafts();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    async function init() {
      if (autoDistillNonce > handledNonceRef.current && activeRunId) {
        handledNonceRef.current = autoDistillNonce;
        await handleStartDistill(false);
        return;
      }
      try {
        const [latest, list] = await Promise.all([api.getLatestWikiDistill(), api.listWikiDrafts()]);
        if (cancelled) return;
        setSession(latest);
        const rows = list.drafts ?? [];
        setDrafts(rows);
        if (latest.draft_id) {
          setSelectedId(latest.draft_id);
        } else if (rows.length > 0 && !selectedId) {
          await selectDraft(rows[0].id);
        }
      } catch (err) {
        if (!cancelled) {
          onNotify('error', err instanceof Error ? err.message : String(err));
        }
      }
    }
    void init();
    return () => {
      cancelled = true;
    };
  }, [open, autoDistillNonce, activeRunId]);

  useEffect(() => {
    if (!open || session?.state !== 'running' || !session.session_id) return;
    const sid = session.session_id;
    const timer = window.setInterval(async () => {
      try {
        const next = await api.getWikiDistillSession(sid);
        setSession(next);
        if (next.state !== 'running') {
          if (next.draft_id) {
            setSelectedId(next.draft_id);
            setDetail(null);
          }
          await loadDrafts();
        }
      } catch {
        // Ignore transient poll glitches
      }
    }, 600);
    return () => window.clearInterval(timer);
  }, [open, session?.state, session?.session_id]);

  const usingSessionDraft = Boolean(
    session?.draft_id && (!selectedId || selectedId === session.draft_id) && !detail,
  );
  const activeDraftId = usingSessionDraft ? session?.draft_id ?? null : detail?.id ?? selectedId;
  const activeJsonContent = usingSessionDraft
    ? session?.json_content ?? ''
    : detail?.content ?? (session?.draft_id === selectedId ? session?.json_content ?? '' : '');
  const activeStatus = usingSessionDraft
    ? session?.submission_status ?? 'draft'
    : detail?.status ?? 'draft';
  const activeReceipt = usingSessionDraft
    ? session?.receipt_id ?? null
    : detail?.receipt_id ?? null;

  let codemodCount = session?.codemod_count ?? 0;
  let entryCount = session?.entry_count ?? 0;
  if (!usingSessionDraft && activeJsonContent) {
    try {
      const parsed = JSON.parse(activeJsonContent) as {
        codemod_rules?: unknown[];
        entries?: unknown[];
      };
      codemodCount = Array.isArray(parsed.codemod_rules) ? parsed.codemod_rules.length : 0;
      entryCount = Array.isArray(parsed.entries) ? parsed.entries.length : 0;
    } catch {
      // Keep previous counts
    }
  }

  async function handleCopyJson() {
    if (!activeJsonContent) return;
    try {
      await navigator.clipboard.writeText(activeJsonContent);
      onNotify('success', t('modals.wikiCopiedJson'));
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    }
  }

  async function handleSubmitPureJson() {
    if (!activeDraftId || busy) return;
    setBusy(true);
    try {
      const res = await api.submitWikiDraftJson(activeDraftId);
      if (res.status === 'submitted') {
        onNotify('success', t('modals.wikiSubmitted'));
      } else {
        onNotify('info', t('modals.wikiQueuedLocal'));
      }
      if (session?.session_id) {
        const refreshed = await api.getWikiDistillSession(session.session_id);
        setSession(refreshed);
      }
      if (detail && detail.id === activeDraftId) {
        await selectDraft(activeDraftId);
      }
      await loadDrafts();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleUpdateLocalWiki() {
    setBusy(true);
    try {
      await api.updateWikiCache();
      onNotify('success', t('modals.wikiUpdated'));
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  const sessionState = session?.state ?? 'idle';
  const sessionTone: 'patina' | 'oxide' | 'brass' | 'neutral' =
    sessionState === 'completed'
      ? 'patina'
      : sessionState === 'failed'
        ? 'oxide'
        : sessionState === 'running'
          ? 'brass'
          : 'neutral';
  const sessionLabel =
    sessionState === 'running'
      ? t('modals.wikiSessionRunning')
      : sessionState === 'completed'
        ? t('modals.wikiSessionCompleted')
        : sessionState === 'failed'
          ? t('modals.wikiSessionFailed')
          : t('modals.wikiSessionIdle');

  return (
    <FoundryModal
      open={open}
      onOpenChange={onOpenChange}
      title={t('modals.wikiTitle')}
      description={t('modals.wikiDesc')}
      maxWidthClass="max-w-[960px]"
      footer={
        <>
          <Button size="sm" disabled={busy} onClick={() => void handleUpdateLocalWiki()}>
            <RefreshCw className="h-3.5 w-3.5" />
            {t('modals.wikiUpdateLocal')}
          </Button>
          <Button size="sm" onClick={() => onOpenChange(false)}>
            {t('app.close')}
          </Button>
        </>
      }
    >
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4 items-stretch">
        {/* LEFT PANE: Live Extraction Session */}
        <section
          data-testid="wiki-session-pane"
          className="rounded-[6px] border border-rule bg-canvas p-3.5 flex flex-col gap-3 min-h-[380px]"
        >
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-rule pb-2.5">
            <div className="flex items-center gap-2">
              <Sparkles className="h-3.5 w-3.5 text-patina shrink-0" />
              <span className="text-[12.5px] font-semibold text-ink-primary">
                {t('modals.wikiSessionPaneTitle')}
              </span>
              <StatusPill tone={sessionTone} dot pulse={sessionState === 'running'}>
                {sessionLabel}
              </StatusPill>
            </div>
            {activeRunId && (
              <Button
                size="sm"
                disabled={busy || sessionState === 'running'}
                onClick={() => void handleStartDistill(sessionState === 'completed' || sessionState === 'failed')}
              >
                <RefreshCw className={cn('h-3 w-3', sessionState === 'running' && 'animate-spin')} />
                {sessionState === 'completed' || sessionState === 'failed'
                  ? t('modals.wikiRestartDistill')
                  : t('modals.wikiStartDistill')}
              </Button>
            )}
          </div>

          <div className="flex-1 overflow-y-auto rounded-[4px] border border-rule bg-bench p-3 font-mono text-[11.5px] leading-relaxed">
            {(session?.events?.length ?? 0) === 0 ? (
              <div className="text-ink-muted font-sans text-[12px]">
                {activeRunId ? t('modals.wikiSessionEmpty') : t('modals.wikiNoActiveRun')}
              </div>
            ) : (
              <ol className="flex flex-col gap-2">
                {session!.events!.map((ev) => (
                  <li key={ev.seq} className="flex items-start gap-2 text-ink-secondary">
                    <span className="text-patina font-semibold shrink-0">
                      [{String(ev.seq).padStart(2, '0')}]
                    </span>
                    <span
                      className={cn(
                        'break-words',
                        ev.phase === 'failed'
                          ? 'text-oxide-text'
                          : ev.phase === 'completed'
                            ? 'text-ink-primary font-medium'
                            : 'text-ink-secondary',
                      )}
                    >
                      {ev.message}
                    </span>
                  </li>
                ))}
              </ol>
            )}
          </div>

          {drafts.length > 0 && (
            <div className="flex flex-col gap-1.5 pt-1 border-t border-rule">
              <div className="text-[11px] font-medium text-ink-muted">
                {t('modals.wikiHistoryLabel')}
              </div>
              <div className="flex flex-col gap-1 max-h-[108px] overflow-y-auto">
                {drafts.map((d) => (
                  <button
                    key={d.id}
                    type="button"
                    onClick={() => void selectDraft(d.id)}
                    className={cn(
                      'rounded-[4px] border px-2.5 py-1.5 text-left text-[11.5px] flex items-center justify-between gap-2',
                      activeDraftId === d.id
                        ? 'border-patina-rule bg-patina-tint text-ink-primary'
                        : 'border-rule bg-bench text-ink-secondary hover:border-rule-strong',
                    )}
                  >
                    <span className="truncate font-medium">{d.title || d.id}</span>
                    <span className="font-mono text-[10.5px] text-ink-muted shrink-0">
                      {d.status || 'draft'}
                    </span>
                  </button>
                ))}
              </div>
            </div>
          )}
        </section>

        {/* RIGHT PANE: Extraction Scope, Zero-User-Data Guarantee & Pure JSON Submit */}
        <section
          data-testid="wiki-privacy-json-pane"
          className="rounded-[6px] border border-rule bg-canvas p-3.5 flex flex-col gap-3 min-h-[380px]"
        >
          <div className="rounded-[5px] border border-patina-rule bg-patina-tint/40 p-3 flex flex-col gap-2">
            <div className="flex items-center gap-2 text-[12.5px] font-semibold text-patina">
              <ShieldCheck className="h-4 w-4 shrink-0" />
              <span>{t('modals.wikiPrivacyTitle')}</span>
            </div>
            <ul className="flex flex-col gap-1.5 text-[11.5px] text-ink-secondary leading-relaxed pl-1">
              <li>• {t('modals.wikiPrivacyItem1')}</li>
              <li>• {t('modals.wikiPrivacyItem2')}</li>
              <li className="font-medium text-ink-primary">• {t('modals.wikiPrivacyItem3')}</li>
            </ul>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              <StatusPill tone="patina">
                {t('modals.wikiTrackCodemod', { count: codemodCount })}
              </StatusPill>
              <StatusPill tone="neutral">
                {t('modals.wikiTrackGraph', { count: entryCount })}
              </StatusPill>
            </div>
            {activeJsonContent && (
              <Button size="sm" onClick={() => void handleCopyJson()}>
                <Copy className="h-3 w-3" />
                {t('modals.wikiCopyJson')}
              </Button>
            )}
          </div>

          <div className="flex-1 flex flex-col gap-1">
            <label className="text-[11.5px] font-medium text-ink-secondary">
              {t('modals.wikiJsonPreviewLabel')}
            </label>
            <Textarea
              readOnly
              rows={9}
              value={activeJsonContent}
              placeholder={t('modals.wikiJsonPlaceholder')}
              className="flex-1 font-mono text-[11px] bg-bench"
            />
          </div>

          {activeStatus === 'submitted' && (
            <div className="rounded-[4px] border border-patina-rule bg-patina-tint px-3 py-2 text-[11.5px] text-patina flex items-center gap-2">
              <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
              <span>
                {t('modals.wikiSubmittedReceipt', {
                  receipt: activeReceipt || activeDraftId?.slice(0, 12) || 'ok',
                })}
              </span>
            </div>
          )}

          {activeStatus === 'queued_local' && (
            <div className="rounded-[4px] border border-brass-rule bg-brass-tint/70 px-3 py-2 text-[11.5px] text-ink-primary">
              {t('modals.wikiQueuedLocal')}
            </div>
          )}

          <div className="flex items-center justify-end pt-1">
            <Button
              size="md"
              variant="primary"
              disabled={
                busy ||
                !activeDraftId ||
                !activeJsonContent ||
                sessionState === 'running' ||
                activeStatus === 'submitted'
              }
              onClick={() => void handleSubmitPureJson()}
              className="w-full justify-center"
            >
              {t('modals.wikiSubmitJson')}
            </Button>
          </div>
        </section>
      </div>
    </FoundryModal>
  );
}
