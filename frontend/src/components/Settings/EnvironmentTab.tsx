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
  GitInstallStartRequest,
  GitInstallStatus,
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
type GitMirrorChoice = NonNullable<GitInstallStartRequest['mirror']>;
type GitMirrorId = 'npmmirror' | 'huaweicloud' | 'github';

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
  gitInstall,
  onGitInstallChange,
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
  gitInstall?: GitInstallStatus | null;
  onGitInstallChange?: (next: GitInstallStatus) => void;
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
  const [gitRequestBusy, setGitRequestBusy] = useState(false);
  const [gitMirrorPref, setGitMirrorPref] = useState<GitMirrorChoice>('auto');
  const [localGitInstall, setLocalGitInstall] = useState<GitInstallStatus | null>(null);
  const [dismissedGitFinishedAt, setDismissedGitFinishedAt] = useState<number | null>(null);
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
  const effectiveGitInstall =
    gitInstall ?? localGitInstall ?? bootstrap?.environment?.git_install ?? null;
  const isGitActive = Boolean(
    effectiveGitInstall &&
      (effectiveGitInstall.active ||
        effectiveGitInstall.state === 'running' ||
        effectiveGitInstall.state === 'cancelling'),
  );
  const checkingEnv = activeSetupAction !== null || javaRequestBusy || gitRequestBusy;
  const isWindowsHost = bootstrap?.platform === 'Windows';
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

  // Fallback self-polling for Git install when rendered standalone without parent polling owner.
  useEffect(() => {
    if (onGitInstallChange || !isGitActive) return undefined;
    let alive = true;
    const timer = window.setInterval(() => {
      void api
        .getGitInstallStatus()
        .then((next) => {
          if (!alive) return;
          setLocalGitInstall(next);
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
  }, [isGitActive, onGitInstallChange, onRefreshBootstrap]);

  function publishGitInstall(next: GitInstallStatus) {
    setLocalGitInstall(next);
    onGitInstallChange?.(next);
  }

  function gitMirrorDisplayName(mirrorId: GitMirrorId): string {
    if (mirrorId === 'npmmirror') return t('settings.gitSourceNpmmirror');
    if (mirrorId === 'huaweicloud') return t('settings.gitSourceHuaweicloud');
    return t('settings.gitSourceGithub');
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

  async function handleStartGitInstall(
    scope: 'modport' | 'global',
    mirror: GitMirrorChoice = gitMirrorPref,
    replaceActive = false,
  ) {
    setGitRequestBusy(true);
    setDismissedGitFinishedAt(null);
    try {
      const res = await api.startGitInstall({
        scope,
        mirror,
        replace_active: replaceActive,
      });
      publishGitInstall(res.git_install);
      if (res.git_install.state === 'succeeded') {
        onNotify('success', res.git_install.message || res.message);
      }
      await onRefreshBootstrap();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setGitRequestBusy(false);
    }
  }

  async function handleCancelGitInstall() {
    setGitRequestBusy(true);
    try {
      const next = await api.cancelGitInstall();
      publishGitInstall(next);
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setGitRequestBusy(false);
    }
  }

  async function handleSelectLocalGit() {
    setGitRequestBusy(true);
    try {
      const selected = await getBridge().selectGitDirectory();
      if (selected.cancelled) return;
      setDismissedGitFinishedAt(null);
      if (selected.environment?.git_install) {
        publishGitInstall(selected.environment.git_install);
      }
      onNotify('success', selected.message);
      await onRefreshBootstrap();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setGitRequestBusy(false);
    }
  }

  async function handleClearCustomGit() {
    setGitRequestBusy(true);
    try {
      const res = await api.clearCustomGit();
      onNotify('info', res.message);
      await onRefreshBootstrap();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setGitRequestBusy(false);
    }
  }

  async function handleOpenGitManualDownload(mirror?: GitMirrorId) {
    try {
      await getBridge().openGitDownloadPage(mirror);
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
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

  const activeGitMirrorId: GitMirrorId =
    effectiveGitInstall?.mirror_id ??
    (gitMirrorPref === 'npmmirror' || gitMirrorPref === 'huaweicloud' || gitMirrorPref === 'github'
      ? gitMirrorPref
      : isWindowsHost && locale === 'zh-CN'
        ? 'npmmirror'
        : 'github');
  const alternateGitMirrorId: GitMirrorId =
    activeGitMirrorId === 'npmmirror'
      ? 'huaweicloud'
      : activeGitMirrorId === 'huaweicloud'
        ? 'github'
        : isWindowsHost
          ? 'npmmirror'
          : 'github';
  const currentGitStepIdx = stepIndexForStage(effectiveGitInstall?.stage);
  const showGitFailedCard = Boolean(
    effectiveGitInstall &&
      effectiveGitInstall.state === 'failed' &&
      (effectiveGitInstall.finished_at == null || dismissedGitFinishedAt !== effectiveGitInstall.finished_at),
  );
  const showGitCancelledCard = Boolean(
    effectiveGitInstall &&
      effectiveGitInstall.state === 'cancelled' &&
      (effectiveGitInstall.finished_at == null || dismissedGitFinishedAt !== effectiveGitInstall.finished_at),
  );

  return (
    <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
      {/* LEFT COLUMN */}
      <div className="flex min-w-0 flex-col gap-4">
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
              const isGitRow = chk.id === 'git';
              const isWorkspaceRow = chk.id === 'workspace';
              const isJavaInstalling = isJavaRow && isJavaActive;
              const isGitInstalling = isGitRow && isGitActive;
              const isRowInstalling = isJavaInstalling || isGitInstalling;
              const isCustomJava = isJavaRow && chk.ready && chk.source === 'custom';
              const isCustomGit = isGitRow && chk.ready && chk.source === 'custom';
              const isCustomWorkspace = isWorkspaceRow && chk.source === 'custom';
              const hasWorkspacePicker = isWorkspaceRow && capabilities.local_folder_picker;
              const hasPrepareWorkspace = !hasWorkspacePicker && chk.action === 'prepare_workspace';
              const hasReadyJavaActions =
                isJavaRow && chk.ready && capabilities.local_folder_picker && !isJavaInstalling;
              const hasInstallJavaActions =
                isJavaRow && !chk.ready && !isJavaInstalling && chk.action === 'install_java_modport';
              const hasReadyGitActions =
                isGitRow && chk.ready && capabilities.local_folder_picker && !isGitInstalling;
              const hasInstallGitActions =
                isGitRow && !chk.ready && !isGitInstalling && chk.action === 'install_git_modport';
              const hasRowActions =
                hasWorkspacePicker ||
                hasPrepareWorkspace ||
                hasReadyJavaActions ||
                hasInstallJavaActions ||
                hasReadyGitActions ||
                hasInstallGitActions;
              const javaPct =
                isJavaInstalling &&
                typeof effectiveJavaInstall?.percent === 'number' &&
                Number.isFinite(effectiveJavaInstall.percent)
                  ? Math.round(effectiveJavaInstall.percent)
                  : null;
              const gitPct =
                isGitInstalling &&
                typeof effectiveGitInstall?.percent === 'number' &&
                Number.isFinite(effectiveGitInstall.percent)
                  ? Math.round(effectiveGitInstall.percent)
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
              const gitStageKey = effectiveGitInstall?.stage || 'checking';
              const gitStageDesc =
                gitStageKey === 'resolving'
                  ? t('settings.gitStageText.resolving', {
                      source: gitMirrorDisplayName(activeGitMirrorId),
                    })
                  : t(`settings.gitStageText.${gitStageKey}`, {
                      defaultValue: t('settings.installingGitHint'),
                    });
              const rowStalled = isJavaInstalling
                ? Boolean(effectiveJavaInstall?.stalled)
                : isGitInstalling
                  ? Boolean(effectiveGitInstall?.stalled)
                  : false;
              const rowCancelling = isJavaInstalling
                ? effectiveJavaInstall?.state === 'cancelling'
                : isGitInstalling
                  ? effectiveGitInstall?.state === 'cancelling'
                  : false;
              const rowPct = isJavaInstalling ? javaPct : isGitInstalling ? gitPct : null;

              return (
                <div key={chk.id} className="flex flex-col gap-2.5 py-3 first:pt-1 last:pb-0.5">
                  <div className="flex flex-col gap-0.5">
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0 text-[13px] font-medium leading-5 text-ink-primary">
                        {chk.label}
                      </div>
                      <span
                        className={cn(
                          'inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap text-[11.5px] font-medium leading-5 tabular-nums',
                          isRowInstalling
                            ? rowStalled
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
                            isRowInstalling
                              ? cn(
                                  'status-dot-running',
                                  rowStalled ? 'bg-brass' : 'bg-patina',
                                )
                              : chk.ready
                                ? 'bg-patina'
                                : chk.optional
                                  ? 'bg-brass'
                                  : 'bg-oxide',
                          )}
                        />
                        {isRowInstalling
                          ? rowCancelling
                            ? t('settings.cancellingJavaBadge')
                            : rowPct !== null
                              ? t('settings.installingJavaBadgePct', { percent: rowPct })
                              : t('settings.installingJavaBadge')
                          : chk.ready
                            ? t('settings.checkReady')
                            : chk.optional
                              ? t('settings.checkOptional')
                              : t('settings.checkNeeded')}
                      </span>
                    </div>
                    <div className="font-mono text-[11px] leading-relaxed text-ink-muted wrap-anywhere">
                      {isJavaInstalling ? javaStageDesc : isGitInstalling ? gitStageDesc : chk.detail}
                    </div>
                  </div>

                  {hasRowActions && (
                    <div className="flex flex-wrap items-center gap-2">
                      {hasWorkspacePicker ? (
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
                        hasPrepareWorkspace && (
                          <Button
                            size="sm"
                            disabled={checkingEnv}
                            onClick={() => void handleSetupAction('prepare_workspace')}
                          >
                            {chk.action_label || t('settings.prepareWorkspace')}
                          </Button>
                        )
                      )}

                      {hasReadyJavaActions && (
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

                      {hasInstallJavaActions && (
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

                      {hasReadyGitActions && (
                        <>
                          <Button
                            size="sm"
                            disabled={checkingEnv}
                            onClick={() => void handleSelectLocalGit()}
                          >
                            <FolderOpen className="h-3.5 w-3.5" />
                            {t('settings.changeLocalGit')}
                          </Button>
                          {isCustomGit && (
                            <Button
                              size="sm"
                              variant="ghost"
                              disabled={checkingEnv}
                              onClick={() => void handleClearCustomGit()}
                            >
                              <RotateCcw className="h-3.5 w-3.5" />
                              {t('settings.resetLocalGit')}
                            </Button>
                          )}
                        </>
                      )}

                      {hasInstallGitActions && (
                        <>
                          <Button
                            size="sm"
                            variant="primary"
                            disabled={checkingEnv}
                            onClick={() => void handleStartGitInstall('modport')}
                          >
                            <Download className="h-3.5 w-3.5" />
                            {chk.action_label || t('settings.installGitModport')}
                          </Button>
                          {chk.secondary_action === 'install_git_global' && (
                            <Button
                              size="sm"
                              disabled={checkingEnv}
                              onClick={() => void handleStartGitInstall('global')}
                            >
                              {chk.secondary_action_label || t('settings.installGitGlobal')}
                            </Button>
                          )}
                          {capabilities.local_folder_picker && (
                            <Button
                              size="sm"
                              disabled={checkingEnv}
                              onClick={() => void handleSelectLocalGit()}
                            >
                              <FolderOpen className="h-3.5 w-3.5" />
                              {t('settings.selectLocalGit')}
                            </Button>
                          )}
                        </>
                      )}
                    </div>
                  )}

                  {/* Mirror selector & size hint when Java needs setup */}
                  {isJavaRow && !chk.ready && !isJavaInstalling && (
                    <div className="flex flex-col gap-1.5 rounded-[5px] border border-rule/80 bg-canvas/70 px-3 py-2.5">
                      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
                        <label
                          htmlFor="java-mirror-select"
                          className="text-[11.5px] font-medium text-ink-secondary"
                        >
                          {t('settings.javaMirrorLabel')}
                        </label>
                        <span className="font-mono text-[11px] text-ink-muted">
                          {t('settings.javaPackageSizeHint')}
                        </span>
                      </div>
                      <Select
                        id="java-mirror-select"
                        aria-label={t('settings.javaMirrorLabel')}
                        value={mirrorPref}
                        onChange={(e) => setMirrorPref(e.target.value as MirrorChoice)}
                        className="h-8 text-[12px]"
                      >
                        <option value="auto">{t('settings.javaMirrorAuto')}</option>
                        <option value="tuna">{t('settings.javaMirrorTuna')}</option>
                        <option value="adoptium">{t('settings.javaMirrorAdoptium')}</option>
                      </Select>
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
                              <div className="mt-0.5 font-mono text-[11px] text-ink-secondary wrap-anywhere">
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

                  {/* Mirror selector & size hint when Git needs setup */}
                  {isGitRow && !chk.ready && !isGitInstalling && (
                    <div className="flex flex-col gap-1.5 rounded-[5px] border border-rule/80 bg-canvas/70 px-3 py-2.5">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <label
                          htmlFor="git-mirror-select"
                          className="text-[11px] font-medium text-ink-secondary"
                        >
                          {t('settings.gitMirrorLabel')}
                        </label>
                        <span className="font-mono text-[10.5px] text-ink-muted">
                          {t('settings.gitPackageSizeHint')}
                        </span>
                      </div>
                      <Select
                        id="git-mirror-select"
                        aria-label={t('settings.gitMirrorLabel')}
                        value={gitMirrorPref}
                        onChange={(e) => setGitMirrorPref(e.target.value as GitMirrorChoice)}
                        className="h-8 text-[12px]"
                      >
                        <option value="auto">
                          {isWindowsHost ? t('settings.gitMirrorAuto') : t('settings.gitMirrorAutoPosix')}
                        </option>
                        {isWindowsHost && (
                          <option value="npmmirror">{t('settings.gitMirrorNpmmirror')}</option>
                        )}
                        {isWindowsHost && (
                          <option value="huaweicloud">{t('settings.gitMirrorHuaweicloud')}</option>
                        )}
                        <option value="github">{t('settings.gitMirrorGithub')}</option>
                      </Select>
                    </div>
                  )}

                  {/* Active Git installation progress card */}
                  {isGitInstalling && effectiveGitInstall && (
                    <div
                      data-testid="git-install-progress"
                      className={cn(
                        'rounded-[6px] border p-3.5 flex flex-col gap-3',
                        effectiveGitInstall.stalled
                          ? 'border-brass-rule bg-brass-tint/40'
                          : 'border-rule bg-canvas',
                      )}
                    >
                      <ol className="flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[11px]">
                        {JAVA_STEPS.map((step, idx) => {
                          const done = currentGitStepIdx > idx;
                          const active = currentGitStepIdx === idx;
                          return (
                            <li
                              key={step.id}
                              className={cn(
                                'inline-flex items-center gap-1.5',
                                done
                                  ? 'text-patina'
                                  : active
                                    ? effectiveGitInstall.stalled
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

                      <div
                        role="progressbar"
                        aria-valuemin={0}
                        aria-valuemax={100}
                        aria-valuenow={gitPct ?? undefined}
                        className="relative h-2 w-full overflow-hidden rounded-full bg-elevated"
                      >
                        {gitPct !== null ? (
                          <div
                            className={cn(
                              'h-full rounded-full transition-[width] duration-200 ease-out',
                              effectiveGitInstall.stalled || effectiveGitInstall.state === 'cancelling'
                                ? 'bg-brass'
                                : 'bg-patina',
                            )}
                            style={{ width: `${Math.min(100, Math.max(2, gitPct))}%` }}
                          />
                        ) : (
                          <div
                            className={cn(
                              'foundry-progress-indeterminate h-full rounded-full',
                              effectiveGitInstall.stalled || effectiveGitInstall.state === 'cancelling'
                                ? 'bg-brass'
                                : 'bg-patina',
                            )}
                          />
                        )}
                      </div>

                      <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-[11px] tabular-nums text-ink-secondary">
                        <span>
                          {effectiveGitInstall.stage === 'downloading'
                            ? effectiveGitInstall.total_bytes
                              ? `${formatBytes(effectiveGitInstall.downloaded_bytes)} / ${formatBytes(effectiveGitInstall.total_bytes)}${gitPct !== null ? ` (${gitPct}%)` : ''}`
                              : formatBytes(effectiveGitInstall.downloaded_bytes)
                            : effectiveGitInstall.stage === 'extracting'
                              ? effectiveGitInstall.total_entries
                                ? t('settings.javaExtractProgress', {
                                    done: formatInteger(effectiveGitInstall.extracted_entries),
                                    total: formatInteger(effectiveGitInstall.total_entries),
                                  })
                                : t('settings.javaExtractCount', {
                                    done: formatInteger(effectiveGitInstall.extracted_entries),
                                  })
                              : gitStageDesc}
                        </span>
                        <span className="flex flex-wrap items-center gap-2 text-ink-muted">
                          {effectiveGitInstall.stage === 'downloading' &&
                            effectiveGitInstall.speed_bps != null && (
                              <span>{formatTransferRate(effectiveGitInstall.speed_bps)}</span>
                            )}
                          {effectiveGitInstall.stage === 'downloading' &&
                            effectiveGitInstall.eta_seconds != null &&
                            effectiveGitInstall.eta_seconds > 0 &&
                            effectiveGitInstall.eta_seconds < 86400 && (
                              <span>
                                ·{' '}
                                {t('settings.javaEta', {
                                  eta: formatShortElapsed(effectiveGitInstall.eta_seconds),
                                })}
                              </span>
                            )}
                          <span>
                            {effectiveGitInstall.stage === 'downloading' &&
                            effectiveGitInstall.speed_bps != null
                              ? '· '
                              : ''}
                            {t('settings.javaElapsed', {
                              elapsed: formatShortElapsed(effectiveGitInstall.elapsed_seconds),
                            })}
                          </span>
                        </span>
                      </div>

                      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-rule/70 pt-2.5">
                        <div className="flex flex-wrap items-center gap-2 text-[11px] text-ink-muted min-w-0">
                          <span className="truncate">
                            {t('settings.javaSourceCurrent', {
                              source: effectiveGitInstall.source_host
                                ? `${gitMirrorDisplayName(activeGitMirrorId)} (${effectiveGitInstall.source_host})`
                                : gitMirrorDisplayName(activeGitMirrorId),
                            })}
                          </span>
                          {effectiveGitInstall.fallback_used && (
                            <span className="rounded-[3px] border border-brass-rule bg-brass-tint px-1.5 py-0.5 text-[10px] font-medium text-brass">
                              {t('settings.javaFallbackBadge')}
                            </span>
                          )}
                        </div>
                        <Button
                          size="sm"
                          variant="danger"
                          disabled={gitRequestBusy || effectiveGitInstall.state === 'cancelling'}
                          onClick={() => void handleCancelGitInstall()}
                        >
                          <X className="h-3.5 w-3.5" />
                          {effectiveGitInstall.state === 'cancelling'
                            ? t('settings.cancellingJavaInstall')
                            : t('settings.cancelJavaInstall')}
                        </Button>
                      </div>

                      {effectiveGitInstall.stalled && (
                        <div className="rounded-[5px] border border-brass-rule bg-brass-tint p-2.5 flex flex-col gap-2 text-[11.5px] text-brass">
                          <div className="flex items-start gap-2">
                            <AlertTriangle className="h-3.5 w-3.5 shrink-0 mt-0.5" />
                            <span>{t('settings.gitStalledBanner')}</span>
                          </div>
                          <div className="flex flex-wrap items-center gap-2">
                            {isWindowsHost && alternateGitMirrorId !== activeGitMirrorId && (
                              <Button
                                size="sm"
                                variant="primary"
                                disabled={gitRequestBusy}
                                onClick={() => {
                                  setGitMirrorPref(alternateGitMirrorId);
                                  void handleStartGitInstall(
                                    effectiveGitInstall.scope ?? 'modport',
                                    alternateGitMirrorId,
                                    true,
                                  );
                                }}
                              >
                                {t('settings.javaSwitchMirror', {
                                  source: gitMirrorDisplayName(alternateGitMirrorId),
                                })}
                              </Button>
                            )}
                            <Button
                              size="sm"
                              onClick={() => void handleOpenGitManualDownload(alternateGitMirrorId)}
                            >
                              <ExternalLink className="h-3.5 w-3.5" />
                              {t('settings.javaManualDownload')}
                            </Button>
                            {capabilities.local_folder_picker && (
                              <Button
                                size="sm"
                                disabled={gitRequestBusy}
                                onClick={() => void handleSelectLocalGit()}
                              >
                                <FolderOpen className="h-3.5 w-3.5" />
                                {t('settings.selectLocalGit')}
                              </Button>
                            )}
                          </div>
                        </div>
                      )}
                    </div>
                  )}

                  {/* Persistent inline Git failure diagnostic card */}
                  {isGitRow && !chk.ready && !isGitInstalling && showGitFailedCard && effectiveGitInstall && (
                    <div
                      data-testid="git-install-error"
                      className="rounded-[6px] border border-oxide-rule bg-oxide-tint p-3 flex flex-col gap-2.5 text-[11.5px]"
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="flex items-start gap-2 min-w-0">
                          <AlertCircle className="h-4 w-4 shrink-0 text-oxide-text mt-0.5" />
                          <div className="min-w-0">
                            <div className="font-semibold text-oxide-text">
                              {t('settings.gitFailedTitle', {
                                stage: stageDisplayName(effectiveGitInstall.error_stage),
                              })}
                            </div>
                            {effectiveGitInstall.error && (
                              <div className="mt-0.5 font-mono text-[11px] text-ink-secondary wrap-anywhere">
                                {effectiveGitInstall.error}
                              </div>
                            )}
                          </div>
                        </div>
                        <button
                          type="button"
                          aria-label={t('app.close')}
                          onClick={() => setDismissedGitFinishedAt(effectiveGitInstall.finished_at ?? -1)}
                          className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-[3px] text-ink-muted hover:bg-ink-primary/10 hover:text-ink-primary"
                        >
                          <X className="h-3.5 w-3.5" />
                        </button>
                      </div>
                      <div className="flex flex-wrap items-center gap-2">
                        {isWindowsHost && alternateGitMirrorId !== activeGitMirrorId && (
                          <Button
                            size="sm"
                            variant="primary"
                            disabled={checkingEnv}
                            onClick={() => {
                              setGitMirrorPref(alternateGitMirrorId);
                              void handleStartGitInstall(
                                effectiveGitInstall.scope ?? 'modport',
                                alternateGitMirrorId,
                                false,
                              );
                            }}
                          >
                            {t('settings.javaSwitchMirror', {
                              source: gitMirrorDisplayName(alternateGitMirrorId),
                            })}
                          </Button>
                        )}
                        <Button
                          size="sm"
                          disabled={checkingEnv}
                          onClick={() =>
                            void handleStartGitInstall(
                              effectiveGitInstall.scope ?? 'modport',
                              gitMirrorPref,
                              false,
                            )
                          }
                        >
                          <RefreshCw className="h-3.5 w-3.5" />
                          {t('settings.javaRetry')}
                        </Button>
                        <Button
                          size="sm"
                          onClick={() => void handleOpenGitManualDownload(activeGitMirrorId)}
                        >
                          <ExternalLink className="h-3.5 w-3.5" />
                          {t('settings.javaManualDownload')}
                        </Button>
                        {capabilities.local_folder_picker && (
                          <Button
                            size="sm"
                            disabled={checkingEnv}
                            onClick={() => void handleSelectLocalGit()}
                          >
                            <FolderOpen className="h-3.5 w-3.5" />
                            {t('settings.selectLocalGit')}
                          </Button>
                        )}
                      </div>
                    </div>
                  )}

                  {/* Cancelled Git notice */}
                  {isGitRow && !chk.ready && !isGitInstalling && showGitCancelledCard && effectiveGitInstall && (
                    <div className="flex items-center justify-between gap-2 rounded-[5px] border border-rule bg-canvas px-3 py-2 text-[11.5px] text-ink-secondary">
                      <span>{effectiveGitInstall.message || t('settings.gitCancelledNotice')}</span>
                      <button
                        type="button"
                        aria-label={t('app.dismiss')}
                        onClick={() => setDismissedGitFinishedAt(effectiveGitInstall.finished_at ?? -1)}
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
      <div className="flex min-w-0 flex-col gap-4">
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
