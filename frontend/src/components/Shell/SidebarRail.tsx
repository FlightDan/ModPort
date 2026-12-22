import { StatusMark, statusColor } from '../Workbench/StatusMark';
import {
  AlertCircle,
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  Info,
  LogOut,
  Palette,
  Plus,
  Radio,
  RefreshCw,
  Settings,
  X,
} from 'lucide-react';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type {
  BootstrapResponse,
  Capabilities,
  GitInstallStatus,
  JavaInstallStatus,
  RunDetail,
  RunSummary,
} from '../../api/types';
import { resolveSupervisorThreads } from '../../lib/chatThreads';
import type { SettingsTabId } from '../Settings/SettingsView';
import { cn } from '../ui/Primitives';

export type ActiveView = 'workbench' | 'supervisor' | 'launchpad' | 'settings';



export function SidebarRail({
  bootstrap,
  capabilities,
  runs,
  activeRunId,
  activeRun,
  activeThreadId,
  draftThreadsByRun,
  activeView,
  locale,
  javaInstall,
  gitInstall,
  mobileOpen,
  onCloseMobile,
  onSelectRun,
  onSelectSupervisorThread,
  onStartNewChat,
  onNavigate,
  onOpenSettingsTab,
  onRefresh,
  onOpenWiki,
  onToggleLanguage,
  onToggleThemeStudio,
  themeStudioOpen,
  onLogout,
}: {
  bootstrap: BootstrapResponse | null;
  capabilities: Capabilities;
  runs: RunSummary[];
  activeRunId: string | null;
  activeRun?: RunDetail | null;
  activeThreadId?: string | null;
  draftThreadsByRun?: Record<string, string[]>;
  activeView: ActiveView;
  locale: 'zh-CN' | 'en';
  javaInstall?: JavaInstallStatus | null;
  gitInstall?: GitInstallStatus | null;
  mobileOpen: boolean;
  onCloseMobile: () => void;
  onSelectRun: (runId: string, view: 'workbench' | 'supervisor') => void;
  onSelectSupervisorThread?: (runId: string, threadId: string) => void;
  onStartNewChat?: (runId: string) => void;
  onNavigate: (view: ActiveView) => void;
  onOpenSettingsTab: (tab: SettingsTabId) => void;
  onRefresh: () => void;
  onOpenWiki: () => void;
  onToggleLanguage: () => void;
  onToggleThemeStudio: () => void;
  themeStudioOpen: boolean;
  onLogout: () => void;
}) {
  const { t } = useTranslation();

  const envChecks = bootstrap?.environment?.checks ?? [];
  const requiredChecks = envChecks.filter((c) => !c.optional);
  const readyRequired = requiredChecks.filter((c) => c.ready).length;
  const envAllReady = Boolean(bootstrap?.environment?.ready);
  const effectiveJavaInstall = javaInstall ?? bootstrap?.environment?.java_install ?? null;
  const javaInstalling = Boolean(
    effectiveJavaInstall &&
      (effectiveJavaInstall.active ||
        effectiveJavaInstall.state === 'running' ||
        effectiveJavaInstall.state === 'cancelling'),
  );
  const javaInstallPct =
    javaInstalling &&
    typeof effectiveJavaInstall?.percent === 'number' &&
    Number.isFinite(effectiveJavaInstall.percent)
      ? `${Math.round(effectiveJavaInstall.percent)}%`
      : null;
  const effectiveGitInstall = gitInstall ?? bootstrap?.environment?.git_install ?? null;
  const gitInstalling = Boolean(
    effectiveGitInstall &&
      (effectiveGitInstall.active ||
        effectiveGitInstall.state === 'running' ||
        effectiveGitInstall.state === 'cancelling'),
  );
  const gitInstallPct =
    gitInstalling &&
    typeof effectiveGitInstall?.percent === 'number' &&
    Number.isFinite(effectiveGitInstall.percent)
      ? `${Math.round(effectiveGitInstall.percent)}%`
      : null;
  const anyToolchainInstalling = javaInstalling || gitInstalling;
  const activeToolchainStalled = javaInstalling
    ? Boolean(effectiveJavaInstall?.stalled)
    : Boolean(effectiveGitInstall?.stalled);
  const remoteMon = bootstrap?.remote_monitor;

  return (
    <>
      <div
        data-open={mobileOpen ? 'true' : 'false'}
        className="foundry-drawer-scrim fixed inset-0 z-30 bg-black/60 md:hidden"
        onClick={onCloseMobile}
        aria-hidden="true"
      />
      <aside
        aria-label={t('app.navAria')}
        className={cn(
          'foundry-drawer-panel fixed inset-y-0 left-0 z-40 flex w-[224px] flex-col justify-between border-r border-rule bg-rail md:static md:translate-x-0 shrink-0',
          mobileOpen ? 'translate-x-0' : '-translate-x-full',
        )}
      >
        <div className="flex flex-1 flex-col gap-3 p-3.5 pb-3 min-h-0 overflow-hidden">
          <div className="flex items-center justify-between gap-2">
            <button
              type="button"
              onClick={() => {
                if (activeRunId) onNavigate('workbench');
                else if (capabilities.create_run) onNavigate('launchpad');
                onCloseMobile();
              }}
              className="inline-flex items-center gap-2.5 text-left"
            >
              <img
                src="./brand-icon.png"
                alt=""
                aria-hidden="true"
                width={28}
                height={28}
                draggable={false}
                className="h-7 w-7 shrink-0 select-none object-contain drop-shadow-[0_1px_2px_rgba(0,0,0,0.32)]"
              />
              <span className="text-[14px] font-semibold tracking-[-0.01em] text-ink-primary">
                {t('app.name')}
              </span>
              <span className="font-mono text-[11px] font-medium text-ink-muted">
                {t('app.version')}
              </span>
            </button>
            <button
              type="button"
              onClick={onRefresh}
              title={t('app.refresh')}
              aria-label={t('app.refresh')}
              className="foundry-btn inline-flex h-6 w-6 items-center justify-center rounded-[4px] text-ink-muted hover:bg-elevated hover:text-ink-primary"
            >
              <RefreshCw className="h-3.5 w-3.5" />
            </button>
          </div>

          {capabilities.create_run ? (
            <button
              type="button"
              onClick={() => {
                onNavigate('launchpad');
                onCloseMobile();
              }}
              className={cn(
                'foundry-btn flex h-[34px] w-full items-center gap-2 rounded-[4px] border px-2.5 text-[12px] font-medium',
                activeView === 'launchpad'
                  ? 'border-patina-rule bg-patina-tint text-patina'
                  : 'border-rule bg-bench text-ink-primary hover:border-rule-strong hover:bg-elevated',
              )}
            >
              <Plus className="h-3.5 w-3.5 shrink-0" />
              <span className="truncate">{t('sidebar.newProject')}</span>
            </button>
          ) : (
            <div className="flex items-center gap-2 rounded-[4px] border border-patina-rule bg-patina-tint/70 px-2.5 py-1.5 text-[11px] font-medium text-patina">
              <Radio className="h-3.5 w-3.5 shrink-0" />
              <span className="truncate">{t('app.remoteReadonlyBadge')}</span>
            </div>
          )}

          <div className="px-0.5 pt-0.5 text-[11px] font-medium text-ink-muted">
            {t('sidebar.projectsHeading')}
          </div>

          <div className="flex flex-1 flex-col gap-1.5 overflow-y-auto min-h-0 pr-0.5">
            {runs.length === 0 ? (
              <div className="px-1 py-2 text-[12px] leading-relaxed text-ink-muted">
                {capabilities.create_run ? t('sidebar.noProjects') : t('sidebar.noProjectsWeb')}
              </div>
            ) : (
              runs.map((run) => {
                const isSelected = run.id === activeRunId;
                const projectLabel = run.project_name || run.mod_id || run.id;
                const canStartChat = Boolean(
                  capabilities.chat_supervisor && onStartNewChat && run.status !== 'abandoned',
                );
                const statusKey = `status.${run.status || 'unknown'}`;
                const statusText = t(statusKey, { defaultValue: run.status || 'unknown' });
                return (
                  <div key={run.id} className="flex flex-col gap-0.5">
                    <div
                      className={cn(
                        'group/run flex w-full items-center justify-between gap-1 rounded-[4px] border border-transparent px-2 py-1.5 text-[12px] transition-colors',
                        isSelected
                          ? 'text-ink-primary font-semibold'
                          : 'text-ink-secondary hover:bg-bench hover:text-ink-primary',
                      )}
                    >
                      <div className="flex flex-1 items-center gap-1 min-w-0">
                        <button
                          type="button"
                          onClick={() => {
                            onSelectRun(run.id, 'workbench');
                            onCloseMobile();
                          }}
                          className="inline-flex items-center gap-2 min-w-0 max-w-full text-left"
                        >
                          <StatusMark state={run.status} run />
                          <span className="truncate">{projectLabel}</span>
                        </button>
                        {canStartChat && (
                          <button
                            type="button"
                            data-testid={`sidebar-new-chat-${run.id}`}
                            aria-label={t('sidebar.newSupervisorChatFor', { project: projectLabel })}
                            title={t('sidebar.newSupervisorChat')}
                            onClick={(ev) => {
                              ev.stopPropagation();
                              onStartNewChat?.(run.id);
                              onCloseMobile();
                            }}
                            className="foundry-btn inline-flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-[3px] text-ink-muted/60 opacity-75 md:opacity-0 transition-opacity group-hover/run:opacity-80 group-focus-within/run:opacity-80 hover:!opacity-100 hover:bg-patina-tint hover:text-patina focus-visible:!opacity-100"
                          >
                            <Plus className="h-3 w-3" />
                          </button>
                        )}
                      </div>
                      {run.target_minecraft && (
                        <button
                          type="button"
                          tabIndex={-1}
                          aria-hidden="true"
                          onClick={() => {
                            onSelectRun(run.id, 'workbench');
                            onCloseMobile();
                          }}
                          className="shrink-0 font-mono text-[11px] font-normal text-ink-muted"
                        >
                          {run.target_minecraft}
                        </button>
                      )}
                    </div>

                    {isSelected && (
                      <div className="ml-2 flex flex-col gap-0.5 border-l border-rule pl-2.5">
                        <button
                          type="button"
                          onClick={() => {
                            onSelectRun(run.id, 'workbench');
                            onCloseMobile();
                          }}
                          className={cn(
                            'flex w-full items-center justify-between gap-2 rounded-[4px] border px-2 py-1 text-[12px] transition-colors',
                            activeView === 'workbench'
                              ? 'border-patina-rule bg-patina-tint text-ink-primary font-medium'
                              : 'border-transparent text-ink-secondary hover:bg-bench hover:text-ink-primary',
                          )}
                        >
                          <span>{t('sidebar.workbench')}</span>
                          <span
                            className={cn(
                              'text-[11px]',
                              statusColor(run.status, true),
                            )}
                          >
                            {statusText}
                          </span>
                        </button>

                        {capabilities.view_messages && (() => {
                          const runThreads = resolveSupervisorThreads({
                            messages: activeRun?.id === run.id ? activeRun.messages : undefined,
                            threadSummaries:
                              (activeRun?.id === run.id ? activeRun.chat_threads : undefined) ??
                              run.chat_threads,
                            draftThreadIds: draftThreadsByRun?.[run.id] ?? [],
                            includeDefaultWhenEmpty: false,
                            labels: {
                              newTitle: t('supervisor.newConversationTitle'),
                              imageOnly: t('supervisor.imageOnlyConversation'),
                            },
                          });
                          if (runThreads.length === 0) {
                            return (
                              <button
                                type="button"
                                onClick={() => {
                                  onSelectRun(run.id, 'supervisor');
                                  onCloseMobile();
                                }}
                                className={cn(
                                  'flex w-full items-center justify-between gap-2 rounded-[4px] border px-2 py-1 text-[12px] transition-colors',
                                  activeView === 'supervisor'
                                    ? 'border-patina-rule bg-patina-tint text-ink-primary font-medium'
                                    : 'border-transparent text-ink-secondary hover:bg-bench hover:text-ink-primary',
                                )}
                              >
                                <span>{t('sidebar.supervisor')}</span>
                                {(run.message_count ?? 0) > 0 && (
                                  <span className="font-mono text-[11px] text-ink-muted">
                                    {t('sidebar.msgCount', { count: run.message_count })}
                                  </span>
                                )}
                              </button>
                            );
                          }
                          const currentTid = activeThreadId ?? runThreads[0]?.id;
                          return runThreads.map((th) => {
                            const isThreadActive = activeView === 'supervisor' && currentTid === th.id;
                            return (
                              <button
                                key={th.id}
                                type="button"
                                data-sidebar-thread-id={th.id}
                                aria-current={isThreadActive ? 'true' : undefined}
                                onClick={() => {
                                  if (onSelectSupervisorThread) {
                                    onSelectSupervisorThread(run.id, th.id);
                                  } else {
                                    onSelectRun(run.id, 'supervisor');
                                  }
                                  onCloseMobile();
                                }}
                                className={cn(
                                  'flex w-full items-center justify-between gap-2 rounded-[4px] border px-2 py-1 text-[12px] transition-colors',
                                  isThreadActive
                                    ? 'border-patina-rule bg-patina-tint text-ink-primary font-medium'
                                    : 'border-transparent text-ink-secondary hover:bg-bench hover:text-ink-primary',
                                )}
                              >
                                <span className="truncate min-w-0 text-left" title={th.title}>
                                  {th.title}
                                </span>
                                <span className="shrink-0 font-mono text-[11px] text-ink-muted tabular-nums">
                                  {th.turnCount > 0
                                    ? t('sidebar.msgCount', { count: th.turnCount })
                                    : t('supervisor.newConversationBadge')}
                                </span>
                              </button>
                            );
                          });
                        })()}
                      </div>
                    )}
                  </div>
                );
              })
            )}
          </div>
        </div>

        <div className="border-t border-rule px-3 py-2.5 flex flex-col gap-1.5 shrink-0">
          {capabilities.configure_environment && (
            <button
              type="button"
              onClick={() => {
                onOpenSettingsTab('environment');
                onCloseMobile();
              }}
              className="flex w-full items-center justify-between rounded-[4px] px-2 py-1 text-[12px] text-ink-secondary hover:bg-bench hover:text-ink-primary"
            >
              <span className="inline-flex items-center gap-2">
                <span
                  className={cn(
                    'h-1.5 w-1.5 rounded-full',
                    anyToolchainInstalling
                      ? cn(
                          'status-dot-running',
                          activeToolchainStalled ? 'bg-brass' : 'bg-patina',
                        )
                      : envAllReady
                        ? 'bg-patina'
                        : 'bg-brass',
                  )}
                />
                <span
                  className={
                    anyToolchainInstalling
                      ? activeToolchainStalled
                        ? 'text-brass'
                        : 'text-patina'
                      : envAllReady
                        ? 'text-patina'
                        : 'text-brass'
                  }
                >
                  {javaInstalling
                    ? t('sidebar.installingJava')
                    : gitInstalling
                      ? t('sidebar.installingGit')
                      : envAllReady
                        ? t('sidebar.envReady')
                        : t('sidebar.envNeedsSetup')}
                </span>
              </span>
              <span className="font-mono text-[11px] tabular-nums text-ink-muted">
                {javaInstalling
                  ? effectiveJavaInstall?.stalled
                    ? t('sidebar.installingJavaSlow')
                    : javaInstallPct || '…'
                  : gitInstalling
                    ? effectiveGitInstall?.stalled
                      ? t('sidebar.installingJavaSlow')
                      : gitInstallPct || '…'
                    : `${readyRequired}/${requiredChecks.length || 4}`}
              </span>
            </button>
          )}

          {capabilities.remote_monitor_control && (
            <button
              type="button"
              onClick={() => {
                onOpenSettingsTab('environment');
                onCloseMobile();
              }}
              className="flex w-full items-center justify-between rounded-[4px] px-2 py-1 text-[12px] text-ink-secondary hover:bg-bench hover:text-ink-primary"
            >
              <span className="inline-flex items-center gap-2">
                <span
                  className={cn(
                    'h-1.5 w-1.5 rounded-full',
                    remoteMon?.enabled ? 'bg-patina' : 'bg-ink-muted',
                  )}
                />
                <span>{t('sidebar.remoteMonitor')}</span>
              </span>
              <span
                className={cn(
                  'font-mono text-[11px]',
                  remoteMon?.enabled ? 'text-patina' : 'text-ink-muted',
                )}
              >
                {remoteMon?.enabled
                  ? t('sidebar.remoteActive', { port: remoteMon.port })
                  : t('sidebar.remoteStopped')}
              </span>
            </button>
          )}

          {capabilities.wiki_contribute && (
            <button
              type="button"
              onClick={() => {
                onOpenWiki();
                onCloseMobile();
              }}
              className="flex w-full items-center justify-between rounded-[4px] px-2 py-1 text-[12px] text-ink-secondary hover:bg-bench hover:text-ink-primary"
            >
              <span className="inline-flex items-center gap-2">
                <BookOpen className="h-3.5 w-3.5 text-ink-muted" />
                <span>{t('sidebar.wiki')}</span>
              </span>
              <span className="font-mono text-[11px] text-ink-muted">{t('sidebar.wikiTag')}</span>
            </button>
          )}

          <div className="mt-1 flex items-center justify-between gap-1.5 border-t border-rule pt-2">
            {capabilities.configure_providers ? (
              <button
                type="button"
                onClick={() => {
                  onNavigate('settings');
                  onCloseMobile();
                }}
                className={cn(
                  'flex flex-1 items-center gap-2 rounded-[4px] px-2 py-1.5 text-[12px] transition-colors',
                  activeView === 'settings'
                    ? 'bg-elevated text-ink-primary font-medium'
                    : 'text-ink-secondary hover:bg-bench hover:text-ink-primary',
                )}
              >
                <Settings className="h-3.5 w-3.5 shrink-0" />
                <span className="truncate">{t('sidebar.settings')}</span>
              </button>
            ) : (
              <button
                type="button"
                onClick={onLogout}
                className="flex flex-1 items-center gap-2 rounded-[4px] px-2 py-1.5 text-[12px] text-ink-secondary hover:bg-oxide-tint hover:text-oxide-text"
              >
                <LogOut className="h-3.5 w-3.5 shrink-0" />
                <span className="truncate">{t('app.logout')}</span>
              </button>
            )}

            <button
              type="button"
              onClick={() => {
                onToggleThemeStudio();
                onCloseMobile();
              }}
              title={t('themeStudio.openStudio')}
              aria-label={t('themeStudio.openStudio')}
              aria-pressed={themeStudioOpen}
              className={cn(
                'foundry-btn inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-[4px] border transition-colors',
                themeStudioOpen
                  ? 'border-patina-rule bg-patina-tint text-patina'
                  : 'border-transparent text-ink-secondary hover:bg-bench hover:text-ink-primary',
              )}
            >
              <Palette className="h-3.5 w-3.5" />
            </button>

            <button
              type="button"
              onClick={onToggleLanguage}
              title={t('app.switchLanguage')}
              aria-label={t('app.switchLanguage')}
              className="foundry-btn rounded-[4px] px-2 py-1.5 text-[11px] font-medium text-ink-secondary hover:bg-bench hover:text-ink-primary"
            >
              {locale === 'zh-CN' ? '中文' : 'EN'}
            </button>
          </div>
        </div>
      </aside>
    </>
  );
}

