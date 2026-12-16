import { Clock, CornerDownRight, Plus, RefreshCw, X } from 'lucide-react';
import { Fragment, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api } from '../../api/client';
import type {
  BillingSettings,
  ModelOffPeakPriceSpec,
  ModelPriceSpec,
  ModelPriceTierSpec,
  ProviderSpec,
  UsageSummaryResponse,
  UtcTimeWindowSpec,
} from '../../api/types';
import {
  REFERENCE_PRICES,
  estimateUsageSummaryCost,
  formatContextThreshold,
  formatMoney,
  formatPercent,
  formatTokens,
  parseUtcMinutes,
} from '../../lib/format';
import { Button, Input, Select, Switch, cn } from '../ui/Primitives';

type PriceRateField = 'input' | 'cache_read' | 'cache_write' | 'output';
const PRICE_FIELDS: readonly PriceRateField[] = ['input', 'cache_read', 'cache_write', 'output'];
const COMMON_TIER_THRESHOLDS = [32_000, 128_000, 200_000, 256_000, 272_000, 512_000, 1_000_000] as const;
const ALL_WEEKDAYS = [1, 2, 3, 4, 5, 6, 7];
const WORK_WEEKDAYS = [1, 2, 3, 4, 5];
const WEEKEND_DAYS = [6, 7];

function defaultUtcWindow(): UtcTimeWindowSpec {
  return { start_utc: '14:00', end_utc: '00:00', weekdays: [...ALL_WEEKDAYS] };
}

function cloneOffPeak(offPeak: ModelOffPeakPriceSpec | null | undefined): ModelOffPeakPriceSpec | null {
  if (!offPeak) return null;
  const windows = (offPeak.windows ?? []).map((w) => ({
    start_utc: w.start_utc,
    end_utc: w.end_utc,
    weekdays: w.weekdays && w.weekdays.length > 0 ? [...w.weekdays] : [...ALL_WEEKDAYS],
  }));
  if (windows.length === 0) return null;
  return {
    windows,
    input: offPeak.input ?? 0,
    cache_read: offPeak.cache_read ?? 0,
    cache_write: offPeak.cache_write ?? 0,
    output: offPeak.output ?? 0,
  };
}

function clonePriceSpec(spec: ModelPriceSpec | undefined): ModelPriceSpec {
  const tiers = (spec?.tiers ?? []).map((tier) => ({
    min_context_tokens: tier.min_context_tokens,
    input: tier.input ?? 0,
    cache_read: tier.cache_read ?? 0,
    cache_write: tier.cache_write ?? 0,
    output: tier.output ?? 0,
  }));
  const offPeak = cloneOffPeak(spec?.off_peak);
  return {
    input: spec?.input ?? 0,
    cache_read: spec?.cache_read ?? 0,
    cache_write: spec?.cache_write ?? 0,
    output: spec?.output ?? 0,
    ...(tiers.length > 0 ? { tiers } : {}),
    ...(offPeak ? { off_peak: offPeak } : {}),
  };
}

function weekdayPresetOf(days: number[] | undefined): 'daily' | 'weekdays' | 'weekends' | 'custom' {
  const sorted = Array.from(new Set(days && days.length > 0 ? days : ALL_WEEKDAYS)).sort((a, b) => a - b);
  if (sorted.length === 7 && sorted.every((d, i) => d === i + 1)) return 'daily';
  if (sorted.length === 5 && sorted.every((d, i) => d === i + 1)) return 'weekdays';
  if (sorted.length === 2 && sorted[0] === 6 && sorted[1] === 7) return 'weekends';
  return 'custom';
}

function weekdaysForPreset(preset: string, current: number[] | undefined): number[] {
  if (preset === 'daily') return [...ALL_WEEKDAYS];
  if (preset === 'weekdays') return [...WORK_WEEKDAYS];
  if (preset === 'weekends') return [...WEEKEND_DAYS];
  return current && current.length > 0 ? [...current] : [...ALL_WEEKDAYS];
}

function nextTierThreshold(existing: ModelPriceTierSpec[]): number {
  const used = new Set(existing.map((t) => t.min_context_tokens));
  if (existing.length === 0) return 200_000;
  const maxExisting = Math.max(...existing.map((t) => t.min_context_tokens));
  for (const preset of COMMON_TIER_THRESHOLDS) {
    if (preset > maxExisting && !used.has(preset)) return preset;
  }
  let candidate = Math.min(100_000_000, maxExisting + 128_000);
  while (used.has(candidate) && candidate < 100_000_000) {
    candidate += 1_000;
  }
  return candidate;
}

