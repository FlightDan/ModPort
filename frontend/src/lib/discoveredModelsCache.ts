const STORAGE_KEY = 'modport.discoveredModels.v1';

export interface DiscoveredModelsEntry {
  baseUrl: string;
  apiType: string;
  models: string[];
}

export type DiscoveredModelsCache = Record<string, DiscoveredModelsEntry>;

export function normalizeProviderBaseUrl(url: string): string {
  return (url || '').trim().replace(/\/+$/, '');
}

export function loadDiscoveredModelsCache(): DiscoveredModelsCache {
  if (typeof window === 'undefined') return {};
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const out: DiscoveredModelsCache = {};
    for (const [providerId, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (!providerId || !value || typeof value !== 'object' || Array.isArray(value)) continue;
      const entry = value as Record<string, unknown>;
      if (
        typeof entry.baseUrl !== 'string' ||
        typeof entry.apiType !== 'string' ||
        !Array.isArray(entry.models)
      ) {
        continue;
      }
      const models = entry.models.filter(
        (item): item is string => typeof item === 'string' && item.length > 0,
      );
      out[providerId] = {
        baseUrl: normalizeProviderBaseUrl(entry.baseUrl),
        apiType: entry.apiType,
        models,
      };
    }
    return out;
  } catch {
    return {};
  }
}

export function saveDiscoveredModelsCache(cache: DiscoveredModelsCache): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(cache));
  } catch {
    // Ignore storage quota / private-mode restrictions
  }
}

export function getCachedDiscoveredModels(
  cache: DiscoveredModelsCache,
  provider: { id: string; base_url: string; api_type: string },
): string[] {
  const entry = cache[provider.id];
  if (!entry) return [];
  if (
    entry.baseUrl !== normalizeProviderBaseUrl(provider.base_url) ||
    entry.apiType !== provider.api_type
  ) {
    return [];
  }
  return entry.models;
}
