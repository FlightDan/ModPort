import type {
  BillingSettings,
  ModelPriceSpec,
  RunDetail,
  UsageSummaryResponse,
  UtcTimeWindowSpec,
} from '../api/types';

export const USD_TO_CNY = 7.25;

export const REFERENCE_PRICES: Record<string, ModelPriceSpec> = {
  'openai/gpt-5.4': {
    input: 2.5,
    cache_read: 0.25,
    cache_write: 2.5,
    output: 15.0,
    tiers: [
      {
        min_context_tokens: 272_000,
        input: 5.0,
        cache_read: 0.5,
        cache_write: 5.0,
        output: 22.5,
      },
    ],
  },
  'openai/gpt-5.4-mini': { input: 0.4, cache_read: 0.1, cache_write: 0.4, output: 1.6 },
  'openai/gpt-5': { input: 1.25, cache_read: 0.125, cache_write: 1.25, output: 10.0 },
  'openai/gpt-5-mini': { input: 0.25, cache_read: 0.025, cache_write: 0.25, output: 2.0 },
  'anthropic/claude-sonnet-4-6': { input: 3.0, cache_read: 0.3, cache_write: 3.75, output: 15.0 },
  'anthropic/claude-opus-4-6': { input: 15.0, cache_read: 1.5, cache_write: 18.75, output: 75.0 },
  'bailian/qwen3-coder': { input: 0.0, cache_read: 0.0, cache_write: 0.0, output: 0.0 },
};

export function formatTokens(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
  const abs = Math.abs(value);
  if (abs >= 1_000_000) return `${(value / 1_000_000).toFixed(2)}M`;
  if (abs >= 1_000) return `${(value / 1_000).toFixed(1)}k`;
  return String(Math.round(value));
}

export function formatInteger(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
  return Math.round(value).toLocaleString('en-US');
}

export function formatContextThreshold(tokens: number | null | undefined): string {
  if (typeof tokens !== 'number' || !Number.isFinite(tokens) || tokens <= 0) return '—';
  const rounded = Math.round(tokens);
  if (rounded >= 1_000_000 && rounded % 100_000 === 0) {
    const m = rounded / 1_000_000;
    return `${Number.isInteger(m) ? m : m.toFixed(1)}M`;
  }
  if (rounded >= 1_000 && rounded % 1_000 === 0) {
    return `${rounded / 1_000}k`;
  }
  return formatInteger(rounded);
}

