import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api } from './api/client';
import { getBridge } from './api/transport';
import type {
  BootstrapResponse,
  Capabilities,
  GitInstallStatus,
  JavaInstallStatus,
  RunArtifactResponse,
  RunDetail,
  RunSummary,
  UpdateStatus,
} from './api/types';
import { LoginPage } from './components/Auth/LoginPage';
import { LaunchpadView } from './components/Launchpad/LaunchpadView';
import {
  ArtifactModal,
  CancelRunModal,
  ReworkModal,
  WikiModal,
} from './components/Modals/AllModals';
import { SettingsView, type SettingsTabId } from './components/Settings/SettingsView';
import { MobileBar, SidebarRail, TopBanner, type ActiveView } from './components/Shell/SidebarRail';
import {
  DEFAULT_SUPERVISOR_THREAD_ID,
  SupervisorView,
  createSupervisorThreadId,
  normalizeSupervisorThreadId,
  seedChatAttachmentPreview,
  type PendingChatImage,
} from './components/Supervisor/SupervisorView';
import { ThemeStudioDrawer } from './components/ThemeStudio/ThemeStudioDrawer';
import { WorkbenchView } from './components/Workbench/WorkbenchView';
import { applyLocale, type AppLocale } from './i18n';
import { createInitialLaunchpadDraft, type LaunchpadDraft } from './lib/draftStore';
import { generateUuidHex } from './lib/format';
import type { WorkbenchTask } from './lib/stageMap';
import { useThemeStudio } from './lib/useThemeStudio';

const DEFAULT_CAPABILITIES: Capabilities = {
  view_runs: true,
  rework_run: true,
  view_artifacts: true,
  view_messages: true,
  create_run: false,
  cancel_run: false,
  chat_supervisor: false,
  configure_providers: false,
  configure_roles: false,
  configure_billing: false,
  configure_environment: false,
  local_folder_picker: false,
  open_workspace: false,
  open_artifacts: false,
  open_data_dir: false,
  wiki_contribute: false,
  remote_monitor_control: false,
  app_updates: false,
};

const DEFAULT_UPDATE_STATUS: UpdateStatus = {
  status: 'idle',
  currentVersion: '2.0.0',
  latestVersion: null,
  releaseUrl: null,
  checkedAt: null,
  errorCode: null,
};

