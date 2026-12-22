import { StatusMark, toneFor, statusColor } from './StatusMark';
import { Pause, Play, RefreshCw, RotateCcw } from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { BillingSettings, Capabilities, RunDetail } from '../../api/types';
import { estimateRunCost, formatDuration, formatMoney, formatTokens } from '../../lib/format';
import {
  RAIL_PHASES,
  buildBootstrapNode0Task,
  computePhaseStates,
  defaultActivePhase,
  extractWorkbenchTasks,
  isBootstrapPhaseVisible,
  isFaultState,
  isTerminalRunStatus,
  type NormalizedTaskState,
  type WorkbenchPhaseId,
  type WorkbenchTask,
} from '../../lib/stageMap';
import { DeliveryView } from '../Delivery/DeliveryView';
import { Button, StatusPill, cn } from '../ui/Primitives';
import { DagTopologyPane } from './DagTopologyPane';
import { DockedInspector } from './DockedInspector';
import { TaskListPane } from './TaskListPane';

export function WorkbenchView({
  run,
  billing,
  capabilities,
  sseStatus,
  lastSyncedAt,
  focusedTaskId,
  onClearFocusedTask,
  onRefresh,
  onOpenWorkspace,
  onOpenArtifacts,
  onOpenArtifactViewer,
  onOpenRework,
  onResumeRun,
  resumingRun = false,
  onContributeWiki,
  onOpenCancel,
  onOpenSupervisor,
  onStartNewSupervisorChat,
}: {
  run: RunDetail | null;
  billing: BillingSettings | null | undefined;
  capabilities: Capabilities;
  sseStatus: 'connecting' | 'connected' | 'reconnecting';
  lastSyncedAt: number | null;
  focusedTaskId: string | null;
  onClearFocusedTask: () => void;
  onRefresh: () => void;
  onOpenWorkspace: () => void;
  onOpenArtifacts: () => void;
  onOpenArtifactViewer: (filename: string) => void;
  onOpenRework: (task: WorkbenchTask | null) => void;
  onResumeRun?: () => void;
  resumingRun?: boolean;
  onContributeWiki: () => void;
  onOpenCancel: () => void;
  onOpenSupervisor: (task: WorkbenchTask | null) => void;
  onStartNewSupervisorChat?: () => void;
}) {
  const { t } = useTranslation();
  const [viewMode, setViewMode] = useState<'list' | 'dag'>('list');
  const [selectedPhase, setSelectedPhase] = useState<WorkbenchPhaseId | null>(null);
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);

  const workflowTasks = useMemo(() => extractWorkbenchTasks(run), [run]);
  const showBootstrap = useMemo(
    () => isBootstrapPhaseVisible(run, workflowTasks),
    [run, workflowTasks],
  );
  const node0Task = useMemo(() => {
    if (!showBootstrap || !run) return null;
    return buildBootstrapNode0Task(run, {
      title: t('bootstrapStage.nodeTitle'),
      objective: t('bootstrapStage.nodeObjective'),
      fallbackDetail: t('bootstrapStage.waitingOutput'),
    });
  }, [run, showBootstrap, t]);

  const tasks = useMemo(
    () => (showBootstrap && node0Task ? [node0Task] : workflowTasks),
    [node0Task, showBootstrap, workflowTasks],
  );
  const phaseStates = useMemo(() => computePhaseStates(run, workflowTasks), [run, workflowTasks]);
  const autoPhase = useMemo<WorkbenchPhaseId>(
    () => (showBootstrap ? 'bootstrap' : defaultActivePhase(run, phaseStates)),
    [phaseStates, run, showBootstrap],
  );

  // Reset phase selection when switching runs
  useEffect(() => {
    setSelectedPhase(null);
    setSelectedTaskId(null);
  }, [run?.id]);

  // Automatically dismiss Stage 0 selection and step into Stage 1 once Node 0 completes
  useEffect(() => {
    if (!showBootstrap && selectedPhase === 'bootstrap') {
      setSelectedPhase(null);
      setSelectedTaskId(null);
    }
  }, [selectedPhase, showBootstrap]);

  // Jump to focused task when coming from Supervisor
  useEffect(() => {
    if (!focusedTaskId) return;
    const match = tasks.find((tk) => tk.id === focusedTaskId);
    if (match) {
      setSelectedPhase(match.phase);
      setSelectedTaskId(match.id);
    }
    onClearFocusedTask();
  }, [focusedTaskId, onClearFocusedTask, tasks]);

  const activePhase = selectedPhase ?? autoPhase;

  const selectedTask = useMemo(() => {
    if (selectedTaskId) {
      const exact = tasks.find((tk) => tk.id === selectedTaskId);
      if (exact) return exact;
    }
    const phaseTasks = tasks.filter((tk) => tk.phase === activePhase);
    const activePhaseTasks = phaseTasks.filter((tk) => !tk.reworked);
    const activeAll = tasks.filter((tk) => !tk.reworked);
    return (
      activePhaseTasks.find((tk) => tk.state === 'running') ??
      activePhaseTasks.find((tk) => isFaultState(tk.state)) ??
      activePhaseTasks.find((tk) => tk.state === 'queued') ??
      activePhaseTasks[0] ??
      phaseTasks[0] ??
      activeAll.find((tk) => isFaultState(tk.state)) ??
      activeAll.find((tk) => tk.state === 'running') ??
      activeAll[0] ??
      tasks[0] ??
      null
    );
  }, [activePhase, selectedTaskId, tasks]);

  if (!run) {
    return (
      <div className="flex flex-1 flex-col items-center justify-center p-8 text-center">
        <h2 className="text-[16px] font-semibold text-ink-primary">{t('workbench.noRunSelected')}</h2>
        <p className="mt-2 max-w-[420px] text-[12.5px] text-ink-secondary">
          {capabilities.create_run ? t('workbench.noRunSelectedDesc') : t('workbench.noRunSelectedWebDesc')}
        </p>
      </div>
    );
  }

  const runStatus = run.status || run.state || 'unknown';
  const isTerminal = isTerminalRunStatus(runStatus) || runStatus === 'abandoned';
  const runTone = toneFor(runStatus, true);

  const srcVer = run.request?.source_minecraft || '';
  const tgtVer = run.request?.target_minecraft || '';
  const branch = run.workspace?.branch || run.workspace_branch;
  const usedTokens = run.budget?.used_tokens;
  const costEst = estimateRunCost(run, billing);
  const currency = billing?.currency ?? 'USD';
  const softAlertUsd = billing?.soft_alert_usd ?? null;
  const costOverAlert =
    softAlertUsd != null && costEst.totalUsd != null && costEst.totalUsd > softAlertUsd;

  const isDeliveryPhase = activePhase === 'delivery';
  const showGameplayBadge =
    runStatus === 'succeeded' || Boolean(run.delivery?.all_hard_gates_passed);
  const scopeText =
    run.request?.validation_scope === 'compile_package'
      ? t('workbench.scopeCompile')
      : t('workbench.scopeFull');
  const blockKind = run.unblock_action?.block_kind;
  const canUnblock = run.unblock_action?.can_unblock;
  const disabledReason = run.unblock_action?.disabled_reason;
  const hasFaultWithStoppedDriver =
    !showBootstrap &&
    run.driver_health?.lease_held === false &&
    workflowTasks.some((tk) => !tk.reworked && isFaultState(tk.state));
  const isBlockedOrPaused =
    runStatus === 'cancelled' ||
    runStatus === 'failed' ||
    runStatus === 'blocked' ||
    runStatus === 'interrupted' ||
    runStatus === 'waiting' ||
    runStatus === 'stopped' ||
    blockKind === 'user_cancelled' ||
    blockKind === 'driver_interrupted' ||
    blockKind === 'watchdog_breaker' ||
    blockKind === 'parked_escalated' ||
    blockKind === 'converge_breaker' ||
    blockKind === 'failed' ||
    blockKind === 'budget_exhausted' ||
    blockKind === 'research_import_required' ||
    hasFaultWithStoppedDriver;
  const showResumeSlot =
    Boolean(onResumeRun) &&
    capabilities.rework_run &&
    !showBootstrap &&
    runStatus !== 'succeeded' &&
    runStatus !== 'abandoned' &&
    runStatus !== 'superseded' &&
    blockKind !== 'terminal' &&
    blockKind !== 'post_delivery_rework' &&
    disabledReason !== 'superseded' &&
    isBlockedOrPaused;
  const isBudgetExhausted =
    blockKind === 'budget_exhausted' || disabledReason === 'budget_or_quota_exhausted';
  const canResumeInPlace =
    showResumeSlot &&
    (canUnblock !== false || isBudgetExhausted || Boolean(run.unblock_action?.can_extend_budget));
  const resumeDisabledReason =
    !showResumeSlot || canResumeInPlace
      ? undefined
      : blockKind === 'research_import_required' || disabledReason === 'research_import_required'
        ? t('workbench.resumeDisabledResearch')
        : t('workbench.resumeDisabledUnavailable');
  const isActivelyRunning =
    !isTerminal &&
    !isBlockedOrPaused &&
    (runStatus === 'running' ||
      runStatus === 'queued' ||
      runStatus === 'preparing' ||
      runStatus === 'preparing_workspace' ||
      runStatus === 'submitting' ||
      runStatus === 'launching');
  const canPauseRun = Boolean(capabilities.cancel_run && isActivelyRunning && !showResumeSlot);

  return (
    <div className="flex flex-1 flex-col min-w-0 min-h-0 overflow-hidden">
      {/* TOP PROJECT BAR */}
      <header className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 border-b border-rule bg-canvas px-5 py-3 shrink-0">
        <div className="flex flex-wrap items-center gap-2.5 min-w-0">
          <h1 className="text-[16px] font-semibold tracking-[-0.01em] text-ink-primary truncate max-w-[260px]">
            {run.project_name || run.mod_id || run.id}
          </h1>
          {(srcVer || tgtVer) && (
            <span className="rounded-[4px] border border-rule bg-bench px-2 py-0.5 font-mono text-[11px] text-ink-secondary">
              {srcVer || '?'} → {tgtVer || '?'}
            </span>
          )}
          <StatusPill tone={runTone}>
            <StatusMark state={runStatus} run />
            {t(`status.${runStatus}`, { defaultValue: runStatus })}
          </StatusPill>
          {showGameplayBadge && (
            <StatusPill tone="brass" dot>
              {t('status.gameplayPending')}
            </StatusPill>
          )}
          {branch && (
            <span className="font-mono text-[11.5px] text-ink-muted">
              {t('workbench.branch', { branch })}
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="mr-1 flex items-center gap-3 font-mono text-[11.5px] text-ink-secondary tabular-nums">
            <span>{formatDuration(run.elapsed_seconds)}</span>
            {usedTokens != null && <span>{formatTokens(usedTokens)} tok</span>}
            {costEst.totalUsd != null && (
              <span className={costOverAlert ? 'text-brass font-semibold' : undefined}>
                ~{formatMoney(costEst.totalUsd, currency)}
              </span>
            )}
          </div>

          {capabilities.open_workspace && run.workspace?.path && (
            <Button size="sm" onClick={onOpenWorkspace}>
              {t('workbench.openWorkspace')}
            </Button>
          )}

          {capabilities.open_artifacts && isDeliveryPhase && (
            <Button size="sm" variant="primary" onClick={onOpenArtifacts}>
              {t('workbench.openArtifacts')}
            </Button>
          )}

          {capabilities.wiki_contribute && (
            <Button size="sm" onClick={onContributeWiki}>
              {t('workbench.contributeWiki')}
            </Button>
          )}

          <Button size="sm" onClick={onRefresh} title={t('app.refresh')} aria-label={t('app.refresh')}>
            <RefreshCw className="h-3.5 w-3.5" />
          </Button>
        </div>
      </header>

      {/* STAGE HORIZONTAL RAIL (with transient Stage 0 during initialization) + VIEW SWITCH */}
      <nav
        aria-label={t('stages.railAria')}
        className="flex flex-wrap items-center justify-between gap-2 border-b border-rule bg-canvas px-5 shrink-0"
      >
        <div className="flex items-center gap-1 overflow-x-auto">
          {(showBootstrap ? (['bootstrap', ...RAIL_PHASES] as const) : RAIL_PHASES).map((phase, idx) => {
            const st: NormalizedTaskState =
              phase === 'bootstrap' ? (node0Task?.state ?? 'running') : phaseStates[phase];
            const isCurrent = activePhase === phase;
            return (
              <div
                key={phase}
                data-stage-phase={phase}
                className="flex items-center"
              >
                {idx > 0 && <span className="mx-1.5 h-[1px] w-4 bg-rule shrink-0" />}
                <button
                  type="button"
                  onClick={() => { setSelectedPhase(phase); setSelectedTaskId(null); }}
                  className={cn(
                    'relative inline-flex items-center gap-1.5 py-2.5 px-1.5 text-[12px] whitespace-nowrap transition-colors',
                    statusColor(st), isCurrent && 'font-semibold',
                  )}
                >
                  <StatusMark state={st} />
                  <span>{t(`stages.${phase}`)}</span>
                  {isCurrent && (
                    <span className="absolute inset-x-0 bottom-0 h-[2px] bg-patina" />
                  )}
                </button>
              </div>
            );
          })}
        </div>

        <div className="py-1.5">
          {isDeliveryPhase ? (
            <span className="text-[11.5px] text-ink-muted">{scopeText}</span>
          ) : (
            <div
              role="tablist"
              aria-label={t('workbench.viewSwitchAria')}
              className="inline-flex rounded-[4px] border border-rule bg-rail p-0.5"
            >
              <button
                type="button"
                role="tab"
                aria-selected={viewMode === 'list'}
                onClick={() => setViewMode('list')}
                className={cn(
                  'rounded-[3px] px-2.5 py-1 text-[11.5px] font-medium transition-colors',
                  viewMode === 'list'
                    ? 'bg-elevated text-ink-primary'
                    : 'text-ink-muted hover:text-ink-secondary',
                )}
              >
                {t('workbench.taskList')}
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={viewMode === 'dag'}
                onClick={() => setViewMode('dag')}
                className={cn(
                  'rounded-[3px] px-2.5 py-1 text-[11.5px] font-medium transition-colors',
                  viewMode === 'dag'
                    ? 'bg-elevated text-ink-primary'
                    : 'text-ink-muted hover:text-ink-secondary',
                )}
              >
                {t('workbench.topology')}
              </button>
            </div>
          )}
        </div>
      </nav>

      {/* BODY: Delivery (05) OR TaskList/DAG (01a/01b) + Docked Inspector */}
      {isDeliveryPhase ? (
        <div className="flex flex-1 flex-col min-h-0 overflow-hidden">
          <DeliveryView
            run={run}
            capabilities={capabilities}
            onOpenArtifact={onOpenArtifactViewer}
            onOpenArtifactsFolder={onOpenArtifacts}
            onStartIssueRework={onStartNewSupervisorChat ?? (() => onOpenSupervisor(null))}
          />
          {(showResumeSlot || canPauseRun || capabilities.rework_run) && (
            <div className="flex items-center justify-end gap-1.5 border-t border-rule bg-rail/70 px-5 py-2.5 shrink-0">
              {showResumeSlot && onResumeRun && (
                <button
                  type="button"
                  disabled={resumingRun || !canResumeInPlace}
                  title={!canResumeInPlace ? resumeDisabledReason : undefined}
                  onClick={canResumeInPlace ? onResumeRun : undefined}
                  className="foundry-btn inline-flex h-7 items-center gap-1.5 rounded-[4px] border border-patina/30 bg-patina/8 px-2.5 text-[11.5px] font-medium text-patina/85 transition-colors hover:border-patina/55 hover:bg-patina/16 hover:text-patina disabled:opacity-45 disabled:cursor-not-allowed"
                >
                  <Play className="h-3 w-3 opacity-80" />
                  <span>{resumingRun ? t('workbench.resumingInPlace') : t('workbench.resumeInPlace')}</span>
                </button>
              )}
              {canPauseRun && (
                <button
                  type="button"
                  onClick={onOpenCancel}
                  className="foundry-btn inline-flex h-7 items-center gap-1.5 rounded-[4px] border border-rule/60 bg-elevated/30 px-2.5 text-[11.5px] font-medium text-ink-secondary/80 transition-colors hover:border-oxide-rule/65 hover:bg-oxide-tint/40 hover:text-oxide-text"
                >
                  <Pause className="h-3 w-3 opacity-75" />
                  <span>{t('workbench.pauseRun')}</span>
                </button>
              )}
              {capabilities.rework_run && (
                <button
                  type="button"
                  onClick={() => onOpenRework(selectedTask)}
                  className="foundry-btn inline-flex h-7 items-center gap-1.5 rounded-[4px] border border-rule/60 bg-elevated/30 px-2.5 text-[11.5px] font-medium text-ink-secondary/80 transition-colors hover:border-patina/45 hover:bg-patina/10 hover:text-ink-primary"
                >
                  <RotateCcw className="h-3 w-3 opacity-75" />
                  <span>{t('workbench.submitRework')}</span>
                </button>
              )}
            </div>
          )}
        </div>
      ) : (
        <div className="flex flex-1 flex-col lg:flex-row min-h-0 overflow-y-auto lg:overflow-hidden">
          {viewMode === 'list' ? (
            <TaskListPane
              run={run}
              billing={billing}
              activePhase={activePhase}
              tasks={tasks}
              selectedTaskId={selectedTask?.id ?? null}
              onSelectTask={(id) => setSelectedTaskId(id)}
            />
          ) : (
            <DagTopologyPane
              tasks={tasks}
              selectedTaskId={selectedTask?.id ?? null}
              onSelectTask={(id) => setSelectedTaskId(id)}
            />
          )}

          <DockedInspector
            run={run}
            task={selectedTask}
            tasks={tasks}
            onSelectTask={(next) => { setSelectedPhase(next.phase); setSelectedTaskId(next.id); }}
            capabilities={capabilities}
            sseStatus={sseStatus}
            lastSyncedAt={lastSyncedAt}
            onOpenArtifact={onOpenArtifactViewer}
            onAskInSession={(tk) => onOpenSupervisor(tk)}
            onOpenRework={(tk) => onOpenRework(tk)}
            onResumeRun={canResumeInPlace ? onResumeRun : undefined}
            onPauseRun={canPauseRun ? onOpenCancel : undefined}
            resumingRun={resumingRun}
            showResumeRun={showResumeSlot}
            canResumeRun={canResumeInPlace}
            resumeDisabledReason={resumeDisabledReason}
            canPauseRun={canPauseRun}
          />
        </div>
      )}
    </div>
  );
}