export function formatDuration(seconds: number | null | undefined): string {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return '00:00:00';
  const total = Math.floor(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  return [h, m, s].map((v) => String(v).padStart(2, '0')).join(':');
}

export function formatBytes(bytes: number | null | undefined): string {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function formatTransferRate(bps: number | null | undefined): string {
  if (typeof bps !== 'number' || !Number.isFinite(bps) || bps < 0) return '—';
  if (bps < 1024) return `${Math.round(bps)} B/s`;
  if (bps < 1024 * 1024) return `${(bps / 1024).toFixed(1)} KB/s`;
  return `${(bps / (1024 * 1024)).toFixed(2)} MB/s`;
}

export function formatShortElapsed(seconds: number | null | undefined): string {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return '00:00';
  const total = Math.floor(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) {
    return [h, m, s].map((v) => String(v).padStart(2, '0')).join(':');
  }
  return [m, s].map((v) => String(v).padStart(2, '0')).join(':');
}

export function formatClock(epochSeconds: number | null | undefined): string {
  if (typeof epochSeconds !== 'number' || !Number.isFinite(epochSeconds) || epochSeconds <= 0) {
    return '--:--:--';
  }
  const d = new Date(epochSeconds * 1000);
  return [d.getHours(), d.getMinutes(), d.getSeconds()]
    .map((v) => String(v).padStart(2, '0'))
    .join(':');
}

export function formatPercent(ratio: number | null | undefined): string {
  if (typeof ratio !== 'number' || !Number.isFinite(ratio)) return '—';
  return `${(ratio * 100).toFixed(1)}%`;
}

export function formatMoney(amountUsd: number | null | undefined, currency: 'USD' | 'CNY' = 'USD'): string {
  if (typeof amountUsd !== 'number' || !Number.isFinite(amountUsd)) return '—';
  const symbol = currency === 'CNY' ? '¥' : '$';
  const value = currency === 'CNY' ? amountUsd * USD_TO_CNY : amountUsd;
  return `${symbol}${value.toFixed(2)}`;
}

export function lookupPrice(
  modelId: string | null | undefined,
  prices: Record<string, ModelPriceSpec> | undefined,
): ModelPriceSpec | null {
  if (!modelId || !prices) return null;
  if (prices[modelId]) return prices[modelId];
  const suffix = modelId.includes('/') ? modelId.split('/').slice(1).join('/') : modelId;
  for (const [k, v] of Object.entries(prices)) {
    if (k === suffix || k.endsWith('/' + suffix)) return v;
  }
  return null;
}

const UTC_HM_RE = /^([01]\d|2[0-3]):([0-5]\d)$|^24:00$/;

export function parseUtcMinutes(hm: string | null | undefined): number | null {
  if (typeof hm !== 'string') return null;
  const trimmed = hm.trim();
  if (!UTC_HM_RE.test(trimmed)) return null;
  if (trimmed === '24:00') return 0;
  const [hStr, mStr] = trimmed.split(':');
  return Number(hStr) * 60 + Number(mStr);
}

export function isUtcTimeInOffPeak(
  windows: readonly UtcTimeWindowSpec[] | undefined,
  epochSeconds: number | null | undefined,
): boolean {
  if (!windows || windows.length === 0) return false;
  if (typeof epochSeconds !== 'number' || !Number.isFinite(epochSeconds) || epochSeconds <= 0) {
    return false;
  }
  const d = new Date(epochSeconds * 1000);
  const minuteOfDay = d.getUTCHours() * 60 + d.getUTCMinutes();
  const isoWeekday = d.getUTCDay() === 0 ? 7 : d.getUTCDay();
  const prevIsoWeekday = isoWeekday === 1 ? 7 : isoWeekday - 1;

  for (const win of windows) {
    const startMin = parseUtcMinutes(win.start_utc);
    const endMin = parseUtcMinutes(win.end_utc);
    if (startMin === null || endMin === null) continue;
    const days = win.weekdays && win.weekdays.length > 0 ? win.weekdays : [1, 2, 3, 4, 5, 6, 7];
    if (startMin === endMin) {
      if (days.includes(isoWeekday)) return true;
    } else if (startMin < endMin) {
      if (days.includes(isoWeekday) && minuteOfDay >= startMin && minuteOfDay < endMin) {
        return true;
      }
    } else if (endMin === 0) {
      if (days.includes(isoWeekday) && minuteOfDay >= startMin) {
        return true;
      }
    } else {
      if (
        (days.includes(isoWeekday) && minuteOfDay >= startMin) ||
        (days.includes(prevIsoWeekday) && minuteOfDay < endMin)
      ) {
        return true;
      }
    }
  }
  return false;
}

export interface ResolvedPriceRate {
  input: number;
  cache_read: number;
  cache_write: number;
  output: number;
}

export function resolvePriceForContext(
  price: ModelPriceSpec,
  contextTokens?: number | null,
  timestampSeconds?: number | null,
): ResolvedPriceRate {
  if (
    price.off_peak &&
    isUtcTimeInOffPeak(price.off_peak.windows, timestampSeconds)
  ) {
    return {
      input: price.off_peak.input ?? 0,
      cache_read: price.off_peak.cache_read ?? 0,
      cache_write: price.off_peak.cache_write ?? 0,
      output: price.off_peak.output ?? 0,
    };
  }
  let active: ResolvedPriceRate = {
    input: price.input ?? 0,
    cache_read: price.cache_read ?? 0,
    cache_write: price.cache_write ?? 0,
    output: price.output ?? 0,
  };
  if (
    contextTokens == null ||
    !Number.isFinite(contextTokens) ||
    contextTokens <= 0 ||
    !Array.isArray(price.tiers) ||
    price.tiers.length === 0
  ) {
    return active;
  }
  const sorted = [...price.tiers].sort((a, b) => a.min_context_tokens - b.min_context_tokens);
  for (const tier of sorted) {
    if (contextTokens > tier.min_context_tokens) {
      active = {
        input: tier.input ?? 0,
        cache_read: tier.cache_read ?? 0,
        cache_write: tier.cache_write ?? 0,
        output: tier.output ?? 0,
      };
    }
  }
  return active;
}

export interface CostEstimate {
  totalUsd: number | null;
  cacheSavedUsd: number | null;
}

export function estimateRunCost(run: RunDetail | null | undefined, billing: BillingSettings | null | undefined): CostEstimate {
  if (!run || !billing?.prices) return { totalUsd: null, cacheSavedUsd: null };
  const bd = run.budget?.token_breakdown;
  const defaultModel = run.model_policy?.default?.model;
  const price = lookupPrice(defaultModel, billing.prices);
  if (!price || !bd) return { totalUsd: null, cacheSavedUsd: null };
  const inTok = bd.input_tokens ?? 0;
  const cacheRead = bd.cache_read_input_tokens ?? 0;
  const cacheWrite = bd.cache_creation_input_tokens ?? 0;
  const outTok = bd.output_tokens ?? 0;
  const totalIn = bd.total_input_tokens ?? inTok + cacheRead + cacheWrite;
  const roleTurns = (run.token_by_role ?? []).reduce((acc, r) => acc + (r.model_turns ?? 0), 0);
  const modelTurns = (bd.model_turns ?? 0) > 0 ? (bd.model_turns ?? 0) : roleTurns;
  const avgContext = modelTurns > 0 && totalIn > 0 ? totalIn / modelTurns : null;
  const createdAt = typeof run.created_at === 'number' && Number.isFinite(run.created_at) ? run.created_at : null;
  const updatedAt = typeof run.updated_at === 'number' && Number.isFinite(run.updated_at) ? run.updated_at : null;
  const refTimestamp =
    createdAt != null && updatedAt != null && updatedAt >= createdAt
      ? (createdAt + updatedAt) / 2
      : (createdAt ?? updatedAt);
  const rate = resolvePriceForContext(price, avgContext, refTimestamp);
  const totalUsd =
    (inTok / 1_000_000) * rate.input +
    (cacheRead / 1_000_000) * rate.cache_read +
    (cacheWrite / 1_000_000) * rate.cache_write +
    (outTok / 1_000_000) * rate.output;
  const cacheSavedUsd = cacheRead > 0 && rate.input > rate.cache_read ? (cacheRead / 1_000_000) * (rate.input - rate.cache_read) : 0;
  return { totalUsd, cacheSavedUsd };
}

export function estimateUsageSummaryCost(
  usage: UsageSummaryResponse | null | undefined,
  billing: BillingSettings | null | undefined,
): CostEstimate {
  if (!usage || !billing?.prices) return { totalUsd: null, cacheSavedUsd: null };
  let totalUsd = 0;
  let savedUsd = 0;
  let pricedAny = false;

  if (Array.isArray(usage.by_run) && usage.by_run.length > 0) {
    for (const runBucket of usage.by_run) {
      const price = lookupPrice(runBucket.model, billing.prices);
      if (!price) continue;
      pricedAny = true;
      const inTok = runBucket.input_tokens ?? 0;
      const cacheRead = runBucket.cache_read_input_tokens ?? 0;
      const cacheWrite = runBucket.cache_creation_input_tokens ?? 0;
      const outTok = runBucket.output_tokens ?? 0;
      const totalIn = inTok + cacheRead + cacheWrite;
      const turns = runBucket.model_turns ?? 0;
      const avgContext = turns > 0 && totalIn > 0 ? totalIn / turns : null;
      const rate = resolvePriceForContext(price, avgContext, runBucket.created_at ?? null);
      totalUsd +=
        (inTok / 1_000_000) * rate.input +
        (cacheRead / 1_000_000) * rate.cache_read +
        (cacheWrite / 1_000_000) * rate.cache_write +
        (outTok / 1_000_000) * rate.output;
      if (cacheRead > 0 && rate.input > rate.cache_read) {
        savedUsd += (cacheRead / 1_000_000) * (rate.input - rate.cache_read);
      }
    }
    return pricedAny ? { totalUsd, cacheSavedUsd: savedUsd } : { totalUsd: null, cacheSavedUsd: null };
  }

  if (!usage.by_model) return { totalUsd: null, cacheSavedUsd: null };
  for (const [modelId, bucket] of Object.entries(usage.by_model)) {
    const price = lookupPrice(modelId, billing.prices);
    if (!price) continue;
    pricedAny = true;
    const inTok = bucket.input_tokens ?? 0;
    const cacheRead = bucket.cache_read_input_tokens ?? 0;
    const cacheWrite = bucket.cache_creation_input_tokens ?? 0;
    const outTok = bucket.output_tokens ?? 0;
    const totalIn = inTok + cacheRead + cacheWrite;
    const turns = bucket.model_turns ?? 0;
    const avgContext = turns > 0 && totalIn > 0 ? totalIn / turns : null;
    const rate = resolvePriceForContext(price, avgContext, null);
    totalUsd +=
      (inTok / 1_000_000) * rate.input +
      (cacheRead / 1_000_000) * rate.cache_read +
      (cacheWrite / 1_000_000) * rate.cache_write +
      (outTok / 1_000_000) * rate.output;
    if (cacheRead > 0 && rate.input > rate.cache_read) {
      savedUsd += (cacheRead / 1_000_000) * (rate.input - rate.cache_read);
    }
  }
  return pricedAny ? { totalUsd, cacheSavedUsd: savedUsd } : { totalUsd: null, cacheSavedUsd: null };
}

export function safeContributionUrl(value: string | null | undefined): string | null {
  if (typeof value !== 'string') return null;
  try {
    const u = new URL(value);
    const wikiPath = '/FlightDan/modport-wiki-for-agents';
    if (
      u.protocol !== 'https:' ||
      u.hostname !== 'github.com' ||
      u.port ||
      u.username ||
      u.password ||
      u.search ||
      u.hash
    ) {
      return null;
    }
    if (
      u.pathname === '/login/device' ||
      u.pathname === wikiPath ||
      new RegExp('^' + wikiPath + '/pull/[1-9][0-9]*$').test(u.pathname)
    ) {
      return u.href;
    }
    return null;
  } catch {
    return null;
  }
}

export function generateUuidHex(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID().replace(/-/g, '');
  }
  const bytes = new Uint8Array(16);
  for (let i = 0; i < 16; i += 1) {
    bytes[i] = Math.floor(Math.random() * 256);
  }
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}
