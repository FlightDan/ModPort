import { StatusMark, statusColor, taskSurface } from './StatusMark';
import { Check, ChevronRight, RotateCcw, Terminal, X } from 'lucide-react';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { BillingSettings, BootstrapStep, RunDetail } from '../../api/types';
import { estimateRunCost, formatClock, formatMoney, formatPercent, formatTokens } from '../../lib/format';
import {
  BOOTSTRAP_NODE0_ID,
  RAIL_PHASES,
  isFaultState,
  markReworkedTasks,
  type RailPhaseId,
  type WorkbenchPhaseId,
  type WorkbenchTask,
} from '../../lib/stageMap';
import { cn } from '../ui/Primitives';

export function TaskListPane({
  run,
  billing,
  activePhase,
  tasks,
  selectedTaskId,
  onSelectTask,
}: {
  run: RunDetail;
  billing: BillingSettings | null | undefined;
  activePhase: WorkbenchPhaseId;
  tasks: WorkbenchTask[];
  selectedTaskId: string | null;
  onSelectTask: (taskId: string) => void;
}) {
  const { t } = useTranslation();
  const [priorOpen, setPriorOpen] = useState(true);
  const [reworkedOpen, setReworkedOpen] = useState(false);

  const isBootstrapPhase = activePhase === 'bootstrap';
  const activePhaseIndex = isBootstrapPhase
    ? -1
    : RAIL_PHASES.indexOf(activePhase as RailPhaseId);
  const normalizedTasks = markReworkedTasks(tasks);
  const phaseTasks = normalizedTasks.filter((tk) => tk.phase === activePhase);
  const activeCurrentTasks = phaseTasks
    .filter((tk) => !tk.reworked)
    .sort((a, b) => {
      const rank = (s: WorkbenchTask['state']) =>
        s === 'failed' || s === 'blocked' ? 0 : s === 'running' ? 1 : s === 'queued' ? 2 : 3;
      return rank(a.state) - rank(b.state);
    });
  const reworkedTasks = phaseTasks.filter((tk) => tk.reworked);

  const priorCompleted =
    activePhaseIndex <= 0
      ? []
      : normalizedTasks.filter(
          (tk) =>
            tk.phase !== 'bootstrap' &&
            RAIL_PHASES.indexOf(tk.phase as RailPhaseId) < activePhaseIndex &&
            tk.state === 'completed',
        );

  const runningCount = activeCurrentTasks.filter((tk) => tk.state === 'running').length;
  const blockedCount = activeCurrentTasks.filter((tk) => tk.state === 'blocked' && tk.displayState !== 'waiting').length;
  const waitingCount = activeCurrentTasks.filter((tk) => tk.displayState === 'waiting').length;
  const queuedCount = activeCurrentTasks.filter((tk) => tk.state === 'queued').length;
  const failedCount = activeCurrentTasks.filter((tk) => tk.state === 'failed').length;
  const completedCount = activeCurrentTasks.filter((tk) => tk.state === 'completed').length;
  const reworkedCount = reworkedTasks.length;

  const roleUsage = (run.token_by_role ?? []).slice(0, 4);
  const cacheRatio = run.budget?.token_breakdown?.cache_hit_ratio;
  const costEst = estimateRunCost(run, billing);
  const currency = billing?.currency ?? 'USD';

  return (
    <div className="flex flex-1 flex-col min-w-0 min-h-[360px] lg:min-h-0">
      <div className="flex-1 overflow-y-auto px-5 py-4 flex flex-col gap-3 min-h-0">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-[14px] font-semibold text-ink-primary">
              {t(`stages.title.${activePhase}`)}
            </h2>
            {isBootstrapPhase && (
              <span className="rounded-[4px] border border-patina-rule bg-patina-tint px-2 py-0.5 text-[11px] font-medium text-patina">
                {t('bootstrapStage.autoDismissBadge')}
              </span>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-3 text-[11.5px] font-medium tabular-nums">
            {runningCount > 0 && (
              <span className="text-patina">{t('workbench.runningCount', { count: runningCount })}</span>
            )}
            {queuedCount > 0 && (
              <span className="text-brass">{t('workbench.queuedCount', { count: queuedCount })}</span>
            )}
            {waitingCount > 0 && (
              <span className="text-brass">{t('workbench.waitingCount', { count: waitingCount })}</span>
            )}
            {failedCount > 0 && (
              <span className="text-oxide">{t('workbench.failedCount', { count: failedCount })}</span>
            )}
            {blockedCount > 0 && (
              <span className="text-brass">{t('workbench.blockedCount', { count: blockedCount })}</span>
            )}
            {completedCount > 0 && (
              <span className="text-patina">{t('workbench.completedCount', { count: completedCount })}</span>
            )}
            {reworkedCount > 0 && (
              <span className="text-ink-muted">{t('workbench.reworkedCount', { count: reworkedCount })}</span>
            )}
            {runningCount === 0 && waitingCount === 0 && queuedCount === 0 && failedCount === 0 && blockedCount === 0 && completedCount === 0 && reworkedCount === 0 && (
              <span className="text-ink-muted">{t('workbench.taskCount', { count: phaseTasks.length })}</span>
            )}
          </div>
        </div>

        {activeCurrentTasks.length === 0 && reworkedTasks.length === 0 ? (
          <div className="rounded-[6px] border border-rule bg-bench px-4 py-6 text-[12.5px] text-ink-muted">
            {t('workbench.noTasksInStage')}
          </div>
        ) : (
          <div className="flex flex-col gap-2.5">
            {activeCurrentTasks.map((task) => {
              const selected = task.id === selectedTaskId;
              const fault = isFaultState(task.state);
              const running = task.state === 'running';
              const done = task.state === 'completed';
              const statusText = t(`status.${task.displayState ?? task.state}`, { defaultValue: task.state });

              return (
                <button
                  key={task.id}
                  type="button"
                  onClick={() => onSelectTask(task.id)}
                  className={cn(
                    'w-full rounded-[6px] border px-4 py-3 text-left transition-colors duration-150',
                    taskSurface(task.state, selected),
                  )}
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="flex items-center gap-2 min-w-0">
                      <StatusMark state={task.state} />
                      <span
                        className={cn(
                          'text-[13px] font-semibold truncate',
                          done ? 'text-ink-secondary' : task.state === 'pending' ? 'text-ink-muted' : 'text-ink-primary',
                        )}
                      >
                        {task.label}
                      </span>
                    </div>
                    <span
                      className={cn(
                        'shrink-0 text-[11.5px] font-medium',
                        statusColor(task.state),
                      )}
                    >
                      {statusText}
                    </span>
                  </div>

                  {task.id === BOOTSTRAP_NODE0_ID ? (
                    <div className="mt-3 flex flex-col gap-3">
                      {/* 5-step Stage 0 initialization checklist */}
                      <div className="rounded-[5px] border border-rule bg-canvas/85 px-3 py-2.5 flex flex-col gap-2">
                        <div className="text-[11px] font-medium text-ink-muted">
                          {t('bootstrapStage.stepsHeading')}
                        </div>
                        <div className="flex flex-col gap-1.5">
                          {(
                            (run.bootstrap?.steps && run.bootstrap.steps.length > 0
                              ? run.bootstrap.steps
                              : ([
                                  { id: 'validate', state: 'pending' },
                                  { id: 'workspace', state: 'pending' },
                                  { id: 'artifacts', state: 'pending' },
                                  { id: 'git_store', state: 'pending' },
                                  { id: 'driver', state: 'pending' },
                                ] as BootstrapStep[]))
                          ).map((st) => {
                            const stDone = st.state === 'completed';
                            const stRun = st.state === 'running';
                            const stFail = st.state === 'failed';
                            return (
                              <div
                                key={st.id}
                                className="flex items-start justify-between gap-3 text-[12px]"
                              >
                                <div className="flex items-start gap-2 min-w-0">
                                  <span className="mt-0.5 flex h-3.5 w-3.5 shrink-0 items-center justify-center">
                                    {stFail ? (
                                      <X className="h-3.5 w-3.5 text-oxide" />
                                    ) : stDone ? (
                                      <Check className="h-3.5 w-3.5 text-patina" />
                                    ) : stRun ? (
                                      <span className="h-1.5 w-1.5 rounded-full bg-patina status-dot-running" />
                                    ) : (
                                      <span className="h-1.5 w-1.5 rounded-full border border-ink-muted" />
                                    )}
                                  </span>
                                  <div className="flex flex-col min-w-0">
                                    <span
                                      className={cn(
                                        'leading-snug',
                                        stFail
                                          ? 'text-oxide font-medium'
                                          : stRun
                                            ? 'text-ink-primary font-medium'
                                            : stDone
                                              ? 'text-ink-secondary'
                                              : 'text-ink-muted',
                                      )}
                                    >
                                      {t(`bootstrapStage.steps.${st.id}`, { defaultValue: st.id })}
                                    </span>
                                    {st.detail && (
                                      <span className="mt-0.5 font-mono text-[11px] text-ink-muted break-words">
                                        {st.detail}
                                      </span>
                                    )}
                                  </div>
                                </div>
                              </div>
                            );
                          })}
                        </div>
                      </div>

                      {/* Live monospace Git & workspace preparation output console */}
                      <div
                        data-testid="node0-bootstrap-console"
                        className="rounded-[5px] border border-rule bg-canvas px-3 py-2.5 font-mono text-[11.5px]"
                      >
                        <div className="mb-1.5 flex items-center gap-1.5 text-[11px] text-ink-muted">
                          <Terminal className="h-3 w-3 text-patina shrink-0" />
                          <span>{t('bootstrapStage.consoleHeading')}</span>
                        </div>
                        <div className="flex max-h-[180px] flex-col gap-1 overflow-y-auto leading-relaxed">
                          {run.bootstrap?.logs && run.bootstrap.logs.length > 0 ? (
                            run.bootstrap.logs.map((entry) => (
                              <div
                                key={entry.seq}
                                className={cn(
                                  'break-words',
                                  entry.level === 'error'
                                    ? 'text-oxide'
                                    : entry.level === 'warning'
                                      ? 'text-brass'
                                      : entry.level === 'success'
                                        ? 'text-patina'
                                        : 'text-ink-secondary',
                                )}
                              >
                                <span className="mr-2 text-ink-muted tabular-nums">
                                  [{formatClock(entry.timestamp)}]
                                </span>
                                <span>{entry.text}</span>
                              </div>
                            ))
                          ) : (
                            <div className="text-ink-muted">
                              {task.detail || t('bootstrapStage.waitingOutput')}
                            </div>
                          )}
                        </div>
                      </div>
                    </div>
                  ) : (
                    <>
                      {task.detail && (
                        <p
                          className={cn(
                            'mt-1.5 text-[12px] leading-relaxed line-clamp-2 break-words',
                            fault ? 'text-ink-primary/90' : 'text-ink-secondary',
                          )}
                        >
                          {task.detail}
                        </p>
                      )}

                      <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-[11px] text-ink-muted">
                        <span>id: {task.id}</span>
                        <span>stage: {task.stageId}</span>
                        {task.errorCode && (
                          <span className={statusColor(task.state)}>{t('workbench.errorCode', { code: task.errorCode })}</span>
                        )}
                        {task.attempts > 1 && (
                          <span>{t('workbench.attemptBadge', { count: task.attempts })}</span>
                        )}
                        {running && task.activeAgents > 0 && (
                          <span>{t('workbench.agentsCount', { count: task.activeAgents })}</span>
                        )}
                      </div>
                    </>
                  )}
                </button>
              );
            })}
          </div>
        )}

        {reworkedTasks.length > 0 && (
          <div
            data-testid="tasklist-reworked-group"
            className="mt-1 rounded-[6px] border border-rule bg-bench/60 px-3.5 py-2.5"
          >
            <button
              type="button"
              aria-expanded={reworkedOpen}
              onClick={() => setReworkedOpen((v) => !v)}
              className="flex w-full flex-wrap items-center justify-between gap-2 text-left text-[12px] text-ink-secondary hover:text-ink-primary"
            >
              <span className="inline-flex items-center gap-1.5">
                <ChevronRight
                  data-open={reworkedOpen ? 'true' : 'false'}
                  className="foundry-chevron h-3.5 w-3.5 shrink-0"
                />
                <RotateCcw aria-hidden className="h-3.5 w-3.5 shrink-0 text-patina" />
                <span className="font-medium text-ink-secondary">
                  {t('workbench.reworkedGroupTitle', { count: reworkedTasks.length })}
                </span>
              </span>
              <span className="text-[11.5px] text-ink-muted">
                {t('workbench.reworkedHealthyHint')}
              </span>
            </button>

            <div
              aria-hidden={!reworkedOpen}
              data-open={reworkedOpen ? 'true' : 'false'}
              className="foundry-accordion"
            >
              <div className="foundry-accordion-inner">
                <div className="mt-2.5 flex flex-col gap-1.5 border-t border-rule/60 pt-2">
                  {reworkedTasks.map((task) => {
                    const isSelected = selectedTaskId === task.id;
                    return (
                      <button
                        key={task.id}
                        type="button"
                        tabIndex={reworkedOpen ? 0 : -1}
                        onClick={() => onSelectTask(task.id)}
                        className={cn(
                          'flex w-full flex-col gap-1 rounded-[5px] border border-rule bg-canvas/75 px-3 py-2 text-left text-[12px] transition-colors hover:border-rule-strong hover:bg-elevated/60',
                          isSelected && 'ring-1 ring-rule-strong ring-offset-1 ring-offset-canvas',
                        )}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="inline-flex items-center gap-2 min-w-0">
                            <RotateCcw aria-hidden className="h-3.5 w-3.5 shrink-0 text-ink-muted" />
                            <span className="truncate font-medium text-ink-secondary">
                              {`${task.label}${t('workbench.reworkedParen')}`}
                            </span>
                          </span>
                          <span className="shrink-0 text-[11px] font-medium text-ink-muted">
                            {t('status.reworked')}
                          </span>
                        </div>
                        {task.detail && (
                          <span className="truncate pl-5 font-mono text-[11px] text-ink-muted">
                            {task.detail}
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>
              </div>
            </div>
          </div>
        )}

        {priorCompleted.length > 0 && (
          <div className="mt-2 border-t border-rule pt-3">
            <button
              type="button"
              aria-expanded={priorOpen}
              onClick={() => setPriorOpen((v) => !v)}
              className="flex w-full items-center justify-between text-[12px] text-ink-muted hover:text-ink-secondary"
            >
              <span className="inline-flex items-center gap-1.5">
                <ChevronRight
                  data-open={priorOpen ? 'true' : 'false'}
                  className="foundry-chevron h-3.5 w-3.5 shrink-0"
                />
                <span>{t('workbench.priorStages')}</span>
              </span>
              <span className="font-mono text-[11px]">
                {t('workbench.priorCompleted', { count: priorCompleted.length })}
              </span>
            </button>

            <div
              aria-hidden={!priorOpen}
              data-open={priorOpen ? 'true' : 'false'}
              className="foundry-accordion"
            >
              <div className="foundry-accordion-inner">
                <div className="mt-2 flex flex-col divide-y divide-rule/60">
                  {priorCompleted.map((task) => {
                    const isSelected = selectedTaskId === task.id;
                    return (
                      <button
                        key={task.id}
                        type="button"
                        tabIndex={priorOpen ? 0 : -1}
                        data-selected={isSelected ? 'true' : 'false'}
                        onClick={() => onSelectTask(task.id)}
                        className={cn(
                          'foundry-prior-row flex w-full items-center justify-between gap-3 py-2 px-2 text-left text-[12px] rounded-[4px]',
                          isSelected && 'bg-elevated text-ink-primary',
                        )}
                      >
                        <div className="flex items-center gap-2 min-w-0">
                          <Check className="h-3.5 w-3.5 shrink-0 text-patina" />
                          <span className="truncate text-ink-secondary">{task.label}</span>
                          {task.detail && (
                            <span className="hidden sm:inline truncate text-[11.5px] text-ink-muted">
                              {task.detail}
                            </span>
                          )}
                        </div>
                        <span className="font-mono text-[11px] text-ink-muted shrink-0">{task.stageId}</span>
                      </button>
                    );
                  })}
                </div>
              </div>
            </div>
          </div>
        )}
      </div>

      <footer className="flex flex-wrap items-center justify-between gap-2 border-t border-rule bg-rail/70 px-5 py-2 font-mono text-[11px] text-ink-secondary shrink-0 tabular-nums">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
          {roleUsage.length > 0 ? (
            roleUsage.map((item, idx) => (
              <span key={item.role} className="inline-flex items-center gap-1.5">
                <span
                  className={cn(
                    'inline-block h-1.5 w-1.5 rounded-[1px]',
                    idx === 0 ? 'bg-patina' : idx === 1 ? 'bg-ink-secondary' : 'bg-ink-muted',
                  )}
                />
                <span>
                  {item.role} {formatTokens(item.total_tokens)}
                </span>
              </span>
            ))
          ) : (
            <span className="text-ink-muted">
              {run.budget?.max_tokens
                ? t('workbench.budgetCap', { tokens: formatTokens(run.budget.max_tokens) })
                : t('workbench.unlimitedBudget')}
            </span>
          )}
        </div>

        <div className="flex items-center gap-2 text-patina">
          {typeof cacheRatio === 'number' && (
            <span>
              {t('workbench.cacheHit', { pct: formatPercent(cacheRatio) })}
              {costEst.cacheSavedUsd !== null && costEst.cacheSavedUsd > 0
                ? ` (${t('workbench.cacheSaved', { amount: formatMoney(costEst.cacheSavedUsd, currency) })})`
                : ''}
            </span>
          )}
        </div>
      </footer>
    </div>
  );
}