export function MobileBar({
  projectTitle,
  onOpenSidebar,
  onToggleThemeStudio,
  themeStudioOpen,
}: {
  projectTitle: string;
  onOpenSidebar: () => void;
  onToggleThemeStudio: () => void;
  themeStudioOpen: boolean;
}) {
  const { t } = useTranslation();
  return (
    <header className="flex h-12 items-center justify-between gap-3 border-b border-rule bg-rail px-3 md:hidden shrink-0">
      <div className="flex items-center gap-2.5 min-w-0">
        <button
          type="button"
          onClick={onOpenSidebar}
          aria-label={t('app.toggleSidebar')}
          className="foundry-btn inline-flex h-8 w-8 items-center justify-center rounded-[4px] border border-rule bg-bench text-ink-primary"
        >
          <span className="flex flex-col gap-1">
            <span className="h-[1.5px] w-3.5 bg-current" />
            <span className="h-[1.5px] w-3.5 bg-current" />
            <span className="h-[1.5px] w-3.5 bg-current" />
          </span>
        </button>
        <img
          src="./brand-icon.png"
          alt=""
          aria-hidden="true"
          width={26}
          height={26}
          draggable={false}
          className="h-[26px] w-[26px] shrink-0 select-none object-contain drop-shadow-[0_1px_2px_rgba(0,0,0,0.32)]"
        />
        <span className="text-[13px] font-semibold text-ink-primary">{t('app.name')}</span>
        <span className="font-mono text-[11px] text-ink-muted">{t('app.version')}</span>
      </div>
      <div className="flex items-center gap-2 min-w-0">
        <span className="truncate text-[12px] text-ink-secondary max-w-[140px]">{projectTitle}</span>
        <button
          type="button"
          onClick={onToggleThemeStudio}
          title={t('themeStudio.openStudio')}
          aria-label={t('themeStudio.openStudio')}
          aria-pressed={themeStudioOpen}
          className={cn(
            'foundry-btn inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-[4px] border',
            themeStudioOpen
              ? 'border-patina-rule bg-patina-tint text-patina'
              : 'border-rule bg-bench text-ink-secondary',
          )}
        >
          <Palette className="h-3.5 w-3.5" />
        </button>
      </div>
    </header>
  );
}

