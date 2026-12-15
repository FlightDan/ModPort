import { Check, ChevronRight } from 'lucide-react';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { BillingSettings, RunDetail } from '../../api/types';
import { estimateRunCost, formatMoney, formatPercent, formatTokens } from '../../lib/format';
import {
  RAIL_PHASES,
  isFaultState,
  type RailPhaseId,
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
  activePhase: RailPhaseId;
  tasks: WorkbenchTask[];
  selectedTaskId: string | null;
  onSelectTask: (taskId: string) => void;
}) {
  const { t } = useTranslation();
  const [priorOpen, setPriorOpen] = useState(true);

  const activePhaseIndex = RAIL_PHASES.indexOf(activePhase);
  const currentTasks = tasks
    .filter((tk) => tk.phase === activePhase)
    .sort((a, b) => {
      const rank = (s: WorkbenchTask['state']) =>
        s === 'failed' || s === 'blocked' ? 0 : s === 'running' ? 1 : s === 'queued' ? 2 : 3;
      return rank(a.state) - rank(b.state);
    });

  const priorCompleted = tasks.filter(
    (tk) => RAIL_PHASES.indexOf(tk.phase) < activePhaseIndex && tk.state === 'completed',
  );

  const runningCount = currentTasks.filter((tk) => tk.state === 'running').length;
  const blockedCount = currentTasks.filter((tk) => isFaultState(tk.state)).length;
  const completedCount = currentTasks.filter((tk) => tk.state === 'completed').length;

  const roleUsage = (run.token_by_role ?? []).slice(0, 4);
  const cacheRatio = run.budget?.token_breakdown?.cache_hit_ratio;
  const costEst = estimateRunCost(run, billing);
  const currency = billing?.currency ?? 'USD';

  return (
    <div className="flex flex-1 flex-col min-w-0 min-h-[360px] lg:min-h-0">
      <div className="flex-1 overflow-y-auto px-5 py-4 flex flex-col gap-3 min-h-0">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-[14px] font-semibold text-ink-primary">
            {t(`stages.title.${activePhase}`)}
          </h2>
          <div className="flex items-center gap-3 text-[11.5px] font-medium tabular-nums">
            {runningCount > 0 && (
              <span className="text-patina">{t('workbench.runningCount', { count: runningCount })}</span>
            )}
            {blockedCount > 0 && (
              <span className="text-oxide">{t('workbench.blockedCount', { count: blockedCount })}</span>
            )}
            {completedCount > 0 && (
              <span className="text-ink-muted">{t('workbench.completedCount', { count: completedCount })}</span>
            )}
            {runningCount === 0 && blockedCount === 0 && completedCount === 0 && (
              <span className="text-ink-muted">{t('workbench.taskCount', { count: currentTasks.length })}</span>
            )}
          </div>
        </div>

        {currentTasks.length === 0 ? (
          <div className="rounded-[6px] border border-rule bg-bench px-4 py-6 text-[12.5px] text-ink-muted">
            {t('workbench.noTasksInStage')}
          </div>
        ) : (
          <div className="flex flex-col gap-2.5">
            {currentTasks.map((task) => {
              const selected = task.id === selectedTaskId;
              const fault = isFaultState(task.state);
              const running = task.state === 'running';
              const done = task.state === 'completed';
              const statusText = t(`status.${task.state}`, { defaultValue: task.state });

              return (
                <button
                  key={task.id}
                  type="button"
                  onClick={() => onSelectTask(task.id)}
                  className={cn(
                    'w-full rounded-[6px] border px-4 py-3 text-left transition-colors duration-150',
                    fault
                      ? selected
                        ? 'border-oxide bg-oxide-tint'
                        : 'border-oxide-rule bg-oxide-tint/85 hover:border-oxide'
                      : running
                        ? selected
                          ? 'border-patina bg-patina-tint'
                          : 'border-patina-rule bg-patina-tint/80 hover:border-patina'
                        : selected
                          ? 'border-rule-strong bg-elevated'
                          : 'border-rule bg-bench hover:border-rule-strong hover:bg-elevated/70',
                  )}
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="flex items-center gap-2 min-w-0">
                      <span
                        className={cn(
                          'h-1.5 w-1.5 shrink-0 rounded-full',
                          fault && 'bg-oxide',
                          running && 'bg-patina status-dot-running',
                          done && 'bg-ink-done',
                          !fault && !running && !done && 'bg-ink-muted',
                        )}
                      />
                      <span
                        className={cn(
                          'text-[13px] font-semibold truncate',
                          done ? 'text-ink-secondary' : 'text-ink-primary',
                        )}
                      >
                        {task.label}
                      </span>
                    </div>
                    <span
                      className={cn(
                        'shrink-0 text-[11.5px] font-medium',
                        fault && 'text-oxide',
                        running && 'text-patina',
                        !fault && !running && 'text-ink-muted',
                      )}
                    >
                      {statusText}
                    </span>
                  </div>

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
                      <span className="text-oxide">{t('workbench.errorCode', { code: task.errorCode })}</span>
                    )}
                    {task.attempts > 1 && (
                      <span>{t('workbench.attemptBadge', { count: task.attempts })}</span>
                    )}
                    {running && task.activeAgents > 0 && (
                      <span>{t('workbench.agentsCount', { count: task.activeAgents })}</span>
                    )}
                  </div>
                </button>
              );
            })}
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
                          <Check className="h-3.5 w-3.5 shrink-0 text-ink-muted" />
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
