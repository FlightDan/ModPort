import {
  AlertCircle,
  AlertTriangle,
  Check,
  Copy,
  Download,
  ExternalLink,
  FolderOpen,
  RefreshCw,
  RotateCcw,
  X,
} from 'lucide-react';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api } from '../../api/client';
import { getBridge } from '../../api/transport';
import type {
  BootstrapResponse,
  Capabilities,
  JavaInstallStartRequest,
  JavaInstallStatus,
  PreferencesSettings,
  RemoteMonitorStatus,
  SetupRequest,
  UpdateStatus,
} from '../../api/types';
import { formatBytes, formatInteger, formatShortElapsed, formatTransferRate } from '../../lib/format';
import { Button, Input, Select, Switch, cn } from '../ui/Primitives';

type MirrorChoice = NonNullable<JavaInstallStartRequest['mirror']>;

const JAVA_STEPS = [
  { id: 'resolve', labelKey: 'settings.javaSteps.resolve' },
  { id: 'download', labelKey: 'settings.javaSteps.download' },
  { id: 'extract', labelKey: 'settings.javaSteps.extract' },
  { id: 'verify', labelKey: 'settings.javaSteps.verify' },
  { id: 'configure', labelKey: 'settings.javaSteps.configure' },
] as const;

function stepIndexForStage(stage: string | null | undefined): number {
  switch (stage) {
    case 'checking':
    case 'resolving':
      return 0;
    case 'downloading':
      return 1;
    case 'extracting':
      return 2;
    case 'verifying':
      return 3;
    case 'configuring':
      return 4;
    case 'succeeded':
      return 5;
    default:
      return -1;
  }
}

