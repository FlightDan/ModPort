import { Plus } from 'lucide-react';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api } from '../../api/client';
import type {
  BillingSettings,
  BootstrapResponse,
  Capabilities,
  GitInstallStatus,
  JavaInstallStatus,
  ModelConfig,
  PreferencesSettings,
  ProviderSpec,
  RemoteMonitorStatus,
  UpdateStatus,
  UsageSummaryResponse,
} from '../../api/types';
import {
  canonicalizeModelId,
  findInvalidModelRefs,
  reconcileModelConfig,
  rewriteModelReferences,
} from '../../lib/modelSettings';
import { StageOverridesModal } from '../Modals/AllModals';
import { Button, StatusPill, cn } from '../ui/Primitives';
import { BillingTab } from './BillingTab';
import { EnvironmentTab } from './EnvironmentTab';
import { ProvidersTab, type ProviderChangeMeta } from './ProvidersTab';
import { RolesTab } from './RolesTab';

export type SettingsTabId = 'providers' | 'roles' | 'billing' | 'environment';

export function SettingsView({
  bootstrap,
  capabilities,
  locale,
  updateStatus,
  javaInstall,
  onJavaInstallChange,
  gitInstall,
  onGitInstallChange,
  activeTab,
  onChangeTab,
  onSetLocale,
  onCheckUpdates,
  onRefreshBootstrap,
  onNotify,
}: {
  bootstrap: BootstrapResponse | null;
  capabilities: Capabilities;
  locale: 'zh-CN' | 'en';
  updateStatus: UpdateStatus;
  javaInstall?: JavaInstallStatus | null;
  onJavaInstallChange?: (next: JavaInstallStatus) => void;
  gitInstall?: GitInstallStatus | null;
  onGitInstallChange?: (next: GitInstallStatus) => void;
  activeTab?: SettingsTabId;
  onChangeTab?: (tab: SettingsTabId) => void;
  onSetLocale: (lang: 'zh-CN' | 'en') => void;
  onCheckUpdates: () => Promise<void>;
  onRefreshBootstrap: () => Promise<void>;
  onNotify: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
}) {
  const { t } = useTranslation();
  const [internalTab, setInternalTab] = useState<SettingsTabId>('providers');
  const tab = activeTab ?? internalTab;
  const setTab = (next: SettingsTabId) => {
    setInternalTab(next);
    onChangeTab?.(next);
  };
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  const [providers, setProviders] = useState<ProviderSpec[]>([]);
  const [providersDirty, setProvidersDirty] = useState(false);
  const [modelConfig, setModelConfig] = useState<ModelConfig | null>(null);
  const [unlimitedBudget, setUnlimitedBudget] = useState(false);
  const [billing, setBilling] = useState<BillingSettings>({
    currency: 'USD',
    soft_alert_usd: 15,
    default_max_hours: 4,
    default_max_tokens: 5_000_000,
    prices: {},
  });
  const [preferences, setPreferences] = useState<PreferencesSettings>({
    max_parallel_coders: 3,
    default_workspace_mode: 'git_worktree',
    watchdog_enabled: true,
    remote_monitor_host: '127.0.0.1',
    remote_monitor_port: 8740,
  });
  const [remoteMonitor, setRemoteMonitor] = useState<RemoteMonitorStatus>({
    enabled: false,
    host: '127.0.0.1',
    port: 8740,
    url: null,
    token: null,
  });
  const [usageSummary, setUsageSummary] = useState<UsageSummaryResponse | null>(null);
  const [stageModalOpen, setStageModalOpen] = useState(false);

  async function loadSettings() {
    setLoading(true);
    try {
      const [ms, usage, rm] = await Promise.all([
        api.getModelSettings(),
        api.getUsageSummary(),
        api.getRemoteMonitor(),
      ]);
      setProviders(ms.providers ?? []);
      setProvidersDirty(false);
      setModelConfig(ms.model_config);
      setUnlimitedBudget(Boolean(ms.unlimited_budget));
      if (ms.billing) setBilling(ms.billing);
      if (ms.preferences) setPreferences(ms.preferences);
      setUsageSummary(usage);
      setRemoteMonitor(rm);
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void loadSettings();
  }, []);

  function sanitizeBillingForProviders(
    rawBilling: BillingSettings,
    currentProviders: ProviderSpec[],
  ): BillingSettings {
    if (!rawBilling.prices) return rawBilling;
    const offPeakEnabled = new Map<string, boolean>();
    for (const p of currentProviders) {
      for (const m of p.models) {
        offPeakEnabled.set(`${p.id}/${m.id}`, Boolean(m.off_peak_pricing));
      }
    }
    const nextPrices: NonNullable<BillingSettings['prices']> = {};
    for (const [key, spec] of Object.entries(rawBilling.prices)) {
      const enabled = offPeakEnabled.get(key);
      if (enabled === false && spec.off_peak) {
        nextPrices[key] = { ...spec, off_peak: null };
      } else {
        nextPrices[key] = spec;
      }
    }
    return { ...rawBilling, prices: nextPrices };
  }

  function handleProvidersChange(nextProviders: ProviderSpec[], meta?: ProviderChangeMeta) {
    setProviders(nextProviders);
    setProvidersDirty(true);
    if (meta?.kind === 'rename-provider') {
      const prefix = `${meta.fromId}/`;
      setBilling((prev) => {
        if (!prev.prices) return prev;
        let changed = false;
        const nextPrices: NonNullable<BillingSettings['prices']> = {};
        for (const [k, v] of Object.entries(prev.prices)) {
          if (k.startsWith(prefix)) {
            nextPrices[`${meta.toId}/${k.slice(prefix.length)}`] = v;
            changed = true;
          } else {
            nextPrices[k] = v;
          }
        }
        return changed ? { ...prev, prices: nextPrices } : prev;
      });
    } else if (meta?.kind === 'rename-model') {
      const fromRef = `${meta.providerId}/${meta.fromModelId}`;
      const toRef = `${meta.providerId}/${meta.toModelId}`;
      setBilling((prev) => {
        if (!prev.prices || !(fromRef in prev.prices) || fromRef === toRef) return prev;
        const nextPrices = { ...prev.prices };
        nextPrices[toRef] = nextPrices[fromRef];
        delete nextPrices[fromRef];
        return { ...prev, prices: nextPrices };
      });
    }
    if (!modelConfig || !meta) return;

    if (meta.kind === 'rename-provider') {
      const prefix = `${meta.fromId}/`;
      setModelConfig(
        rewriteModelReferences(modelConfig, (modelId) => {
          const canonical = canonicalizeModelId(modelId);
          return canonical.startsWith(prefix)
            ? `${meta.toId}/${canonical.slice(prefix.length)}`
            : modelId;
        }),
      );
      return;
    }

    if (meta.kind === 'rename-model') {
      const fromRef = `${meta.providerId}/${meta.fromModelId}`;
      const toRef = `${meta.providerId}/${meta.toModelId}`;
      setModelConfig(
        rewriteModelReferences(modelConfig, (modelId) =>
          canonicalizeModelId(modelId) === fromRef ? toRef : modelId,
        ),
      );
      return;
    }

    if (meta.kind === 'remove-provider' || meta.kind === 'remove-model') {
      const summary = reconcileModelConfig(modelConfig, nextProviders);
      if (summary.changed) {
        setModelConfig(summary.modelConfig);
        if (summary.replacementModel) {
          onNotify(
            'info',
            t('settings.autoReconciledWithModel', { model: summary.replacementModel }),
          );
        } else {
          onNotify('info', t('settings.autoReconciledCleaned'));
        }
      }
    }
  }

  function addProvider() {
    const idx = providers.length + 1;
    setProvidersDirty(true);
    setProviders([
      ...providers,
      {
        id: `provider-${idx}`,
        name: `Custom API ${idx}`,
        api_type: 'openai-compatible',
        base_url: 'http://127.0.0.1:11434/v1',
        models: [
          {
            id: 'qwen3-coder',
            context_window: 131072,
            max_output_tokens: 16384,
            reasoning_efforts: ['none'],
            off_peak_pricing: false,
          },
        ],
      },
    ]);
  }

  async function handleSave() {
    if (saving || !modelConfig) return;
    setSaving(true);
    try {
      const effectiveBilling = sanitizeBillingForProviders(billing, providers);
      const cleanProviders = providers.map(({ api_key_configured: _unused, ...rest }) => {
        const out = { ...rest };
        if (!out.api_key || !out.api_key.trim()) {
          delete out.api_key;
        }
        return out;
      });
      if (tab === 'providers' || tab === 'roles') {
        const saved = await api.saveModelSettings({
          providers: cleanProviders,
          model_config: modelConfig,
          unlimited_budget: unlimitedBudget,
          billing: effectiveBilling,
          preferences,
        });
        setProviders(saved.providers ?? []);
        setProvidersDirty(false);
        setModelConfig(saved.model_config);
        if (saved.billing) setBilling(saved.billing);
        onNotify('success', t('settings.savedModels'));
      } else if (tab === 'billing') {
        if (providersDirty) {
          const saved = await api.saveModelSettings({
            providers: cleanProviders,
            model_config: modelConfig,
            unlimited_budget: unlimitedBudget,
            billing: effectiveBilling,
            preferences,
          });
          setProviders(saved.providers ?? []);
          setProvidersDirty(false);
          setModelConfig(saved.model_config);
          if (saved.billing) setBilling(saved.billing);
          setUnlimitedBudget(Boolean(saved.unlimited_budget));
        } else {
          const saved = await api.saveBillingSettings({
            unlimited_budget: unlimitedBudget,
            billing: effectiveBilling,
          });
          setBilling(saved.billing);
          setUnlimitedBudget(saved.unlimited_budget);
        }
        onNotify('success', t('settings.savedBilling'));
      } else {
        const saved = await api.savePreferences(preferences);
        setPreferences(saved.preferences);
        onNotify('success', t('settings.savedEnv'));
      }
      await onRefreshBootstrap();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  }

  async function handleDiscard() {
    await loadSettings();
    onNotify('info', t('settings.discarded'));
  }

  const totalModels = providers.reduce((acc, p) => acc + p.models.length, 0);
  const invalidModelRefCount = modelConfig ? findInvalidModelRefs(modelConfig, providers).length : 0;
  const saveLabel =
    tab === 'providers'
      ? t('settings.saveProviders')
      : tab === 'roles'
        ? t('settings.saveRoles')
        : tab === 'billing'
          ? t('settings.saveBilling')
          : t('settings.saveEnv');

  return (
    <div className="flex flex-1 flex-col min-w-0 min-h-0 overflow-hidden bg-canvas">
      {/* TOP HEADER */}
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-rule px-6 py-3 min-h-[60px] shrink-0">
        <div className="flex flex-wrap items-baseline gap-3">
          <h1 className="text-[16px] font-semibold leading-6 text-ink-primary">{t('settings.title')}</h1>
          <span className="text-[12px] leading-5 text-ink-secondary">{t('settings.subtitle')}</span>
        </div>

        <div className="flex min-h-[30px] items-center gap-2">
          {tab === 'providers' && (
            <Button size="sm" variant="primary" onClick={addProvider}>
              <Plus className="h-3.5 w-3.5" />
              {t('settings.addProvider')}
            </Button>
          )}
          {tab === 'roles' && (
            <StatusPill tone="neutral" className="font-mono">
              {t('settings.modelsConfigured', { count: totalModels })}
            </StatusPill>
          )}
          {tab === 'billing' && (
            <div className="inline-flex h-7 items-center rounded-[4px] border border-rule bg-rail p-0.5">
              {(['USD', 'CNY'] as const).map((cur) => (
                <button
                  key={cur}
                  type="button"
                  onClick={() => setBilling({ ...billing, currency: cur })}
                  className={cn(
                    'inline-flex h-full items-center rounded-[3px] px-2.5 font-mono text-[11.5px] font-medium leading-none',
                    billing.currency === cur
                      ? 'bg-elevated text-ink-primary'
                      : 'text-ink-muted hover:text-ink-secondary',
                  )}
                >
                  {cur === 'USD' ? 'USD $' : 'CNY ¥'}
                </button>
              ))}
            </div>
          )}
          {tab === 'environment' && (
            <StatusPill tone={bootstrap?.environment?.ready ? 'patina' : 'brass'}>
              {bootstrap?.environment?.ready ? t('sidebar.envReady') : t('sidebar.envNeedsSetup')}
            </StatusPill>
          )}
        </div>
      </header>

      {/* TAB BAR */}
      <nav
        aria-label={t('settings.title')}
        className="flex h-[44px] items-center gap-5 border-b border-rule px-6 overflow-x-auto shrink-0"
      >
        {(['providers', 'roles', 'billing', 'environment'] as const).map((id) => {
          const active = tab === id;
          return (
            <button
              key={id}
              type="button"
              onClick={() => setTab(id)}
              className={cn(
                'relative inline-flex h-full items-center text-[12.5px] leading-none whitespace-nowrap transition-colors',
                active
                  ? 'text-ink-primary font-semibold'
                  : 'text-ink-secondary hover:text-ink-primary',
              )}
            >
              <span>{t(`settings.tabs.${id}`)}</span>
              {id === 'roles' && invalidModelRefCount > 0 && (
                <span className="ml-1.5 inline-block h-1.5 w-1.5 rounded-full bg-oxide align-middle" />
              )}
              {id === 'environment' && remoteMonitor.enabled && (
                <span className="ml-1.5 inline-block h-1.5 w-1.5 rounded-full bg-patina align-middle" />
              )}
              {active && <span className="absolute inset-x-0 bottom-0 h-[2px] bg-patina" />}
            </button>
          );
        })}
      </nav>

      {/* TAB CONTENT */}
      <div className="flex-1 overflow-y-auto px-6 py-5 min-h-0">
        {loading || !modelConfig ? (
          <div className="py-12 text-center text-[12.5px] text-ink-muted">{t('app.loading')}</div>
        ) : (
          <div className="mx-auto w-full max-w-[1140px]">
            {tab === 'providers' && (
              <ProvidersTab
                providers={providers}
                onChangeProviders={handleProvidersChange}
                onNotify={onNotify}
              />
            )}
            {tab === 'roles' && (
              <RolesTab
                providers={providers}
                modelConfig={modelConfig}
                onChangeModelConfig={setModelConfig}
                onOpenStageOverrides={() => setStageModalOpen(true)}
              />
            )}
            {tab === 'billing' && (
              <BillingTab
                providers={providers}
                billing={billing}
                unlimitedBudget={unlimitedBudget}
                usageSummary={usageSummary}
                onChangeBilling={setBilling}
                onChangeUnlimited={setUnlimitedBudget}
                onNotify={onNotify}
              />
            )}
            {tab === 'environment' && (
              <EnvironmentTab
                bootstrap={bootstrap}
                capabilities={capabilities}
                preferences={preferences}
                remoteMonitor={remoteMonitor}
                updateStatus={updateStatus}
                locale={locale}
                javaInstall={javaInstall}
                onJavaInstallChange={onJavaInstallChange}
                gitInstall={gitInstall}
                onGitInstallChange={onGitInstallChange}
                onChangePreferences={setPreferences}
                onChangeRemoteMonitor={setRemoteMonitor}
                onRefreshBootstrap={onRefreshBootstrap}
                onSetLocale={onSetLocale}
                onCheckUpdates={onCheckUpdates}
                onNotify={onNotify}
              />
            )}
          </div>
        )}
      </div>

      {/* STICKY SAVE FOOTER */}
      <footer className="flex flex-wrap items-center justify-between gap-3 border-t border-rule bg-rail/80 px-6 py-3 shrink-0">
        <span className="text-[11.5px] text-ink-muted">{t('settings.footerHint')}</span>
        <div className="flex items-center gap-2">
          <Button size="sm" disabled={saving || loading} onClick={() => void handleDiscard()}>
            {t('settings.discard')}
          </Button>
          <Button size="sm" variant="primary" disabled={saving || loading} onClick={() => void handleSave()}>
            {saveLabel}
          </Button>
        </div>
      </footer>

      {modelConfig && (
        <StageOverridesModal
          open={stageModalOpen}
          onOpenChange={setStageModalOpen}
          providers={providers}
          modelConfig={modelConfig}
          onChangeStages={(stages) => setModelConfig({ ...modelConfig, stages })}
        />
      )}
    </div>
  );
}