export function App() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();

  const [locale, setLocale] = useState<AppLocale>('zh-CN');
  const [activeView, setActiveView] = useState<ActiveView>('workbench');
  const [settingsTab, setSettingsTab] = useState<SettingsTabId>('providers');
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const pendingCreatedRunIdRef = useRef<string | null>(null);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [banner, setBanner] = useState<{
    kind: 'info' | 'success' | 'error' | 'warning';
    text: string;
  } | null>(null);

  // Persistent drafts across view & language switches
  const [launchpadDraft, setLaunchpadDraft] = useState<LaunchpadDraft>(() =>
    createInitialLaunchpadDraft(),
  );
  const [chatDrafts, setChatDrafts] = useState<Record<string, string>>({});
  const [attachedNodes, setAttachedNodes] = useState<Record<string, string | null>>({});
  const [attachedImagesMap, setAttachedImagesMap] = useState<Record<string, PendingChatImage[]>>({});
  const [activeThreads, setActiveThreads] = useState<Record<string, string>>({});
  const [draftThreads, setDraftThreads] = useState<Record<string, string[]>>({});
  const [supervisorFocusNonce, setSupervisorFocusNonce] = useState(0);
  const [sendingChat, setSendingChat] = useState(false);
  const [focusedTaskId, setFocusedTaskId] = useState<string | null>(null);

  // Live SSE sync indicator
  const [sseStatus, setSseStatus] = useState<'connecting' | 'connected' | 'reconnecting'>('connecting');
  const [lastSyncedAt, setLastSyncedAt] = useState<number | null>(null);

  // Modals
  const [reworkOpen, setReworkOpen] = useState(false);
  const [reworkInitialTargets, setReworkInitialTargets] = useState<string[]>([]);
  const [reworkInitialInstructions, setReworkInitialInstructions] = useState('');
  const [reworkInitialResumeOnly, setReworkInitialResumeOnly] = useState<boolean | undefined>(undefined);
  const [resumingRun] = useState(false);
  const [artifactOpen, setArtifactOpen] = useState(false);
  const [artifactData, setArtifactData] = useState<RunArtifactResponse | null>(null);
  const [artifactLoading, setArtifactLoading] = useState(false);
  const [artifactError, setArtifactError] = useState<string | null>(null);
  const [cancelOpen, setCancelOpen] = useState(false);
  const [wikiOpen, setWikiOpen] = useState(false);
  const [wikiDistillNonce, setWikiDistillNonce] = useState(0);
  const [updateStatus, setUpdateStatus] = useState<UpdateStatus>(DEFAULT_UPDATE_STATUS);
  const [themeStudioOpen, setThemeStudioOpen] = useState<boolean>(() => {
    if (typeof window === 'undefined') return false;
    const params = new URLSearchParams(window.location.search);
    return params.get('theme-studio') === '1' || window.location.hash === '#theme-studio';
  });
  const [bannerPreviewIdx, setBannerPreviewIdx] = useState(0);
  const themeStudio = useThemeStudio();

  // Global shortcut Alt+Shift+T toggles Theme Studio
  useEffect(() => {
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.altKey && ev.shiftKey && ev.key.toLowerCase() === 't') {
        ev.preventDefault();
        setThemeStudioOpen((prev) => !prev);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  const notify = useCallback(
    (kind: 'info' | 'success' | 'error' | 'warning', text: string) => {
      setBanner({ kind, text });
    },
    [],
  );

  const handlePreviewBanner = useCallback(() => {
    const kinds: Array<'success' | 'info' | 'warning' | 'error'> = [
      'success',
      'info',
      'warning',
      'error',
    ];
    const kind = kinds[bannerPreviewIdx % kinds.length];
    setBannerPreviewIdx((prev) => prev + 1);
    notify(kind, t(`themeStudio.previewBannerSamples.${kind}`));
  }, [bannerPreviewIdx, notify, t]);

  // Initialize language from native bridge / localStorage
  useEffect(() => {
    let mounted = true;
    void (async () => {
      const saved = await getBridge().getLanguage();
      if (!mounted) return;
      setLocale(saved);
      await applyLocale(saved);
      const upd = await getBridge().getUpdateStatus();
      if (mounted) setUpdateStatus(upd);
    })();
    return () => {
      mounted = false;
    };
  }, []);

  const bootstrapQuery = useQuery({
    queryKey: ['bootstrap', locale],
    queryFn: () => api.bootstrap(),
    refetchInterval: 15_000,
    retry: 1,
  });

  const bootstrap = bootstrapQuery.data ?? null;
  const capabilities = bootstrap?.capabilities ?? DEFAULT_CAPABILITIES;
  const authenticated = bootstrap?.auth_state === 'authenticated';
  const runs = bootstrap?.recent_runs ?? [];

  // Shared background Java install status across views/tabs (survives EnvironmentTab unmount)
  const [javaInstallOverride, setJavaInstallOverride] = useState<JavaInstallStatus | null>(null);
  const bootstrapJavaInstall = bootstrap?.environment?.java_install ?? null;
  const effectiveJavaInstall = useMemo<JavaInstallStatus | null>(() => {
    if (javaInstallOverride && bootstrapJavaInstall) {
      const ovTs = javaInstallOverride.updated_at ?? 0;
      const bsTs = bootstrapJavaInstall.updated_at ?? 0;
      return ovTs >= bsTs ? javaInstallOverride : bootstrapJavaInstall;
    }
    return javaInstallOverride ?? bootstrapJavaInstall;
  }, [bootstrapJavaInstall, javaInstallOverride]);

  const isJavaInstallActive = Boolean(
    effectiveJavaInstall &&
      (effectiveJavaInstall.active ||
        effectiveJavaInstall.state === 'running' ||
        effectiveJavaInstall.state === 'cancelling'),
  );

  const javaInstallQuery = useQuery({
    queryKey: ['java-install-status', locale],
    queryFn: () => api.getJavaInstallStatus(),
    enabled: Boolean(authenticated && capabilities.configure_environment && isJavaInstallActive),
    refetchInterval: 750,
    retry: 1,
  });

  useEffect(() => {
    if (javaInstallQuery.data) {
      setJavaInstallOverride(javaInstallQuery.data);
    }
  }, [javaInstallQuery.data]);

  const prevJavaInstallRef = useRef<{ active: boolean; finishedAt: number | null }>({
    active: false,
    finishedAt: null,
  });

  useEffect(() => {
    if (!effectiveJavaInstall) return;
    const prev = prevJavaInstallRef.current;
    const nowActive = Boolean(
      effectiveJavaInstall.active ||
        effectiveJavaInstall.state === 'running' ||
        effectiveJavaInstall.state === 'cancelling',
    );
    const finishedAt = effectiveJavaInstall.finished_at ?? null;
    if (prev.active && !nowActive && (finishedAt === null || finishedAt !== prev.finishedAt)) {
      void queryClient.invalidateQueries({ queryKey: ['bootstrap'] });
      if (effectiveJavaInstall.state === 'succeeded') {
        notify('success', effectiveJavaInstall.message || t('settings.javaInstallSucceeded'));
      } else if (effectiveJavaInstall.state === 'failed') {
        notify('error', effectiveJavaInstall.error || t('settings.javaInstallFailed'));
      } else if (effectiveJavaInstall.state === 'cancelled') {
        notify('info', effectiveJavaInstall.message || t('settings.javaInstallCancelled'));
      }
    }
    prevJavaInstallRef.current = { active: nowActive, finishedAt };
  }, [effectiveJavaInstall, notify, queryClient, t]);

  // Shared background Git install status across views/tabs (survives EnvironmentTab unmount)
  const [gitInstallOverride, setGitInstallOverride] = useState<GitInstallStatus | null>(null);
  const bootstrapGitInstall = bootstrap?.environment?.git_install ?? null;
  const effectiveGitInstall = useMemo<GitInstallStatus | null>(() => {
    if (gitInstallOverride && bootstrapGitInstall) {
      const ovTs = gitInstallOverride.updated_at ?? 0;
      const bsTs = bootstrapGitInstall.updated_at ?? 0;
      return ovTs >= bsTs ? gitInstallOverride : bootstrapGitInstall;
    }
    return gitInstallOverride ?? bootstrapGitInstall;
  }, [bootstrapGitInstall, gitInstallOverride]);

  const isGitInstallActive = Boolean(
    effectiveGitInstall &&
      (effectiveGitInstall.active ||
        effectiveGitInstall.state === 'running' ||
        effectiveGitInstall.state === 'cancelling'),
  );

  const gitInstallQuery = useQuery({
    queryKey: ['git-install-status', locale],
    queryFn: () => api.getGitInstallStatus(),
    enabled: Boolean(authenticated && capabilities.configure_environment && isGitInstallActive),
    refetchInterval: 750,
    retry: 1,
  });

  useEffect(() => {
    if (gitInstallQuery.data) {
      setGitInstallOverride(gitInstallQuery.data);
    }
  }, [gitInstallQuery.data]);

  const prevGitInstallRef = useRef<{ active: boolean; finishedAt: number | null }>({
    active: false,
    finishedAt: null,
  });

  useEffect(() => {
    if (!effectiveGitInstall) return;
    const prev = prevGitInstallRef.current;
    const nowActive = Boolean(
      effectiveGitInstall.active ||
        effectiveGitInstall.state === 'running' ||
        effectiveGitInstall.state === 'cancelling',
    );
    const finishedAt = effectiveGitInstall.finished_at ?? null;
    if (prev.active && !nowActive && (finishedAt === null || finishedAt !== prev.finishedAt)) {
      void queryClient.invalidateQueries({ queryKey: ['bootstrap'] });
      if (effectiveGitInstall.state === 'succeeded') {
        notify('success', effectiveGitInstall.message || t('settings.gitInstallSucceeded'));
      } else if (effectiveGitInstall.state === 'failed') {
        notify('error', effectiveGitInstall.error || t('settings.gitInstallFailed'));
      } else if (effectiveGitInstall.state === 'cancelled') {
        notify('info', effectiveGitInstall.message || t('settings.gitInstallCancelled'));
      }
    }
    prevGitInstallRef.current = { active: nowActive, finishedAt };
  }, [effectiveGitInstall, notify, queryClient, t]);

  // Auto-select first run when none selected yet
  useEffect(() => {
    if (!authenticated) return;
    if (activeRunId && runs.some((r) => r.id === activeRunId)) {
      if (pendingCreatedRunIdRef.current === activeRunId) {
        pendingCreatedRunIdRef.current = null;
      }
      return;
    }
    if (
      activeRunId &&
      (pendingCreatedRunIdRef.current === activeRunId ||
        Boolean(queryClient.getQueryData(['run', activeRunId, locale])))
    ) {
      return;
    }
    if (runs.length > 0) {
      setActiveRunId(runs[0].id);
    } else if (capabilities.create_run && activeView === 'workbench') {
      setActiveView('launchpad');
    }
  }, [activeRunId, activeView, authenticated, capabilities.create_run, locale, queryClient, runs]);

  // Enforce capability boundaries if mode changes or route is restricted
  useEffect(() => {
    if (!authenticated) return;
    if (activeView === 'launchpad' && !capabilities.create_run) {
      setActiveView('workbench');
    } else if (activeView === 'settings' && !capabilities.configure_providers) {
      setActiveView('workbench');
    }
  }, [activeView, authenticated, capabilities.configure_providers, capabilities.create_run]);

  const runQuery = useQuery({
    queryKey: ['run', activeRunId, locale],
    queryFn: () => api.getRun(activeRunId!),
    enabled: Boolean(authenticated && activeRunId),
    refetchInterval: sseStatus === 'connected' ? false : 8_000,
  });

  const activeRun: RunDetail | null = runQuery.data ?? null;

  useEffect(() => {
    if (activeRun) {
      setLastSyncedAt(Math.floor(Date.now() / 1000));
    }
  }, [activeRun]);

  // Real-time SSE subscription (via Tauri Event proxy in desktop mode or EventSource in web mode)
  useEffect(() => {
    if (!authenticated || !activeRunId) return undefined;
    const unsubscribe = getBridge().subscribeRunEvents(activeRunId, {
      onStatusChange: (status) => setSseStatus(status),
      onSnapshot: (snapshot) => {
        setLastSyncedAt(Math.floor(Date.now() / 1000));
        queryClient.setQueryData(['run', activeRunId, locale], snapshot);
        if (Array.isArray(snapshot.chat_threads) || Array.isArray(snapshot.messages)) {
          queryClient.setQueryData<BootstrapResponse | undefined>(
            ['bootstrap', locale],
            (prev) => {
              if (!prev || !Array.isArray(prev.recent_runs)) return prev;
              let changed = false;
              const nextRuns = prev.recent_runs.map((r) => {
                if (r.id !== activeRunId) return r;
                const nextMsgCount = Array.isArray(snapshot.messages)
                  ? snapshot.messages.filter((m) => m.role === 'user').length
                  : r.message_count;
                changed = true;
                return {
                  ...r,
                  ...(Array.isArray(snapshot.chat_threads) ? { chat_threads: snapshot.chat_threads } : {}),
                  message_count: nextMsgCount,
                };
              });
              return changed ? { ...prev, recent_runs: nextRuns } : prev;
            },
          );
        }
      },
    });
    return () => {
      unsubscribe();
    };
  }, [activeRunId, authenticated, locale, queryClient]);

  const handleSetLocale = useCallback(
    async (next: AppLocale) => {
      const saved = await getBridge().setLanguage(next);
      setLocale(saved);
      await applyLocale(saved);
      void queryClient.invalidateQueries({ queryKey: ['bootstrap'] });
      void queryClient.invalidateQueries({ queryKey: ['run'] });
    },
    [queryClient],
  );

  const handleToggleLanguage = useCallback(() => {
    void handleSetLocale(locale === 'zh-CN' ? 'en' : 'zh-CN');
  }, [handleSetLocale, locale]);

  const refreshAll = useCallback(
    async (targetRunId?: string) => {
      await queryClient.invalidateQueries({ queryKey: ['bootstrap'] });
      const runToRefresh = targetRunId ?? activeRunId;
      if (runToRefresh) {
        await queryClient.invalidateQueries({ queryKey: ['run', runToRefresh] });
      }
    },
    [activeRunId, queryClient],
  );

  const handleOpenArtifact = useCallback(
    async (filename: string) => {
      if (!activeRunId) return;
      setArtifactOpen(true);
      setArtifactLoading(true);
      setArtifactError(null);
      setArtifactData(null);
      try {
        const res = await api.getRunArtifact(activeRunId, filename);
        setArtifactData(res);
      } catch (err) {
        setArtifactError(err instanceof Error ? err.message : String(err));
      } finally {
        setArtifactLoading(false);
      }
    },
    [activeRunId],
  );

  const handleOpenRework = useCallback(
    (task: WorkbenchTask | null, prefillInstructions = '') => {
      const avail = activeRun?.unblock_action?.available_targets ?? [];
      let matched = null;
      if (task) {
        matched =
          avail.find((tg) => tg.ticket_id === task.id) ??
          avail.find((tg) => {
            const canonical = tg.instance_key ? `${tg.role}.${tg.instance_key}` : tg.role;
            return canonical === task.id || tg.display === task.id;
          }) ??
          (() => {
            const roleMatches = avail.filter((tg) => tg.role === task.stageId);
            return roleMatches.length === 1 ? roleMatches[0] : null;
          })();
      }
      setReworkInitialTargets(matched ? [matched.ticket_id] : []);
      setReworkInitialInstructions(prefillInstructions);
      setReworkInitialResumeOnly(undefined);
      setReworkOpen(true);
    },
    [activeRun],
  );

  const handleResumeRun = useCallback(() => {
    if (!activeRunId) return;
    setReworkInitialTargets([]);
    setReworkInitialInstructions('');
    setReworkInitialResumeOnly(true);
    setReworkOpen(true);
  }, [activeRunId]);

  const handleOpenWorkspace = useCallback(async () => {
    if (!activeRunId) return;
    try {
      await getBridge().openWorkspace(activeRunId);
      notify('success', t('workbench.openedWorkspace'));
    } catch (err) {
      notify('error', err instanceof Error ? err.message : String(err));
    }
  }, [activeRunId, notify, t]);

  const handleOpenArtifactsFolder = useCallback(async () => {
    if (!activeRunId) return;
    try {
      await getBridge().openArtifacts(activeRunId);
      notify('success', t('workbench.openedArtifacts'));
    } catch (err) {
      notify('error', err instanceof Error ? err.message : String(err));
    }
  }, [activeRunId, notify, t]);

  const handleContributeWiki = useCallback(() => {
    setWikiOpen(true);
    if (activeRunId) {
      setWikiDistillNonce((n) => n + 1);
    }
  }, [activeRunId]);

  const activeRunLatestThreadId = useMemo(() => {
    const msgs = activeRun?.messages ?? [];
    if (msgs.length === 0) {
      return normalizeSupervisorThreadId(activeRun?.chat_threads?.[0]?.thread_id);
    }
    let latestTid = normalizeSupervisorThreadId(msgs[msgs.length - 1]?.thread_id);
    let latestTs = -1;
    for (const m of msgs) {
      const ts = typeof m.created === 'number' ? m.created : 0;
      if (ts >= latestTs) {
        latestTs = ts;
        latestTid = normalizeSupervisorThreadId(m.thread_id);
      }
    }
    return latestTid;
  }, [activeRun?.chat_threads, activeRun?.messages]);

  const activeThreadIdForRun = useMemo(() => {
    if (!activeRunId) return DEFAULT_SUPERVISOR_THREAD_ID;
    return activeThreads[activeRunId] || activeRunLatestThreadId;
  }, [activeRunId, activeRunLatestThreadId, activeThreads]);

  const activeDraftKey = activeRunId ? `${activeRunId}::${activeThreadIdForRun}` : '';

  const handleStartNewSupervisorChat = useCallback(
    (runId: string) => {
      const cachedRun = queryClient.getQueryData<RunDetail>(['run', runId, locale]);
      const runForCheck = activeRun?.id === runId ? activeRun : cachedRun ?? null;
      const summaryRun = runs.find((r) => r.id === runId) ?? null;
      const usedThreadIds = new Set<string>();
      for (const m of runForCheck?.messages ?? []) {
        usedThreadIds.add(normalizeSupervisorThreadId(m.thread_id));
      }
      for (const th of runForCheck?.chat_threads ?? summaryRun?.chat_threads ?? []) {
        usedThreadIds.add(normalizeSupervisorThreadId(th.thread_id));
      }
      for (const tid of draftThreads[runId] ?? []) {
        usedThreadIds.add(normalizeSupervisorThreadId(tid));
      }
      const targetThreadId =
        usedThreadIds.size === 0 ? DEFAULT_SUPERVISOR_THREAD_ID : createSupervisorThreadId();
      setDraftThreads((prev) => {
        const cur = prev[runId] ?? [];
        return cur.includes(targetThreadId)
          ? prev
          : { ...prev, [runId]: [...cur, targetThreadId] };
      });
      pendingCreatedRunIdRef.current = null;
      setActiveRunId(runId);
      setActiveThreads((prev) => ({ ...prev, [runId]: targetThreadId }));
      setSupervisorFocusNonce((n) => n + 1);
      setActiveView('supervisor');
    },
    [activeRun, draftThreads, locale, queryClient, runs],
  );

  const handleSendChat = useCallback(
    async (
      content: string,
      images?: PendingChatImage[],
      explicitThreadId?: string,
    ): Promise<boolean> => {
      if (!activeRunId || sendingChat) return false;
      const targetThreadId = normalizeSupervisorThreadId(explicitThreadId ?? activeThreadIdForRun);
      setSendingChat(true);
      try {
        const uploads =
          images && images.length > 0
            ? images.map((img) => ({
                name: img.name,
                mime_type: img.mime_type,
                data_base64: img.data_base64,
              }))
            : undefined;
        const resp = await api.sendChat(activeRunId, content, uploads, targetThreadId);
        if (images && images.length > 0 && resp.attachments && resp.attachments.length > 0) {
          resp.attachments.forEach((att, idx) => {
            const localImg = images[idx];
            if (localImg?.preview_url) {
              seedChatAttachmentPreview(activeRunId, att.id, localImg.preview_url);
            }
          });
        }
        setDraftThreads((prev) => {
          const cur = prev[activeRunId];
          if (!cur || !cur.includes(targetThreadId)) return prev;
          return { ...prev, [activeRunId]: cur.filter((id) => id !== targetThreadId) };
        });
        setActiveThreads((prev) => ({ ...prev, [activeRunId]: targetThreadId }));
        notify('success', t('supervisor.sent'));
        await refreshAll();
        return true;
      } catch (err) {
        notify('error', err instanceof Error ? err.message : String(err));
        return false;
      } finally {
        setSendingChat(false);
      }
    },
    [activeRunId, activeThreadIdForRun, notify, refreshAll, sendingChat, t],
  );

  const handleCheckUpdates = useCallback(async () => {
    setUpdateStatus((prev) => ({ ...prev, status: 'checking' }));
    try {
      const next = await getBridge().checkForUpdates();
      setUpdateStatus(next);
    } catch {
      setUpdateStatus((prev) => ({ ...prev, status: 'error', errorCode: 'offline' }));
    }
  }, []);

  const handleLogout = useCallback(async () => {
    try {
      await api.logout();
      pendingCreatedRunIdRef.current = null;
      setActiveRunId(null);
      notify('info', t('app.loggedOut'));
      await queryClient.invalidateQueries({ queryKey: ['bootstrap'] });
    } catch (err) {
      notify('error', err instanceof Error ? err.message : String(err));
    }
  }, [notify, queryClient, t]);

  const activeRunTitle = useMemo(() => {
    if (activeView === 'launchpad') return t('launchpad.title');
    if (activeView === 'settings') return t('settings.title');
    return activeRun?.project_name || runs.find((r) => r.id === activeRunId)?.project_name || 'ModPort';
  }, [activeRun?.project_name, activeRunId, activeView, runs, t]);

  // Loading bootstrap
  if (bootstrapQuery.isLoading && !bootstrap) {
    return (
      <div className="flex h-dvh items-center justify-center bg-canvas text-[13px] text-ink-secondary">
        {t('app.loading')}
      </div>
    );
  }

  // Bootstrap error
  if (bootstrapQuery.isError && !bootstrap) {
    return (
      <div className="flex h-dvh flex-col items-center justify-center gap-3 bg-canvas px-4 text-center">
        <div className="text-[14px] font-semibold text-oxide-text">
          {bootstrapQuery.error instanceof Error
            ? bootstrapQuery.error.message
            : 'Service connection failed'}
        </div>
        <button
          type="button"
          onClick={() => void bootstrapQuery.refetch()}
          className="foundry-btn rounded-[4px] border border-rule bg-bench px-4 py-2 text-[12px] text-ink-primary"
        >
          {t('app.refresh')}
        </button>
      </div>
    );
  }

  const themeDrawerNode = (
    <ThemeStudioDrawer
      open={themeStudioOpen}
      onClose={() => setThemeStudioOpen(false)}
      allThemes={themeStudio.allThemes}
      activeThemeId={themeStudio.activeThemeId}
      workingRecipe={themeStudio.workingRecipe}
      tokens={themeStudio.tokens}
      colorScheme={themeStudio.colorScheme}
      canUndo={themeStudio.canUndo}
      onSelectTheme={themeStudio.selectTheme}
      onUpdateSeed={themeStudio.updateSeed}
      onUpdateGrade={themeStudio.updateGrade}
      onResetGrade={themeStudio.resetGrade}
      onBakeGrade={themeStudio.bakeGrade}
      onSetTokenOverride={themeStudio.setTokenOverride}
      onClearTokenOverride={themeStudio.clearTokenOverride}
      onClearAllOverrides={themeStudio.clearAllOverrides}
      onFlipLightDark={themeStudio.flipLightDark}
      onResetToActivePreset={themeStudio.resetToActivePreset}
      onSaveTheme={themeStudio.saveTheme}
      onDeleteCustomTheme={themeStudio.deleteCustomTheme}
      onImportRecipe={themeStudio.importRecipe}
      onUndo={themeStudio.undo}
      onPreviewBanner={handlePreviewBanner}
      onNotify={notify}
    />
  );

  // Remote Web login gate
  if (bootstrap?.auth_state === 'login_required') {
    return (
      <>
        <LoginPage
          locale={locale}
          onToggleLanguage={handleToggleLanguage}
          onToggleThemeStudio={() => setThemeStudioOpen((prev) => !prev)}
          themeStudioOpen={themeStudioOpen}
          onAuthenticated={() => {
            void queryClient.invalidateQueries({ queryKey: ['bootstrap'] });
          }}
        />
        {themeDrawerNode}
      </>
    );
  }

  return (
    <div className="flex h-dvh w-full flex-col md:flex-row overflow-hidden bg-canvas text-ink-primary">
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-2 focus:z-50 focus:rounded-[4px] focus:bg-patina focus:px-3 focus:py-1.5 focus:font-semibold focus:text-patina-ink"
      >
        {t('app.skipToContent')}
      </a>

      <MobileBar
        projectTitle={activeRunTitle}
        onOpenSidebar={() => setMobileMenuOpen(true)}
        onToggleThemeStudio={() => setThemeStudioOpen((prev) => !prev)}
        themeStudioOpen={themeStudioOpen}
      />

      <SidebarRail
        bootstrap={bootstrap}
        capabilities={capabilities}
        runs={runs}
        activeRunId={activeRunId}
        activeRun={activeRun}
        activeThreadId={activeRunId ? activeThreadIdForRun : null}
        draftThreadsByRun={draftThreads}
        activeView={activeView}
        locale={locale}
        javaInstall={effectiveJavaInstall}
        gitInstall={effectiveGitInstall}
        mobileOpen={mobileMenuOpen}
        onCloseMobile={() => setMobileMenuOpen(false)}
        onSelectRun={(rid, view) => {
          pendingCreatedRunIdRef.current = null;
          setActiveRunId(rid);
          setActiveView(view);
        }}
        onSelectSupervisorThread={(rid, tid) => {
          pendingCreatedRunIdRef.current = null;
          setActiveRunId(rid);
          setActiveThreads((prev) => ({ ...prev, [rid]: tid }));
          setActiveView('supervisor');
        }}
        onStartNewChat={handleStartNewSupervisorChat}
        onNavigate={(view) => {
          if (view === 'settings' && activeView !== 'settings') {
            setSettingsTab('providers');
          }
          setActiveView(view);
        }}
        onOpenSettingsTab={(tab) => {
          setSettingsTab(tab);
          setActiveView('settings');
        }}
        onRefresh={() => void refreshAll()}
        onOpenWiki={() => setWikiOpen(true)}
        onToggleLanguage={handleToggleLanguage}
        onToggleThemeStudio={() => setThemeStudioOpen((prev) => !prev)}
        themeStudioOpen={themeStudioOpen}
        onLogout={() => void handleLogout()}
      />

      <main id="main-content" className="relative flex flex-1 flex-col min-w-0 min-h-0 overflow-hidden">
        <TopBanner banner={banner} onDismiss={() => setBanner(null)} />

        {activeView === 'workbench' && (
          <WorkbenchView
            run={activeRun}
            billing={bootstrap?.billing}
            capabilities={capabilities}
            sseStatus={sseStatus}
            lastSyncedAt={lastSyncedAt}
            focusedTaskId={focusedTaskId}
            onClearFocusedTask={() => setFocusedTaskId(null)}
            onRefresh={() => void refreshAll()}
            onOpenWorkspace={() => void handleOpenWorkspace()}
            onOpenArtifacts={() => void handleOpenArtifactsFolder()}
            onOpenArtifactViewer={(name) => void handleOpenArtifact(name)}
            onOpenRework={(task) => handleOpenRework(task)}
            onResumeRun={() => void handleResumeRun()}
            resumingRun={resumingRun}
            onContributeWiki={() => void handleContributeWiki()}
            onOpenCancel={() => setCancelOpen(true)}
            onOpenSupervisor={(task) => {
              if (activeRunId && task) {
                const key = `${activeRunId}::${activeThreadIdForRun}`;
                setAttachedNodes((prev) => ({ ...prev, [key]: task.id }));
              }
              setActiveView('supervisor');
            }}
            onStartNewSupervisorChat={() => {
              if (activeRunId) {
                handleStartNewSupervisorChat(activeRunId);
              }
            }}
          />
        )}

        {activeView === 'supervisor' && (
          <SupervisorView
            run={activeRun}
            capabilities={capabilities}
            globalModelConfig={bootstrap?.model_config ?? null}
            activeThreadId={activeRunId ? activeThreadIdForRun : null}
            draftThreadIds={(activeRunId && draftThreads[activeRunId]) || []}
            onSelectThread={(tid) => {
              if (!activeRunId) return;
              setActiveThreads((prev) => ({ ...prev, [activeRunId]: tid }));
            }}
            onNewThread={() => {
              if (!activeRunId) return;
              handleStartNewSupervisorChat(activeRunId);
            }}
            autoFocusNonce={supervisorFocusNonce}
            draftText={(activeDraftKey && chatDrafts[activeDraftKey]) || ''}
            onChangeDraftText={(text) => {
              if (!activeDraftKey) return;
              setChatDrafts((prev) => ({ ...prev, [activeDraftKey]: text }));
            }}
            attachedNodeId={(activeDraftKey && attachedNodes[activeDraftKey]) || null}
            onChangeAttachedNodeId={(nodeId) => {
              if (!activeDraftKey) return;
              setAttachedNodes((prev) => ({ ...prev, [activeDraftKey]: nodeId }));
            }}
            attachedImages={(activeDraftKey && attachedImagesMap[activeDraftKey]) || []}
            onChangeAttachedImages={(imgs) => {
              if (!activeDraftKey) return;
              setAttachedImagesMap((prev) => ({ ...prev, [activeDraftKey]: imgs }));
            }}
            sending={sendingChat}
            onSend={handleSendChat}
            onBackToWorkbench={() => setActiveView('workbench')}
            onPrefillRework={(instructions, task) => handleOpenRework(task, instructions)}
            onLocateNode={(taskId) => {
              setFocusedTaskId(taskId);
              setActiveView('workbench');
            }}
            onOpenArtifact={(name) => void handleOpenArtifact(name)}
            onOpenModelSettings={() => {
              setSettingsTab('roles');
              setActiveView('settings');
            }}
            onNotify={notify}
          />
        )}

        {activeView === 'launchpad' && capabilities.create_run && (
          <LaunchpadView
            bootstrap={bootstrap}
            capabilities={capabilities}
            draft={launchpadDraft}
            javaInstall={effectiveJavaInstall}
            gitInstall={effectiveGitInstall}
            onUpdateDraft={(patch) => setLaunchpadDraft((prev) => ({ ...prev, ...patch }))}
            onRunCreated={(newId, initialRun) => {
              pendingCreatedRunIdRef.current = newId;
              if (initialRun) {
                queryClient.setQueryData(['run', newId, locale], initialRun);
              }
              queryClient.setQueryData<BootstrapResponse | undefined>(
                ['bootstrap', locale],
                (prev) => {
                  if (!prev) return prev;
                  const existing = prev.recent_runs ?? [];
                  if (existing.some((r) => r.id === newId)) return prev;
                  const nowSec = initialRun?.observed_at ?? Date.now() / 1000;
                  const optimisticSummary: RunSummary = {
                    id: newId,
                    project_name: initialRun?.project_name || newId,
                    status: initialRun?.status || 'preparing',
                    source_minecraft: initialRun?.request?.source_minecraft ?? null,
                    target_minecraft: initialRun?.request?.target_minecraft ?? null,
                    source_loader: initialRun?.request?.source_loader ?? null,
                    target_loader: initialRun?.request?.target_loader ?? null,
                    branch: initialRun?.workspace_branch ?? null,
                    created_at: nowSec,
                    updated_at: nowSec,
                  };
                  return {
                    ...prev,
                    recent_runs: [optimisticSummary, ...existing],
                  };
                },
              );
              setLaunchpadDraft(
                createInitialLaunchpadDraft(bootstrap?.defaults?.default_workspace_mode ?? 'git_worktree'),
              );
              setActiveRunId(newId);
              setActiveView('workbench');
              void refreshAll(newId);
            }}
            onOpenEnvironmentSettings={() => {
              setSettingsTab('environment');
              setActiveView('settings');
            }}
            onNotify={notify}
          />
        )}

        {activeView === 'settings' && capabilities.configure_providers && (
          <SettingsView
            bootstrap={bootstrap}
            capabilities={capabilities}
            locale={locale}
            updateStatus={updateStatus}
            javaInstall={effectiveJavaInstall}
            onJavaInstallChange={(next) => {
              setJavaInstallOverride(next);
              queryClient.setQueryData(['java-install-status', locale], next);
            }}
            gitInstall={effectiveGitInstall}
            onGitInstallChange={(next) => {
              setGitInstallOverride(next);
              queryClient.setQueryData(['git-install-status', locale], next);
            }}
            activeTab={settingsTab}
            onChangeTab={setSettingsTab}
            onSetLocale={(lang) => void handleSetLocale(lang)}
            onCheckUpdates={handleCheckUpdates}
            onRefreshBootstrap={refreshAll}
            onNotify={notify}
          />
        )}
      </main>

      {/* MODALS */}
      {capabilities.rework_run && (
        <ReworkModal
          open={reworkOpen}
          onOpenChange={setReworkOpen}
          run={activeRun}
          initialTargetIds={reworkInitialTargets}
          initialInstructions={reworkInitialInstructions}
          initialResumeOnly={reworkInitialResumeOnly}
          billing={bootstrap?.billing ?? null}
          defaults={bootstrap?.defaults ?? null}
          onSubmitted={() => void refreshAll()}
          onNotify={notify}
        />
      )}

      {capabilities.view_artifacts && (
        <ArtifactModal
          open={artifactOpen}
          onOpenChange={setArtifactOpen}
          artifact={artifactData}
          loading={artifactLoading}
          error={artifactError}
        />
      )}

      {capabilities.cancel_run && (
        <CancelRunModal
          open={cancelOpen}
          onOpenChange={setCancelOpen}
          runId={activeRunId}
          onCancelled={() => void refreshAll()}
          onNotify={notify}
        />
      )}

      {capabilities.wiki_contribute && (
        <WikiModal
          open={wikiOpen}
          onOpenChange={setWikiOpen}
          activeRunId={activeRunId}
          autoDistillNonce={wikiDistillNonce}
          onNotify={notify}
        />
      )}

      {themeDrawerNode}
    </div>
  );
}

export default App;