export function EnvironmentTab({
  bootstrap,
  capabilities,
  preferences,
  remoteMonitor,
  updateStatus,
  locale,
  javaInstall,
  onJavaInstallChange,
  onChangePreferences,
  onChangeRemoteMonitor,
  onRefreshBootstrap,
  onSetLocale,
  onCheckUpdates,
  onNotify,
}: {
  bootstrap: BootstrapResponse | null;
  capabilities: Capabilities;
  preferences: PreferencesSettings;
  remoteMonitor: RemoteMonitorStatus;
  updateStatus: UpdateStatus;
  locale: 'zh-CN' | 'en';
  javaInstall?: JavaInstallStatus | null;
  onJavaInstallChange?: (next: JavaInstallStatus) => void;
  onChangePreferences: (next: PreferencesSettings) => void;
  onChangeRemoteMonitor: (next: RemoteMonitorStatus) => void;
  onRefreshBootstrap: () => Promise<void>;
  onSetLocale: (lang: 'zh-CN' | 'en') => void;
  onCheckUpdates: () => Promise<void>;
  onNotify: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
}) {
  const { t } = useTranslation();
  const [activeSetupAction, setActiveSetupAction] = useState<SetupRequest['action'] | null>(null);
  const [javaRequestBusy, setJavaRequestBusy] = useState(false);
  const [mirrorPref, setMirrorPref] = useState<MirrorChoice>('auto');
  const [localJavaInstall, setLocalJavaInstall] = useState<JavaInstallStatus | null>(null);
  const [dismissedFinishedAt, setDismissedFinishedAt] = useState<number | null>(null);
  const [pruning, setPruning] = useState(false);
  const [togglingRemote, setTogglingRemote] = useState(false);

  const effectiveJavaInstall =
    javaInstall ?? localJavaInstall ?? bootstrap?.environment?.java_install ?? null;
  const isJavaActive = Boolean(
    effectiveJavaInstall &&
      (effectiveJavaInstall.active ||
        effectiveJavaInstall.state === 'running' ||
        effectiveJavaInstall.state === 'cancelling'),
  );
  const checkingEnv = activeSetupAction !== null || javaRequestBusy;
  const checks = bootstrap?.environment?.checks ?? [];
  const cacheSummary = bootstrap?.cache_summary;

  // Fallback self-polling only when rendered standalone without parent polling owner.
  useEffect(() => {
    if (onJavaInstallChange || !isJavaActive) return undefined;
    let alive = true;
    const timer = window.setInterval(() => {
      void api
        .getJavaInstallStatus()
        .then((next) => {
          if (!alive) return;
          setLocalJavaInstall(next);
          if (!next.active) {
            void onRefreshBootstrap();
          }
        })
        .catch(() => {});
    }, 750);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [isJavaActive, onJavaInstallChange, onRefreshBootstrap]);

  function publishJavaInstall(next: JavaInstallStatus) {
    setLocalJavaInstall(next);
    onJavaInstallChange?.(next);
  }

  function mirrorDisplayName(mirrorId: 'tuna' | 'adoptium'): string {
    return mirrorId === 'tuna' ? t('settings.javaSourceTuna') : t('settings.javaSourceAdoptium');
  }

  function stageDisplayName(stage: string | null | undefined): string {
    switch (stage) {
      case 'checking':
      case 'resolving':
        return t('settings.javaSteps.resolve');
      case 'downloading':
        return t('settings.javaSteps.download');
      case 'extracting':
        return t('settings.javaSteps.extract');
      case 'verifying':
        return t('settings.javaSteps.verify');
      case 'configuring':
        return t('settings.javaSteps.configure');
      default:
        return stage || t('settings.javaSteps.download');
    }
  }

  async function handleSetupAction(action: SetupRequest['action']) {
    setActiveSetupAction(action);
    try {
      const res = await api.runSetup({ action });
      onNotify('success', res.message);
      await onRefreshBootstrap();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setActiveSetupAction(null);
    }
  }

  async function handleStartJavaInstall(
    scope: 'modport' | 'global',
    mirror: MirrorChoice = mirrorPref,
    replaceActive = false,
  ) {
    setJavaRequestBusy(true);
    setDismissedFinishedAt(null);
    try {
      const res = await api.startJavaInstall({
        scope,
        mirror,
        replace_active: replaceActive,
      });
      publishJavaInstall(res.java_install);
      if (res.java_install.state === 'succeeded') {
        onNotify('success', res.java_install.message || res.message);
      }
      await onRefreshBootstrap();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setJavaRequestBusy(false);
    }
  }

  async function handleCancelJavaInstall() {
    setJavaRequestBusy(true);
    try {
      const next = await api.cancelJavaInstall();
      publishJavaInstall(next);
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setJavaRequestBusy(false);
    }
  }

  async function handleSelectLocalJdk() {
    setJavaRequestBusy(true);
    try {
      const selected = await getBridge().selectJavaDirectory();
      if (selected.cancelled) return;
      setDismissedFinishedAt(null);
      if (selected.environment?.java_install) {
        publishJavaInstall(selected.environment.java_install);
      }
      onNotify('success', selected.message);
      await onRefreshBootstrap();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setJavaRequestBusy(false);
    }
  }

  async function handleClearCustomJdk() {
    setJavaRequestBusy(true);
    try {
      const res = await api.clearCustomJava();
      onNotify('info', res.message);
      await onRefreshBootstrap();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setJavaRequestBusy(false);
    }
  }

  async function handleSelectInstancesDir() {
    setJavaRequestBusy(true);
    try {
      const selected = await getBridge().selectInstancesDirectory();
      if (selected.cancelled) return;
      onNotify('success', selected.message);
      await onRefreshBootstrap();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setJavaRequestBusy(false);
    }
  }

  async function handleClearCustomInstancesDir() {
    setJavaRequestBusy(true);
    try {
      const res = await api.clearCustomInstances();
      onNotify('info', res.message);
      await onRefreshBootstrap();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setJavaRequestBusy(false);
    }
  }

  async function handleOpenManualDownload(mirror?: 'tuna' | 'adoptium') {
    try {
      await getBridge().openJavaDownloadPage(mirror);
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    }
  }

  async function handlePruneCache() {
    setPruning(true);
    try {
      const res = await api.pruneCache();
      onNotify('success', t('settings.prunedCache', { count: res.removed_files }));
      await onRefreshBootstrap();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setPruning(false);
    }
  }

  async function handleToggleRemote(enabled: boolean) {
    setTogglingRemote(true);
    try {
      const status = await api.controlRemoteMonitor(
        enabled
          ? {
              action: 'start',
              host: preferences.remote_monitor_host,
              port: preferences.remote_monitor_port,
            }
          : { action: 'stop' },
      );
      onChangeRemoteMonitor(status);
      onNotify('success', enabled ? t('settings.remoteStarted') : t('settings.remoteStopped'));
      await onRefreshBootstrap();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setTogglingRemote(false);
    }
  }

  async function handleRegenerateToken() {
    setTogglingRemote(true);
    try {
      const status = await api.controlRemoteMonitor({ action: 'regenerate_token' });
      onChangeRemoteMonitor(status);
      onNotify('success', t('settings.tokenRegenerated'));
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setTogglingRemote(false);
    }
  }

  async function handleCopyUrl() {
    const url = remoteMonitor.url || `http://${preferences.remote_monitor_host}:${preferences.remote_monitor_port}`;
    try {
      await navigator.clipboard.writeText(url);
      onNotify('success', `${t('app.copied')}: ${url}`);
    } catch {
      onNotify('info', url);
    }
  }

  async function handleOpenDataDir() {
    try {
      await getBridge().openDataDirectory();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    }
  }

  const updateDesc =
    updateStatus.status === 'checking'
      ? t('settings.updateChecking')
      : updateStatus.status === 'current'
        ? t('settings.updateCurrent')
        : updateStatus.status === 'available' && updateStatus.latestVersion
          ? t('settings.updateAvailable', { version: updateStatus.latestVersion })
          : updateStatus.status === 'error'
            ? t('settings.updateError')
            : null;

  const activeMirrorId: 'tuna' | 'adoptium' =
    effectiveJavaInstall?.mirror_id ??
    (mirrorPref === 'tuna' || mirrorPref === 'adoptium'
      ? mirrorPref
      : locale === 'zh-CN'
        ? 'tuna'
        : 'adoptium');
  const alternateMirrorId: 'tuna' | 'adoptium' = activeMirrorId === 'tuna' ? 'adoptium' : 'tuna';
  const currentStepIdx = stepIndexForStage(effectiveJavaInstall?.stage);
  const showFailedCard = Boolean(
    effectiveJavaInstall &&
      effectiveJavaInstall.state === 'failed' &&
      (effectiveJavaInstall.finished_at == null || dismissedFinishedAt !== effectiveJavaInstall.finished_at),
  );
  const showCancelledCard = Boolean(
    effectiveJavaInstall &&
      effectiveJavaInstall.state === 'cancelled' &&
      (effectiveJavaInstall.finished_at == null || dismissedFinishedAt !== effectiveJavaInstall.finished_at),
  );

  return (
    <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
      {/* LEFT COLUMN */}
      <div className="flex flex-col gap-4">
        {/* Local Dependency Diagnostics */}
        <section className="rounded-[6px] border border-rule bg-bench p-5 flex flex-col gap-3">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-[14px] font-semibold text-ink-primary">
              {t('settings.envChecksTitle')}
            </h3>
            <Button
              size="sm"
              disabled={checkingEnv}
              onClick={() => void handleSetupAction('check_environment')}
            >
              <RefreshCw className={cn('h-3.5 w-3.5', activeSetupAction === 'check_environment' && 'animate-spin')} />
              {t('settings.recheckEnv')}
            </Button>
          </div>

          <div className="divide-y divide-rule/60">
            {checks.map((chk) => {
              const isJavaRow = chk.id === 'java';
              const isWorkspaceRow = chk.id === 'workspace';
              const isJavaInstalling = isJavaRow && isJavaActive;
              const isCustomJava = isJavaRow && chk.ready && chk.source === 'custom';
              const isCustomWorkspace = isWorkspaceRow && chk.source === 'custom';
              const javaPct =
                isJavaInstalling &&
                typeof effectiveJavaInstall?.percent === 'number' &&
                Number.isFinite(effectiveJavaInstall.percent)
                  ? Math.round(effectiveJavaInstall.percent)
                  : null;
              const javaStageKey = effectiveJavaInstall?.stage || 'checking';
              const javaStageDesc =
                javaStageKey === 'resolving'
                  ? t('settings.javaStageText.resolving', {
                      source: mirrorDisplayName(activeMirrorId),
                    })
                  : t(`settings.javaStageText.${javaStageKey}`, {
                      defaultValue: t('settings.installingJavaHint'),
                    });

              return (
                <div key={chk.id} className="flex flex-col gap-2.5 py-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="min-w-0 flex-1">
                      <div className="text-[13px] font-medium text-ink-primary">{chk.label}</div>
                      <div className="font-mono text-[11px] text-ink-muted break-all">
                        {isJavaInstalling ? javaStageDesc : chk.detail}
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center gap-2 shrink-0">
                      {isWorkspaceRow && capabilities.local_folder_picker ? (
                        <>
                          <Button
                            size="sm"
                            disabled={checkingEnv}
                            onClick={() => void handleSelectInstancesDir()}
                          >
                            <FolderOpen className="h-3.5 w-3.5" />
                            {t('settings.changeInstancesDir')}
                          </Button>
                          {isCustomWorkspace && (
                            <Button
                              size="sm"
                              variant="ghost"
                              disabled={checkingEnv}
                              onClick={() => void handleClearCustomInstancesDir()}
                            >
                              <RotateCcw className="h-3.5 w-3.5" />
                              {t('settings.resetInstancesDir')}
                            </Button>
                          )}
                        </>
                      ) : (
                        chk.action === 'prepare_workspace' && (
                          <Button
                            size="sm"
                            disabled={checkingEnv}
                            onClick={() => void handleSetupAction('prepare_workspace')}
                          >
                            {chk.action_label || t('settings.prepareWorkspace')}
                          </Button>
                        )
                      )}

                      {isJavaRow && chk.ready && capabilities.local_folder_picker && !isJavaInstalling && (
                        <>
                          <Button
                            size="sm"
                            disabled={checkingEnv}
                            onClick={() => void handleSelectLocalJdk()}
                          >
                            <FolderOpen className="h-3.5 w-3.5" />
                            {t('settings.changeLocalJdk')}
                          </Button>
                          {isCustomJava && (
                            <Button
                              size="sm"
                              variant="ghost"
                              disabled={checkingEnv}
                              onClick={() => void handleClearCustomJdk()}
                            >
                              <RotateCcw className="h-3.5 w-3.5" />
                              {t('settings.resetLocalJdk')}
                            </Button>
                          )}
                        </>
                      )}

                      {isJavaRow && !chk.ready && !isJavaInstalling && chk.action === 'install_java_modport' && (
                        <>
                          <Button
                            size="sm"
                            variant="primary"
                            disabled={checkingEnv}
                            onClick={() => void handleStartJavaInstall('modport')}
                          >
                            <Download className="h-3.5 w-3.5" />
                            {chk.action_label || t('settings.installJavaModport')}
                          </Button>
                          {chk.secondary_action === 'install_java_global' && (
                            <Button
                              size="sm"
                              disabled={checkingEnv}
                              onClick={() => void handleStartJavaInstall('global')}
                            >
                              {chk.secondary_action_label || t('settings.installJavaGlobal')}
                            </Button>
                          )}
                          {capabilities.local_folder_picker && (
                            <Button
                              size="sm"
                              disabled={checkingEnv}
                              onClick={() => void handleSelectLocalJdk()}
                            >
                              <FolderOpen className="h-3.5 w-3.5" />
                              {t('settings.selectLocalJdk')}
                            </Button>
                          )}
                        </>
                      )}

                      <span
                        className={cn(
                          'inline-flex items-center gap-1.5 text-[11.5px] font-medium tabular-nums',
                          isJavaInstalling
                            ? effectiveJavaInstall?.stalled
                              ? 'text-brass'
                              : 'text-patina'
                            : chk.ready
                              ? 'text-patina'
                              : chk.optional
                                ? 'text-brass'
                                : 'text-oxide-text',
                        )}
                      >
                        <span
                          className={cn(
                            'h-1.5 w-1.5 rounded-full',
                            isJavaInstalling
                              ? cn(
                                  'status-dot-running',
                                  effectiveJavaInstall?.stalled ? 'bg-brass' : 'bg-patina',
                                )
                              : chk.ready
                                ? 'bg-patina'
                                : chk.optional
                                  ? 'bg-brass'
                                  : 'bg-oxide',
                          )}
                        />
                        {isJavaInstalling
                          ? effectiveJavaInstall?.state === 'cancelling'
                            ? t('settings.cancellingJavaBadge')
                            : javaPct !== null
                              ? t('settings.installingJavaBadgePct', { percent: javaPct })
                              : t('settings.installingJavaBadge')
                          : chk.ready
                            ? t('settings.checkReady')
                            : chk.optional
                              ? t('settings.checkOptional')
                              : t('settings.checkNeeded')}
                      </span>
                    </div>
                  </div>

                  {/* Mirror selector & size hint when Java needs setup */}
                  {isJavaRow && !chk.ready && !isJavaInstalling && (
                    <div className="flex flex-wrap items-center justify-between gap-2 rounded-[5px] border border-rule/80 bg-canvas/70 px-3 py-2">
                      <div className="flex flex-wrap items-center gap-2 min-w-0 flex-1">
                        <label
                          htmlFor="java-mirror-select"
                          className="text-[11px] font-medium text-ink-secondary shrink-0"
                        >
                          {t('settings.javaMirrorLabel')}
                        </label>
                        <Select
                          id="java-mirror-select"
                          aria-label={t('settings.javaMirrorLabel')}
                          value={mirrorPref}
                          onChange={(e) => setMirrorPref(e.target.value as MirrorChoice)}
                          className="h-7 max-w-[360px] text-[11.5px]"
                        >
                          <option value="auto">{t('settings.javaMirrorAuto')}</option>
                          <option value="tuna">{t('settings.javaMirrorTuna')}</option>
                          <option value="adoptium">{t('settings.javaMirrorAdoptium')}</option>
                        </Select>
                      </div>
                      <span className="font-mono text-[10.5px] text-ink-muted shrink-0">
                        {t('settings.javaPackageSizeHint')}
                      </span>
                    </div>
                  )}

                  {/* Active installation progress card */}
                  {isJavaInstalling && effectiveJavaInstall && (
                    <div
                      data-testid="java-install-progress"
                      className={cn(
                        'rounded-[6px] border p-3.5 flex flex-col gap-3',
                        effectiveJavaInstall.stalled
                          ? 'border-brass-rule bg-brass-tint/40'
                          : 'border-rule bg-canvas',
                      )}
                    >
                      {/* 5-step progress rail */}
                      <ol className="flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[11px]">
                        {JAVA_STEPS.map((step, idx) => {
                          const done = currentStepIdx > idx;
                          const active = currentStepIdx === idx;
                          return (
                            <li
                              key={step.id}
                              className={cn(
                                'inline-flex items-center gap-1.5',
                                done
                                  ? 'text-patina'
                                  : active
                                    ? effectiveJavaInstall.stalled
                                      ? 'text-brass font-semibold'
                                      : 'text-ink-primary font-semibold'
                                    : 'text-ink-muted',
                              )}
                            >
                              {done ? (
                                <Check className="h-3 w-3 shrink-0" />
                              ) : active ? (
                                <RefreshCw className="h-3 w-3 shrink-0 animate-spin" />
                              ) : (
                                <span className="h-1.5 w-1.5 rounded-full bg-ink-muted/60 shrink-0" />
                              )}
                              <span>{t(step.labelKey)}</span>
                            </li>
                          );
                        })}
                      </ol>

                      {/* Progress bar */}
                      <div
                        role="progressbar"
                        aria-valuemin={0}
                        aria-valuemax={100}
                        aria-valuenow={javaPct ?? undefined}
                        className="relative h-2 w-full overflow-hidden rounded-full bg-elevated"
                      >
                        {javaPct !== null ? (
                          <div
                            className={cn(
                              'h-full rounded-full transition-[width] duration-200 ease-out',
                              effectiveJavaInstall.stalled || effectiveJavaInstall.state === 'cancelling'
                                ? 'bg-brass'
                                : 'bg-patina',
                            )}
                            style={{ width: `${Math.min(100, Math.max(2, javaPct))}%` }}
                          />
                        ) : (
                          <div
                            className={cn(
                              'foundry-progress-indeterminate h-full rounded-full',
                              effectiveJavaInstall.stalled || effectiveJavaInstall.state === 'cancelling'
                                ? 'bg-brass'
                                : 'bg-patina',
                            )}
                          />
                        )}
                      </div>

                      {/* Live numeric telemetry */}
                      <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-[11px] tabular-nums text-ink-secondary">
                        <span>
                          {effectiveJavaInstall.stage === 'downloading'
                            ? effectiveJavaInstall.total_bytes
                              ? `${formatBytes(effectiveJavaInstall.downloaded_bytes)} / ${formatBytes(effectiveJavaInstall.total_bytes)}${javaPct !== null ? ` (${javaPct}%)` : ''}`
                              : formatBytes(effectiveJavaInstall.downloaded_bytes)
                            : effectiveJavaInstall.stage === 'extracting'
                              ? effectiveJavaInstall.total_entries
                                ? t('settings.javaExtractProgress', {
                                    done: formatInteger(effectiveJavaInstall.extracted_entries),
                                    total: formatInteger(effectiveJavaInstall.total_entries),
                                  })
                                : t('settings.javaExtractCount', {
                                    done: formatInteger(effectiveJavaInstall.extracted_entries),
                                  })
                              : javaStageDesc}
                        </span>
                        <span className="flex flex-wrap items-center gap-2 text-ink-muted">
                          {effectiveJavaInstall.stage === 'downloading' &&
                            effectiveJavaInstall.speed_bps != null && (
                              <span>{formatTransferRate(effectiveJavaInstall.speed_bps)}</span>
                            )}
                          {effectiveJavaInstall.stage === 'downloading' &&
                            effectiveJavaInstall.eta_seconds != null &&
                            effectiveJavaInstall.eta_seconds > 0 &&
                            effectiveJavaInstall.eta_seconds < 86400 && (
                              <span>
                                ·{' '}
                                {t('settings.javaEta', {
                                  eta: formatShortElapsed(effectiveJavaInstall.eta_seconds),
                                })}
                              </span>
                            )}
                          <span>
                            {effectiveJavaInstall.stage === 'downloading' &&
                            effectiveJavaInstall.speed_bps != null
                              ? '· '
                              : ''}
                            {t('settings.javaElapsed', {
                              elapsed: formatShortElapsed(effectiveJavaInstall.elapsed_seconds),
                            })}
                          </span>
                        </span>
                      </div>

                      {/* Source info + Cancel */}
                      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-rule/70 pt-2.5">
                        <div className="flex flex-wrap items-center gap-2 text-[11px] text-ink-muted min-w-0">
                          <span className="truncate">
                            {t('settings.javaSourceCurrent', {
                              source: effectiveJavaInstall.source_host
                                ? `${mirrorDisplayName(activeMirrorId)} (${effectiveJavaInstall.source_host})`
                                : mirrorDisplayName(activeMirrorId),
                            })}
                          </span>
                          {effectiveJavaInstall.fallback_used && (
                            <span className="rounded-[3px] border border-brass-rule bg-brass-tint px-1.5 py-0.5 text-[10px] font-medium text-brass">
                              {t('settings.javaFallbackBadge')}
                            </span>
                          )}
                        </div>
                        <Button
                          size="sm"
                          variant="danger"
                          disabled={javaRequestBusy || effectiveJavaInstall.state === 'cancelling'}
                          onClick={() => void handleCancelJavaInstall()}
                        >
                          <X className="h-3.5 w-3.5" />
                          {effectiveJavaInstall.state === 'cancelling'
                            ? t('settings.cancellingJavaInstall')
                            : t('settings.cancelJavaInstall')}
                        </Button>
                      </div>

                      {/* Stalled / slow-speed intervention banner */}
                      {effectiveJavaInstall.stalled && (
                        <div className="rounded-[5px] border border-brass-rule bg-brass-tint p-2.5 flex flex-col gap-2 text-[11.5px] text-brass">
                          <div className="flex items-start gap-2">
                            <AlertTriangle className="h-3.5 w-3.5 shrink-0 mt-0.5" />
                            <span>{t('settings.javaStalledBanner')}</span>
                          </div>
                          <div className="flex flex-wrap items-center gap-2">
                            <Button
                              size="sm"
                              variant="primary"
                              disabled={javaRequestBusy}
                              onClick={() => {
                                setMirrorPref(alternateMirrorId);
                                void handleStartJavaInstall(
                                  effectiveJavaInstall.scope ?? 'modport',
                                  alternateMirrorId,
                                  true,
                                );
                              }}
                            >
                              {t('settings.javaSwitchMirror', {
                                source: mirrorDisplayName(alternateMirrorId),
                              })}
                            </Button>
                            <Button
                              size="sm"
                              onClick={() => void handleOpenManualDownload(alternateMirrorId)}
                            >
                              <ExternalLink className="h-3.5 w-3.5" />
                              {t('settings.javaManualDownload')}
                            </Button>
                            {capabilities.local_folder_picker && (
                              <Button
                                size="sm"
                                disabled={javaRequestBusy}
                                onClick={() => void handleSelectLocalJdk()}
                              >
                                <FolderOpen className="h-3.5 w-3.5" />
                                {t('settings.selectLocalJdk')}
                              </Button>
                            )}
                          </div>
                        </div>
                      )}
                    </div>
                  )}

                  {/* Persistent inline failure diagnostic card */}
                  {isJavaRow && !chk.ready && !isJavaInstalling && showFailedCard && effectiveJavaInstall && (
                    <div
                      data-testid="java-install-error"
                      className="rounded-[6px] border border-oxide-rule bg-oxide-tint p-3 flex flex-col gap-2.5 text-[11.5px]"
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="flex items-start gap-2 min-w-0">
                          <AlertCircle className="h-4 w-4 shrink-0 text-oxide-text mt-0.5" />
                          <div className="min-w-0">
                            <div className="font-semibold text-oxide-text">
                              {t('settings.javaFailedTitle', {
                                stage: stageDisplayName(effectiveJavaInstall.error_stage),
                              })}
                            </div>
                            {effectiveJavaInstall.error && (
                              <div className="mt-0.5 font-mono text-[11px] text-ink-secondary break-all">
                                {effectiveJavaInstall.error}
                              </div>
                            )}
                          </div>
                        </div>
                        <button
                          type="button"
                          aria-label={t('app.close')}
                          onClick={() => setDismissedFinishedAt(effectiveJavaInstall.finished_at ?? -1)}
                          className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-[3px] text-ink-muted hover:bg-ink-primary/10 hover:text-ink-primary"
                        >
                          <X className="h-3.5 w-3.5" />
                        </button>
                      </div>
                      <div className="flex flex-wrap items-center gap-2">
                        <Button
                          size="sm"
                          variant="primary"
                          disabled={checkingEnv}
                          onClick={() => {
                            setMirrorPref(alternateMirrorId);
                            void handleStartJavaInstall(
                              effectiveJavaInstall.scope ?? 'modport',
                              alternateMirrorId,
                              false,
                            );
                          }}
                        >
                          {t('settings.javaSwitchMirror', {
                            source: mirrorDisplayName(alternateMirrorId),
                          })}
                        </Button>
                        <Button
                          size="sm"
                          disabled={checkingEnv}
                          onClick={() =>
                            void handleStartJavaInstall(
                              effectiveJavaInstall.scope ?? 'modport',
                              mirrorPref,
                              false,
                            )
                          }
                        >
                          <RefreshCw className="h-3.5 w-3.5" />
                          {t('settings.javaRetry')}
                        </Button>
                        <Button
                          size="sm"
                          onClick={() => void handleOpenManualDownload(activeMirrorId)}
                        >
                          <ExternalLink className="h-3.5 w-3.5" />
                          {t('settings.javaManualDownload')}
                        </Button>
                        {capabilities.local_folder_picker && (
                          <Button
                            size="sm"
                            disabled={checkingEnv}
                            onClick={() => void handleSelectLocalJdk()}
                          >
                            <FolderOpen className="h-3.5 w-3.5" />
                            {t('settings.selectLocalJdk')}
                          </Button>
                        )}
                      </div>
                    </div>
                  )}

                  {/* Cancelled notice */}
                  {isJavaRow && !chk.ready && !isJavaInstalling && showCancelledCard && effectiveJavaInstall && (
                    <div className="flex items-center justify-between gap-2 rounded-[5px] border border-rule bg-canvas px-3 py-2 text-[11.5px] text-ink-secondary">
                      <span>{effectiveJavaInstall.message || t('settings.javaCancelledNotice')}</span>
                      <button
                        type="button"
                        aria-label={t('app.dismiss')}
                        onClick={() => setDismissedFinishedAt(effectiveJavaInstall.finished_at ?? -1)}
                        className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-[3px] text-ink-muted hover:bg-ink-primary/10 hover:text-ink-primary"
                      >
                        <X className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </section>

        {/* Parallelism, Watchdog & Cache */}
        <section className="rounded-[6px] border border-rule bg-bench p-5 flex flex-col gap-4">
          <h3 className="text-[14px] font-semibold text-ink-primary">{t('settings.parallelTitle')}</h3>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div className="flex flex-col gap-1">
              <label className="text-[11.5px] text-ink-muted">{t('settings.maxParallelCoders')}</label>
              <Select
                value={preferences.max_parallel_coders}
                onChange={(e) =>
                  onChangePreferences({
                    ...preferences,
                    max_parallel_coders: Number(e.target.value) || 3,
                  })
                }
              >
                {[1, 2, 3, 4, 6, 8].map((n) => (
                  <option key={n} value={n}>
                    {n}
                  </option>
                ))}
              </Select>
            </div>
            <div className="flex flex-col gap-1">
              <label className="text-[11.5px] text-ink-muted">
                {t('settings.defaultWorkspaceMode')}
              </label>
              <Select
                value={preferences.default_workspace_mode}
                onChange={(e) =>
                  onChangePreferences({
                    ...preferences,
                    default_workspace_mode: e.target.value as PreferencesSettings['default_workspace_mode'],
                  })
                }
              >
                <option value="git_worktree">{t('launchpad.modeWorktree')}</option>
                <option value="copy">{t('launchpad.modeCopy')}</option>
                <option value="direct">{t('launchpad.modeDirect')}</option>
              </Select>
            </div>
          </div>

          <div className="flex items-center justify-between gap-3 border-t border-rule pt-3.5">
            <div>
              <div className="text-[13px] font-medium text-ink-primary">
                {t('settings.watchdogTitle')}
              </div>
              <div className="mt-0.5 text-[11.5px] text-ink-muted">{t('settings.watchdogDesc')}</div>
            </div>
            <Switch
              checked={Boolean(preferences.watchdog_enabled)}
              onCheckedChange={(checked) =>
                onChangePreferences({ ...preferences, watchdog_enabled: checked })
              }
              aria-label={t('settings.watchdogTitle')}
            />
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3 border-t border-rule pt-3.5">
            <div>
              <div className="text-[13px] font-medium text-ink-primary">{t('settings.cacheTitle')}</div>
              <div className="mt-0.5 font-mono text-[11.5px] text-ink-muted">
                {t('settings.cacheSummary', {
                  size: formatBytes(cacheSummary?.cache_bytes ?? 0),
                  files: cacheSummary?.file_count ?? 0,
                })}
              </div>
            </div>
            <Button size="sm" disabled={pruning} onClick={() => void handlePruneCache()}>
              {pruning ? t('settings.pruning') : t('settings.pruneCache')}
            </Button>
          </div>
        </section>
      </div>

      {/* RIGHT COLUMN */}
      <div className="flex flex-col gap-4">
        {/* Remote Monitor */}
        <section className="rounded-[6px] border border-rule bg-bench p-5 flex flex-col gap-3.5">
          <div className="flex items-start justify-between gap-3">
            <div>
              <h3 className="text-[14px] font-semibold text-ink-primary">{t('settings.remoteTitle')}</h3>
              <p className="mt-0.5 text-[11.5px] text-ink-muted">{t('settings.remoteDesc')}</p>
            </div>
            <Switch
              checked={Boolean(remoteMonitor.enabled)}
              disabled={togglingRemote || !capabilities.remote_monitor_control}
              onCheckedChange={(checked) => void handleToggleRemote(checked)}
              aria-label={t('settings.remoteTitle')}
            />
          </div>

          <div className="grid grid-cols-[minmax(0,1fr)_auto] gap-2">
            <div className="grid grid-cols-[minmax(0,1fr)_90px] gap-2">
              <Input
                value={preferences.remote_monitor_host}
                onChange={(e) =>
                  onChangePreferences({ ...preferences, remote_monitor_host: e.target.value })
                }
                className="font-mono"
              />
              <Input
                type="number"
                value={preferences.remote_monitor_port}
                onChange={(e) =>
                  onChangePreferences({
                    ...preferences,
                    remote_monitor_port: Number(e.target.value) || 8740,
                  })
                }
                className="font-mono"
              />
            </div>
            <Button size="sm" onClick={() => void handleCopyUrl()} className="h-[34px]">
              <Copy className="h-3.5 w-3.5" />
              {t('settings.copyUrl')}
            </Button>
          </div>

          <div className="grid grid-cols-[minmax(0,1fr)_auto] gap-2">
            <Input
              readOnly
              value={remoteMonitor.token ?? ''}
              placeholder={t('settings.tokenPlaceholder')}
              className="font-mono tracking-wider"
            />
            <Button
              size="sm"
              disabled={togglingRemote || !capabilities.remote_monitor_control}
              onClick={() => void handleRegenerateToken()}
              className="h-[34px]"
            >
              {t('settings.regenerateToken')}
            </Button>
          </div>

          <p className="text-[11.5px] text-ink-muted leading-relaxed">
            {t('settings.remoteBoundaryPrefix')}
            <strong className="font-bold underline underline-offset-2 text-ink-emphasis">
              {t('settings.remoteBoundaryPublic')}
            </strong>
            {t('settings.remoteBoundarySuffix')}
          </p>
        </section>

        {/* General, Updates & Data Directory */}
        <section className="rounded-[6px] border border-rule bg-bench p-5 flex flex-col gap-4">
          <h3 className="text-[14px] font-semibold text-ink-primary">{t('settings.generalTitle')}</h3>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div className="flex flex-col gap-1">
              <label className="text-[11.5px] text-ink-muted">{t('app.language')}</label>
              <Select
                value={locale}
                onChange={(e) => onSetLocale(e.target.value as 'zh-CN' | 'en')}
              >
                <option value="zh-CN">简体中文</option>
                <option value="en">English</option>
              </Select>
            </div>
            <div className="flex flex-col gap-1">
              <label className="text-[11.5px] text-ink-muted">{t('settings.agentRuntime')}</label>
              <Input readOnly value={t('settings.agentRuntimeVal')} />
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3 border-t border-rule pt-3.5">
            <div>
              <div className="text-[13px] font-semibold text-ink-primary">
                ModPort v{updateStatus.currentVersion || bootstrap?.app_version || '2.0.0'}
              </div>
              {updateDesc && <div className="mt-0.5 text-[11.5px] text-ink-muted">{updateDesc}</div>}
            </div>
            <div className="flex items-center gap-2">
              {updateStatus.status === 'available' && updateStatus.releaseUrl && (
                <Button
                  size="sm"
                  variant="primary"
                  onClick={() => void getBridge().openUpdateDownload()}
                >
                  <ExternalLink className="h-3.5 w-3.5" />
                  {t('settings.openDownloadPage')}
                </Button>
              )}
              <Button
                size="sm"
                disabled={updateStatus.status === 'checking' || !capabilities.app_updates}
                onClick={() => void onCheckUpdates()}
              >
                {t('settings.checkUpdates')}
              </Button>
            </div>
          </div>

          <div className="flex flex-col gap-1.5 border-t border-rule pt-3.5">
            <label className="text-[11.5px] text-ink-muted">{t('settings.dataDirLabel')}</label>
            <div className="grid grid-cols-[minmax(0,1fr)_auto] gap-2">
              <Input readOnly value={bootstrap?.data_root ?? ''} className="font-mono text-[11.5px]" />
              <Button
                size="sm"
                disabled={!capabilities.open_data_dir}
                onClick={() => void handleOpenDataDir()}
                className="h-[34px]"
              >
                <FolderOpen className="h-3.5 w-3.5" />
                {t('settings.openDataDir')}
              </Button>
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