export function TopBanner({
  banner,
  onDismiss,
}: {
  banner: { kind: 'info' | 'success' | 'error' | 'warning'; text: string } | null;
  onDismiss: () => void;
}) {
  const [retained, setRetained] = useState(banner);

  useEffect(() => {
    if (banner) {
      setRetained(banner);
    }
  }, [banner]);

  const isOpen = Boolean(banner);
  const active = banner ?? retained;

  const Icon =
    active?.kind === 'success'
      ? CheckCircle2
      : active?.kind === 'error'
        ? AlertCircle
        : active?.kind === 'warning'
          ? AlertTriangle
          : Info;

  return (
    <div
      role={active ? 'status' : undefined}
      aria-live="polite"
      aria-hidden={!isOpen}
      data-open={isOpen ? 'true' : 'false'}
      onTransitionEnd={(ev) => {
        if (
          ev.target === ev.currentTarget &&
          !banner &&
          (ev.propertyName === 'grid-template-rows' || ev.propertyName === 'opacity')
        ) {
          setRetained(null);
        }
      }}
      className="foundry-banner shrink-0"
    >
      <div className="foundry-banner-inner">
        <div
          className={cn(
            'flex items-center justify-between gap-3 border-b border-l-[3px] px-4 py-2.5 text-[12.5px] font-medium',
            active?.kind === 'success' &&
              'border-b-banner-success-border border-l-banner-success-accent bg-banner-success-bg text-banner-success-ink',
            active?.kind === 'error' &&
              'border-b-banner-error-border border-l-banner-error-accent bg-banner-error-bg text-banner-error-ink',
            active?.kind === 'warning' &&
              'border-b-banner-warning-border border-l-banner-warning-accent bg-banner-warning-bg text-banner-warning-ink',
            (!active || active.kind === 'info') &&
              'border-b-banner-info-border border-l-banner-info-accent bg-banner-info-bg text-banner-info-ink',
          )}
        >
          <span className="inline-flex items-center gap-2.5 min-w-0">
            <Icon className="h-4 w-4 shrink-0" />
            <span className="break-words leading-snug">{active?.text ?? ''}</span>
          </span>
          <button
            type="button"
            tabIndex={isOpen ? 0 : -1}
            disabled={!isOpen}
            aria-label="Dismiss notification"
            onClick={onDismiss}
            className="foundry-banner-dismiss inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-[4px] hover:bg-ink-primary/10"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>
    </div>
  );
}