export function BillingTab({
  providers,
  billing,
  unlimitedBudget,
  usageSummary,
  onChangeBilling,
  onChangeUnlimited,
  onNotify,
}: {
  providers: ProviderSpec[];
  billing: BillingSettings;
  unlimitedBudget: boolean;
  usageSummary: UsageSummaryResponse | null;
  onChangeBilling: (next: BillingSettings) => void;
  onChangeUnlimited: (unlimited: boolean) => void;
  onNotify: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
}) {
  const { t } = useTranslation();
  const [fetchingPrices, setFetchingPrices] = useState(false);
  const [priceSources, setPriceSources] = useState<Record<string, string>>({});
  const currency = billing.currency ?? 'USD';
  const symbol = currency === 'CNY' ? '¥' : '$';

  const modelRows = providers.flatMap((p) =>
    p.models.map((m) => ({
      key: `${p.id}/${m.id}`,
      providerId: p.id,
      modelId: m.id,
      baseUrl: p.base_url,
      providerName: p.name || p.id,
      offPeakPricing: Boolean(m.off_peak_pricing),
    })),
  );
  const offPeakFlagByKey = new Map(modelRows.map((row) => [row.key, row.offPeakPricing]));

  function setModelPrice(modelKey: string, nextSpec: ModelPriceSpec) {
    onChangeBilling({
      ...billing,
      prices: {
        ...(billing.prices ?? {}),
        [modelKey]: nextSpec,
      },
    });
  }

  function updatePrice(modelKey: string, field: PriceRateField, raw: string) {
    const val = Math.max(0, Number(raw) || 0);
    const current = clonePriceSpec(billing.prices?.[modelKey]);
    setModelPrice(modelKey, { ...current, [field]: val });
  }

  function addTier(modelKey: string) {
    const current = clonePriceSpec(billing.prices?.[modelKey]);
    const existing = current.tiers ?? [];
    if (existing.length >= 16) return;
    const seed = existing.length > 0 ? existing[existing.length - 1] : current;
    const nextTiers: ModelPriceTierSpec[] = [
      ...existing,
      {
        min_context_tokens: nextTierThreshold(existing),
        input: seed.input ?? 0,
        cache_read: seed.cache_read ?? 0,
        cache_write: seed.cache_write ?? 0,
        output: seed.output ?? 0,
      },
    ].sort((a, b) => a.min_context_tokens - b.min_context_tokens);
    setModelPrice(modelKey, { ...current, tiers: nextTiers });
  }

  function removeTier(modelKey: string, tierIndex: number) {
    const current = clonePriceSpec(billing.prices?.[modelKey]);
    const nextTiers = (current.tiers ?? []).filter((_, idx) => idx !== tierIndex);
    setModelPrice(modelKey, {
      ...current,
      tiers: nextTiers,
    });
  }

  function updateTierThreshold(modelKey: string, tierIndex: number, raw: string) {
    const current = clonePriceSpec(billing.prices?.[modelKey]);
    const nextTiers = (current.tiers ?? []).map((tier, idx) =>
      idx === tierIndex
        ? {
            ...tier,
            min_context_tokens: Math.min(100_000_000, Math.max(1, Math.round(Number(raw) || 1))),
          }
        : tier,
    );
    setModelPrice(modelKey, { ...current, tiers: nextTiers });
  }

  function sortTiers(modelKey: string) {
    const current = clonePriceSpec(billing.prices?.[modelKey]);
    const existing = current.tiers ?? [];
    if (existing.length <= 1) return;
    const sorted = [...existing].sort((a, b) => a.min_context_tokens - b.min_context_tokens);
    const changed = sorted.some((tier, idx) => tier !== existing[idx]);
    if (changed) {
      setModelPrice(modelKey, { ...current, tiers: sorted });
    }
  }

  function updateTierPrice(modelKey: string, tierIndex: number, field: PriceRateField, raw: string) {
    const val = Math.max(0, Number(raw) || 0);
    const current = clonePriceSpec(billing.prices?.[modelKey]);
    const nextTiers = (current.tiers ?? []).map((tier, idx) =>
      idx === tierIndex ? { ...tier, [field]: val } : tier,
    );
    setModelPrice(modelKey, { ...current, tiers: nextTiers });
  }

  function ensureOffPeak(current: ModelPriceSpec): ModelOffPeakPriceSpec {
    const existing = cloneOffPeak(current.off_peak);
    if (existing) return existing;
    return {
      windows: [defaultUtcWindow()],
      input: current.input ?? 0,
      cache_read: current.cache_read ?? 0,
      cache_write: current.cache_write ?? 0,
      output: current.output ?? 0,
    };
  }

  function updateOffPeakPrice(modelKey: string, field: PriceRateField, raw: string) {
    const val = Math.max(0, Number(raw) || 0);
    const current = clonePriceSpec(billing.prices?.[modelKey]);
    const nextOffPeak = ensureOffPeak(current);
    setModelPrice(modelKey, {
      ...current,
      off_peak: { ...nextOffPeak, [field]: val },
    });
  }

  function updateOffPeakWindow(
    modelKey: string,
    winIdx: number,
    patch: Partial<UtcTimeWindowSpec>,
  ) {
    const current = clonePriceSpec(billing.prices?.[modelKey]);
    const nextOffPeak = ensureOffPeak(current);
    const nextWindows = (nextOffPeak.windows ?? [defaultUtcWindow()]).map((w, idx) =>
      idx === winIdx ? { ...w, ...patch } : w,
    );
    setModelPrice(modelKey, {
      ...current,
      off_peak: { ...nextOffPeak, windows: nextWindows },
    });
  }

  function normalizeOffPeakTimeOnBlur(
    modelKey: string,
    winIdx: number,
    field: 'start_utc' | 'end_utc',
  ) {
    const current = clonePriceSpec(billing.prices?.[modelKey]);
    const existing = current.off_peak;
    if (!existing?.windows?.[winIdx]) return;
    const raw = existing.windows[winIdx][field].trim();
    if (raw === '24:00') {
      updateOffPeakWindow(modelKey, winIdx, { [field]: '00:00' });
    }
  }

  function addOffPeakWindow(modelKey: string) {
    const current = clonePriceSpec(billing.prices?.[modelKey]);
    const nextOffPeak = ensureOffPeak(current);
    const existing = nextOffPeak.windows ?? [];
    if (existing.length >= 16) return;
    const hasWeekend = existing.some((w) => weekdayPresetOf(w.weekdays) === 'weekends');
    const added: UtcTimeWindowSpec = hasWeekend
      ? { start_utc: '00:00', end_utc: '01:00', weekdays: [...WORK_WEEKDAYS] }
      : { start_utc: '00:00', end_utc: '00:00', weekdays: [...WEEKEND_DAYS] };
    setModelPrice(modelKey, {
      ...current,
      off_peak: { ...nextOffPeak, windows: [...existing, added] },
    });
  }

  function removeOffPeakWindow(modelKey: string, winIdx: number) {
    const current = clonePriceSpec(billing.prices?.[modelKey]);
    const existing = cloneOffPeak(current.off_peak);
    if (!existing || !existing.windows || existing.windows.length <= 1) return;
    setModelPrice(modelKey, {
      ...current,
      off_peak: {
        ...existing,
        windows: existing.windows.filter((_, idx) => idx !== winIdx),
      },
    });
  }

  async function handleFillReferencePrices() {
    if (fetchingPrices) return;
    setFetchingPrices(true);
    try {
      const res = await api.fetchModelPrices({
        models: modelRows.map((row) => ({
          key: row.key,
          provider_id: row.providerId,
          model_id: row.modelId,
          base_url: row.baseUrl,
          off_peak_pricing: row.offPeakPricing,
        })),
        force_refresh: false,
      });
      const nextPrices: Record<string, ModelPriceSpec> = { ...(billing.prices ?? {}) };
      let tieredCount = 0;
      let offPeakCount = 0;
      for (const [key, spec] of Object.entries(res.prices ?? {})) {
        const cloned = clonePriceSpec(spec);
        const allowOffPeak = Boolean(offPeakFlagByKey.get(key));
        const resolvedOffPeak = allowOffPeak
          ? (cloned.off_peak ?? cloneOffPeak(billing.prices?.[key]?.off_peak))
          : null;
        nextPrices[key] = {
          input: cloned.input,
          cache_read: cloned.cache_read,
          cache_write: cloned.cache_write,
          output: cloned.output,
          tiers: cloned.tiers ?? [],
          off_peak: resolvedOffPeak,
        };
        if ((cloned.tiers?.length ?? 0) > 0) {
          tieredCount += 1;
        }
        if (allowOffPeak && cloned.off_peak) {
          offPeakCount += 1;
        }
      }
      setPriceSources(res.matched_sources ?? {});
      onChangeBilling({ ...billing, prices: nextPrices });
      const sourcesText = (res.sources ?? []).join(' / ');
      if ((res.matched_count ?? 0) > 0 && sourcesText) {
        const details: string[] = [];
        if (tieredCount > 0) {
          details.push(t('settings.fetchedDetailTiers', { count: tieredCount }));
        }
        if (offPeakCount > 0) {
          details.push(t('settings.fetchedDetailOffPeak', { count: offPeakCount }));
        }
        onNotify(
          'success',
          details.length > 0
            ? t('settings.fetchedApiPricesWithDetails', {
                matched: res.matched_count,
                total: modelRows.length,
                details: details.join(' · '),
                sources: sourcesText,
              })
            : t('settings.fetchedApiPrices', {
                matched: res.matched_count,
                total: modelRows.length,
                sources: sourcesText,
              }),
        );
      } else if ((res.matched_count ?? 0) > 0) {
        onNotify(
          'info',
          t('settings.fetchedFallbackPrices', {
            matched: res.matched_count,
            total: modelRows.length,
          }),
        );
      } else {
        onNotify('warning', t('settings.fetchedNoPrices'));
      }
    } catch {
      const nextPrices: Record<string, ModelPriceSpec> = { ...(billing.prices ?? {}) };
      let matched = 0;
      const fallbackSources: Record<string, string> = {};
      for (const row of modelRows) {
        if (REFERENCE_PRICES[row.key]) {
          const cloned = clonePriceSpec(REFERENCE_PRICES[row.key]);
          nextPrices[row.key] = {
            ...cloned,
            tiers: cloned.tiers ?? [],
            off_peak: row.offPeakPricing
              ? (cloned.off_peak ?? cloneOffPeak(billing.prices?.[row.key]?.off_peak))
              : null,
          };
          fallbackSources[row.key] = 'builtin';
          matched += 1;
        }
      }
      setPriceSources(fallbackSources);
      onChangeBilling({ ...billing, prices: nextPrices });
      onNotify(
        matched > 0 ? 'warning' : 'error',
        matched > 0
          ? t('settings.fetchedFallbackPrices', { matched, total: modelRows.length })
          : t('settings.fetchPricesFailed'),
      );
    } finally {
      setFetchingPrices(false);
    }
  }

  const previewBilling: BillingSettings = billing.prices
    ? {
        ...billing,
        prices: Object.fromEntries(
          Object.entries(billing.prices).map(([key, spec]) => [
            key,
            offPeakFlagByKey.get(key) === false && spec.off_peak
              ? { ...spec, off_peak: null }
              : spec,
          ]),
        ),
      }
    : billing;

  const est = estimateUsageSummaryCost(usageSummary, previewBilling);

  return (
    <div className="flex flex-col gap-4">
      {/* 7-Day Usage Ledger */}
      <section
        data-section="usage-ledger"
        className="rounded-[6px] border border-rule bg-bench p-5 grid grid-cols-1 md:grid-cols-4 gap-4 items-center"
      >
        <div>
          <h3 className="text-[13.5px] font-semibold text-ink-primary">{t('settings.ledgerTitle')}</h3>
          <p className="mt-1 text-[11.5px] text-ink-muted">{t('settings.ledgerDesc')}</p>
        </div>

        <div className="border-t border-rule pt-3 md:border-l md:border-t-0 md:pl-4 md:pt-0">
          <div className="text-[11.5px] text-ink-muted">{t('settings.ledgerTotal')}</div>
          <div className="mt-1 font-mono text-[18px] font-semibold text-ink-primary tabular-nums">
            {formatTokens(usageSummary?.total_tokens ?? 0)}
          </div>
          <div className="mt-0.5 font-mono text-[11px] text-ink-muted">
            {t('settings.ledgerTotalSub', {
              in: formatTokens(usageSummary?.total_input_tokens ?? 0),
              out: formatTokens(usageSummary?.output_tokens ?? 0),
              runs: usageSummary?.runs_counted ?? 0,
            })}
          </div>
        </div>

        <div className="border-t border-rule pt-3 md:border-l md:border-t-0 md:pl-4 md:pt-0">
          <div className="text-[11.5px] text-ink-muted">{t('settings.ledgerCache')}</div>
          <div className="mt-1 font-mono text-[18px] font-semibold text-patina tabular-nums">
            {usageSummary?.cache_hit_ratio != null ? formatPercent(usageSummary.cache_hit_ratio) : '—'}
          </div>
          <div className="mt-0.5 font-mono text-[11px] text-ink-muted">
            {(usageSummary?.cache_read_input_tokens ?? 0) > 0
              ? t('settings.ledgerCacheSub', {
                  tokens: formatTokens(usageSummary?.cache_read_input_tokens ?? 0),
                })
              : t('settings.ledgerNoCache')}
          </div>
        </div>

        <div className="border-t border-rule pt-3 md:border-l md:border-t-0 md:pl-4 md:pt-0">
          <div className="text-[11.5px] text-ink-muted">{t('settings.ledgerCost')}</div>
          <div className="mt-1 font-mono text-[18px] font-semibold text-ink-primary tabular-nums">
            {est.totalUsd != null ? formatMoney(est.totalUsd, currency) : t('settings.ledgerUnpriced')}
          </div>
          <div className="mt-0.5 font-mono text-[11px] text-ink-muted">
            {est.cacheSavedUsd != null && est.cacheSavedUsd > 0
              ? t('settings.ledgerSaved', { amount: formatMoney(est.cacheSavedUsd, currency) })
              : '—'}
          </div>
        </div>
      </section>

      {/* Default Budget & Circuit Breakers */}
      <section
        data-section="default-budget"
        className="rounded-[6px] border border-rule bg-bench p-5 flex flex-col gap-4"
      >
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h3 className="text-[14px] font-semibold text-ink-primary">{t('settings.budgetTitle')}</h3>
            <p className="mt-0.5 text-[11.5px] text-ink-muted">{t('settings.budgetDesc')}</p>
          </div>
          <div className="flex items-center gap-2.5 text-[12px] text-ink-secondary">
            <span>{t('settings.unlimitedToggle')}</span>
            <Switch
              checked={unlimitedBudget}
              onCheckedChange={onChangeUnlimited}
              aria-label={t('settings.unlimitedToggle')}
            />
          </div>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          <div className="flex flex-col gap-1.5">
            <label className="text-[11.5px] text-ink-muted">{t('settings.defaultHours')}</label>
            <div className="relative">
              <Input
                type="number"
                step="0.5"
                min="0.5"
                disabled={unlimitedBudget}
                value={billing.default_max_hours}
                onChange={(e) =>
                  onChangeBilling({
                    ...billing,
                    default_max_hours: Math.max(0.5, Number(e.target.value) || 4),
                  })
                }
                className="font-mono pr-14"
              />
              <span className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-[11.5px] text-ink-muted">
                {t('settings.hoursUnit')}
              </span>
            </div>
            <span className="text-[11px] text-ink-muted">{t('settings.defaultHoursHint')}</span>
          </div>

          <div className="flex flex-col gap-1.5">
            <label className="text-[11.5px] text-ink-muted">{t('settings.defaultTokens')}</label>
            <div className="relative">
              <Input
                type="number"
                step="500000"
                min="1000"
                disabled={unlimitedBudget}
                value={billing.default_max_tokens}
                onChange={(e) =>
                  onChangeBilling({
                    ...billing,
                    default_max_tokens: Math.max(1000, Math.round(Number(e.target.value) || 5000000)),
                  })
                }
                className="font-mono pr-16"
              />
              <span className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 font-mono text-[11px] text-ink-muted">
                Tokens
              </span>
            </div>
            <span className="text-[11px] text-ink-muted">{t('settings.defaultTokensHint')}</span>
          </div>

          <div className="flex flex-col gap-1.5">
            <label className="text-[11.5px] text-ink-muted">{t('settings.softAlert')}</label>
            <div className="relative">
              <Input
                type="number"
                step="1"
                min="0"
                value={billing.soft_alert_usd ?? 0}
                onChange={(e) =>
                  onChangeBilling({
                    ...billing,
                    soft_alert_usd: Math.max(0, Number(e.target.value) || 0),
                  })
                }
                className="font-mono pr-12"
              />
              <span className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 font-mono text-[11px] text-ink-muted">
                USD
              </span>
            </div>
            <span className="text-[11px] text-ink-muted">{t('settings.softAlertHint')}</span>
          </div>
        </div>
      </section>

      {/* Model Pricing Table */}
      <section
        data-section="model-pricing"
        className="rounded-[6px] border border-rule bg-bench p-5 flex flex-col gap-4"
      >
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h3 className="text-[14px] font-semibold text-ink-primary">
              {t('settings.pricingTitle', { currency })}
            </h3>
            <p className="mt-0.5 text-[11.5px] text-ink-muted">{t('settings.pricingDesc')}</p>
          </div>
          <div className="flex items-center gap-2">
            <Button
              size="sm"
              disabled={fetchingPrices || modelRows.length === 0}
              onClick={() => void handleFillReferencePrices()}
            >
              <RefreshCw className={`h-3.5 w-3.5 ${fetchingPrices ? 'animate-spin' : ''}`} />
              {fetchingPrices ? t('settings.fetchingPrices') : t('settings.fillReferencePrices')}
            </Button>
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left text-[12px] border-collapse">
            <thead>
              <tr className="border-b border-rule text-[11px] text-ink-muted">
                <th className="py-2 pr-3 font-medium">{t('settings.priceModel')}</th>
                <th className="py-2 pr-3 font-medium">{t('settings.priceInput')}</th>
                <th className="py-2 pr-3 font-medium">{t('settings.priceCacheRead')}</th>
                <th className="py-2 pr-3 font-medium">{t('settings.priceCacheWrite')}</th>
                <th className="py-2 font-medium">{t('settings.priceOutput')}</th>
              </tr>
            </thead>
            <tbody>
              {modelRows.map((row, rowIdx) => {
                const p = billing.prices?.[row.key] ?? {
                  input: 0,
                  cache_read: 0,
                  cache_write: 0,
                  output: 0,
                  tiers: [],
                  off_peak: null,
                };
                const tiers = p.tiers ?? [];
                const distinctThresholds = Array.from(
                  new Set(tiers.map((tier) => tier.min_context_tokens)),
                ).sort((a, b) => a - b);
                const thresholdCounts = new Map<number, number>();
                for (const tier of tiers) {
                  thresholdCounts.set(
                    tier.min_context_tokens,
                    (thresholdCounts.get(tier.min_context_tokens) ?? 0) + 1,
                  );
                }

                const offPeak = p.off_peak ?? null;
                const displayOffPeakWindows =
                  offPeak?.windows && offPeak.windows.length > 0
                    ? offPeak.windows
                    : [defaultUtcWindow()];
                const hasInvalidOffPeakTime =
                  offPeak != null &&
                  displayOffPeakWindows.some(
                    (w) => parseUtcMinutes(w.start_utc) === null || parseUtcMinutes(w.end_utc) === null,
                  );

                return (
                  <Fragment key={row.key}>
                    <tr className={rowIdx > 0 ? 'border-t border-rule' : undefined}>
                      <td className="py-2.5 pr-4 align-middle">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-mono font-semibold text-ink-primary">{row.modelId}</span>
                          {distinctThresholds.length > 0 && (
                            <span className="rounded-[3px] border border-rule bg-canvas px-1.5 py-0 font-mono text-[10px] text-ink-secondary">
                              {t('settings.priceTierBaseBadge', {
                                tokens: formatContextThreshold(distinctThresholds[0]),
                              })}
                            </span>
                          )}
                          {row.offPeakPricing && (
                            <span className="rounded-[3px] border border-brass-rule bg-brass-tint px-1.5 py-0 font-mono text-[10px] text-brass">
                              {t('settings.offPeakTag')}
                            </span>
                          )}
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px] text-ink-muted">
                          <span>{row.providerName}</span>
                          {priceSources[row.key] && (
                            <span className="rounded-[3px] border border-patina-rule bg-patina-tint px-1.5 py-0 font-mono text-[10px] text-patina">
                              {priceSources[row.key]}
                            </span>
                          )}
                          {tiers.length < 16 && (
                            <button
                              type="button"
                              onClick={() => addTier(row.key)}
                              className="inline-flex items-center gap-0.5 rounded-[3px] border border-rule bg-canvas px-1.5 py-0 text-[10.5px] text-ink-secondary hover:border-patina-rule hover:text-patina transition-colors"
                            >
                              <Plus className="h-2.5 w-2.5" />
                              {t('settings.addPriceTier')}
                            </button>
                          )}
                        </div>
                      </td>
                      {PRICE_FIELDS.map((field) => (
                        <td key={field} className="py-2.5 pr-3 last:pr-0">
                          <div className="relative min-w-[110px]">
                            <span className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 font-mono text-[11.5px] text-ink-muted">
                              {symbol}
                            </span>
                            <Input
                              type="number"
                              step="any"
                              min="0"
                              value={p[field] ?? 0}
                              onChange={(e) => updatePrice(row.key, field, e.target.value)}
                              className="font-mono pl-6 text-right"
                            />
                          </div>
                        </td>
                      ))}
                    </tr>

                    {tiers.map((tier, tIdx) => {
                      const isDuplicate = (thresholdCounts.get(tier.min_context_tokens) ?? 0) > 1;
                      const pos = distinctThresholds.indexOf(tier.min_context_tokens);
                      const nextThreshold =
                        pos >= 0 && pos < distinctThresholds.length - 1
                          ? distinctThresholds[pos + 1]
                          : null;
                      const rangeLabel = nextThreshold
                        ? t('settings.priceTierRange', {
                            min: formatContextThreshold(tier.min_context_tokens),
                            max: formatContextThreshold(nextThreshold),
                          })
                        : t('settings.priceTierAbove', {
                            min: formatContextThreshold(tier.min_context_tokens),
                          });

                      return (
                        <tr
                          key={`${row.key}-tier-${tIdx}`}
                          data-price-tier={`${row.key}:${tier.min_context_tokens}`}
                          className="border-t border-rule/45 bg-canvas/45"
                        >
                          <td className="py-2 pl-4 pr-4 align-middle">
                            <div className="flex items-center gap-1.5">
                              <CornerDownRight
                                className="h-3.5 w-3.5 shrink-0 text-ink-muted"
                                aria-hidden="true"
                              />
                              <span className="font-mono text-[11px] text-ink-muted select-none">&gt;</span>
                              <Input
                                type="number"
                                step="1000"
                                min="1"
                                aria-label={t('settings.priceTierThresholdAria', { model: row.modelId })}
                                value={tier.min_context_tokens}
                                onChange={(e) => updateTierThreshold(row.key, tIdx, e.target.value)}
                                onBlur={() => sortTiers(row.key)}
                                className={cn(
                                  'h-7 w-[112px] px-2 font-mono text-[11.5px] tabular-nums',
                                  isDuplicate && 'border-oxide focus:border-oxide',
                                )}
                              />
                              <button
                                type="button"
                                onClick={() => removeTier(row.key, tIdx)}
                                aria-label={t('settings.removePriceTier')}
                                title={t('settings.removePriceTier')}
                                className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-[3px] border border-transparent text-ink-muted hover:border-oxide-rule hover:bg-oxide-tint hover:text-oxide-text transition-colors"
                              >
                                <X className="h-3.5 w-3.5" />
                              </button>
                            </div>
                            <div className="mt-0.5 pl-5 font-mono text-[10.5px]">
                              {isDuplicate ? (
                                <span className="text-oxide-text">{t('settings.priceTierDuplicate')}</span>
                              ) : (
                                <span className="text-ink-muted">{rangeLabel}</span>
                              )}
                            </div>
                          </td>
                          {PRICE_FIELDS.map((field) => (
                            <td key={field} className="py-2 pr-3 last:pr-0">
                              <div className="relative min-w-[110px]">
                                <span className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 font-mono text-[11px] text-ink-muted">
                                  {symbol}
                                </span>
                                <Input
                                  type="number"
                                  step="any"
                                  min="0"
                                  value={tier[field] ?? 0}
                                  onChange={(e) => updateTierPrice(row.key, tIdx, field, e.target.value)}
                                  className="h-8 font-mono pl-6 text-right text-[12px]"
                                />
                              </div>
                            </td>
                          ))}
                        </tr>
                      );
                    })}

                    {row.offPeakPricing && (
                      <tr
                        data-off-peak-row={row.key}
                        className="border-t border-brass-rule/45 bg-brass-tint/20"
                      >
                        <td className="py-2.5 pl-4 pr-4 align-top">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <Clock className="h-3.5 w-3.5 shrink-0 text-brass" aria-hidden="true" />
                            <span className="text-[11.5px] font-medium text-brass">
                              {t('settings.offPeakRowTitle')}
                            </span>
                            {displayOffPeakWindows.length < 16 && (
                              <button
                                type="button"
                                onClick={() => addOffPeakWindow(row.key)}
                                className="inline-flex items-center gap-0.5 rounded-[3px] border border-brass-rule/70 bg-canvas px-1.5 py-0 text-[10.5px] text-ink-secondary hover:border-brass hover:text-brass transition-colors"
                              >
                                <Plus className="h-2.5 w-2.5" />
                                {t('settings.offPeakAddWindow')}
                              </button>
                            )}
                          </div>

                          <div className="mt-1.5 flex flex-col gap-1.5">
                            {displayOffPeakWindows.map((win, wIdx) => {
                              const startInvalid =
                                offPeak != null && parseUtcMinutes(win.start_utc) === null;
                              const endInvalid =
                                offPeak != null && parseUtcMinutes(win.end_utc) === null;
                              const preset = weekdayPresetOf(win.weekdays);
                              return (
                                <div
                                  key={`${row.key}-op-win-${wIdx}`}
                                  data-off-peak-window={`${row.key}:${wIdx}`}
                                  className="flex items-center gap-1"
                                >
                                  <Input
                                    type="text"
                                    inputMode="numeric"
                                    maxLength={5}
                                    placeholder="14:00"
                                    aria-label={t('settings.offPeakStartAria', { model: row.modelId })}
                                    value={win.start_utc}
                                    onChange={(e) =>
                                      updateOffPeakWindow(row.key, wIdx, { start_utc: e.target.value })
                                    }
                                    onBlur={() => normalizeOffPeakTimeOnBlur(row.key, wIdx, 'start_utc')}
                                    className={cn(
                                      'h-7 w-[58px] px-1.5 text-center font-mono text-[11px] tabular-nums',
                                      startInvalid && 'border-oxide focus:border-oxide',
                                    )}
                                  />
                                  <span className="font-mono text-[11px] text-ink-muted select-none">–</span>
                                  <Input
                                    type="text"
                                    inputMode="numeric"
                                    maxLength={5}
                                    placeholder="00:00"
                                    aria-label={t('settings.offPeakEndAria', { model: row.modelId })}
                                    value={win.end_utc}
                                    onChange={(e) =>
                                      updateOffPeakWindow(row.key, wIdx, { end_utc: e.target.value })
                                    }
                                    onBlur={() => normalizeOffPeakTimeOnBlur(row.key, wIdx, 'end_utc')}
                                    className={cn(
                                      'h-7 w-[58px] px-1.5 text-center font-mono text-[11px] tabular-nums',
                                      endInvalid && 'border-oxide focus:border-oxide',
                                    )}
                                  />
                                  <Select
                                    aria-label={t('settings.offPeakDaysAria', { model: row.modelId })}
                                    value={preset}
                                    onChange={(e) =>
                                      updateOffPeakWindow(row.key, wIdx, {
                                        weekdays: weekdaysForPreset(e.target.value, win.weekdays),
                                      })
                                    }
                                    className="h-7 w-[78px] px-1.5 text-[11px]"
                                  >
                                    <option value="daily">{t('settings.offPeakDaysDaily')}</option>
                                    <option value="weekdays">{t('settings.offPeakDaysWeekdays')}</option>
                                    <option value="weekends">{t('settings.offPeakDaysWeekends')}</option>
                                    {preset === 'custom' && (
                                      <option value="custom">
                                        {t('settings.offPeakDaysCustom', {
                                          days: (win.weekdays ?? []).join(','),
                                        })}
                                      </option>
                                    )}
                                  </Select>
                                  {displayOffPeakWindows.length > 1 && (
                                    <button
                                      type="button"
                                      onClick={() => removeOffPeakWindow(row.key, wIdx)}
                                      aria-label={t('settings.offPeakRemoveWindow')}
                                      title={t('settings.offPeakRemoveWindow')}
                                      className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-[3px] border border-transparent text-ink-muted hover:border-oxide-rule hover:bg-oxide-tint hover:text-oxide-text transition-colors"
                                    >
                                      <X className="h-3.5 w-3.5" />
                                    </button>
                                  )}
                                </div>
                              );
                            })}
                          </div>

                          <div className="mt-1 text-[10.5px]">
                            {hasInvalidOffPeakTime ? (
                              <span className="text-oxide-text">{t('settings.offPeakInvalidTimeHint')}</span>
                            ) : offPeak == null ? (
                              <span className="text-ink-muted">{t('settings.offPeakUnconfiguredHint')}</span>
                            ) : (
                              <span className="font-mono text-ink-muted">{t('settings.offPeakActiveHint')}</span>
                            )}
                          </div>
                        </td>
                        {PRICE_FIELDS.map((field) => (
                          <td key={field} className="py-2.5 pr-3 last:pr-0 align-top">
                            <div className="relative min-w-[110px]">
                              <span className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 font-mono text-[11px] text-ink-muted">
                                {symbol}
                              </span>
                              <Input
                                type="number"
                                step="any"
                                min="0"
                                placeholder="—"
                                value={offPeak ? (offPeak[field] ?? 0) : ''}
                                onChange={(e) => updateOffPeakPrice(row.key, field, e.target.value)}
                                className="h-8 font-mono pl-6 text-right text-[12px]"
                              />
                            </div>
                          </td>
                        ))}
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>

        <p className="text-[11.5px] text-ink-muted">{t('settings.pricingNote')}</p>
      </section>
    </div>
  );
}
