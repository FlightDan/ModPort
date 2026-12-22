import { InvocationHistory } from './InvocationHistory';
import { StatusMark, toneFor, taskSurface, statusColor } from './StatusMark';
import { Pause, Play, RotateCcw } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { Capabilities, RunDetail } from '../../api/types';
import { formatClock } from '../../lib/format';
import {
  BOOTSTRAP_NODE0_ID,
  extractMixinDiff,
  isFaultState,
  type WorkbenchTask,
} from '../../lib/stageMap';
import { Button, StatusPill, cn } from '../ui/Primitives';

const KNOWN_ALLOWLISTED_ARTIFACTS = new Set([
  'manifest-alignment-report.json',
  'neoforge-server-probe-report.json',
  'neoforge-client-probe-report.json',
  'mixin-target-check.json',
  'delivery-report.json',
  'locked-manifest.json',
]);

function artifactFilename(rawPath: string): string | null {
  const base = rawPath.split('/').pop() || rawPath;
  return KNOWN_ALLOWLISTED_ARTIFACTS.has(base) ? base : null;
}

export function DockedInspector({
  run,
  task,
  tasks,
  onSelectTask,
  capabilities,
  sseStatus,
  lastSyncedAt,
  onOpenArtifact,
  onAskInSession,
  onOpenRework,
  onResumeRun,
  onPauseRun,
  resumingRun = false,
  showResumeRun,
  canResumeRun = false,
  resumeDisabledReason,
  canPauseRun = false,
}: {
  run: RunDetail;
  task: WorkbenchTask | null;
  tasks?: WorkbenchTask[];
  onSelectTask?: (task: WorkbenchTask) => void;
  capabilities: Capabilities;
  sseStatus: 'connecting' | 'connected' | 'reconnecting';
  lastSyncedAt: number | null;
  onOpenArtifact: (filename: string) => void;
  onAskInSession: (task: WorkbenchTask | null) => void;
  onOpenRework: (task: WorkbenchTask | null) => void;
  onResumeRun?: () => void;
  onPauseRun?: () => void;
  resumingRun?: boolean;
  showResumeRun?: boolean;
  canResumeRun?: boolean;
  resumeDisabledReason?: string;
  canPauseRun?: boolean;
}) {
  const { t } = useTranslation();

  const heartbeatSec = run.driver_health?.heartbeat_age_seconds;
  const syncLabel =
    sseStatus === 'connected'
      ? t('workbench.sseConnected')
      : sseStatus === 'reconnecting'
        ? t('workbench.sseReconnecting')
        : t('workbench.sseConnecting');

  const isBootstrapTask = task?.id === BOOTSTRAP_NODE0_ID;
  const showResumeWatermark = Boolean(
    (showResumeRun ?? Boolean(canResumeRun && onResumeRun)) && !isBootstrapTask,
  );
  const showPauseWatermark = Boolean(!showResumeWatermark && canPauseRun && onPauseRun);
  const showReworkWatermark = Boolean(capabilities.rework_run && !isBootstrapTask);

  const watermarkActions = (
    <>
      {showResumeWatermark && (
        <button
          type="button"
          disabled={resumingRun || !canResumeRun || !onResumeRun}
          title={!canResumeRun ? resumeDisabledReason : undefined}
          onClick={canResumeRun ? onResumeRun : undefined}
          className="foundry-btn inline-flex h-7 items-center gap-1.5 rounded-[4px] border border-patina/30 bg-patina/8 px-2.5 text-[11.5px] font-medium text-patina/85 transition-colors hover:border-patina/55 hover:bg-patina/16 hover:text-patina disabled:opacity-45 disabled:cursor-not-allowed"
        >
          <Play className="h-3 w-3 opacity-80" />
          <span>{resumingRun ? t('workbench.resumingInPlace') : t('workbench.resumeInPlace')}</span>
        </button>
      )}
      {showPauseWatermark && (
        <button
          type="button"
          onClick={onPauseRun}
          className="foundry-btn inline-flex h-7 items-center gap-1.5 rounded-[4px] border border-rule/60 bg-elevated/30 px-2.5 text-[11.5px] font-medium text-ink-secondary/80 transition-colors hover:border-oxide-rule/65 hover:bg-oxide-tint/40 hover:text-oxide-text"
        >
          <Pause className="h-3 w-3 opacity-75" />
          <span>{t('workbench.pauseRun')}</span>
        </button>
      )}
      {showReworkWatermark && (
        <button
          type="button"
          onClick={() => onOpenRework(task)}
          className="foundry-btn inline-flex h-7 items-center gap-1.5 rounded-[4px] border border-rule/60 bg-elevated/30 px-2.5 text-[11.5px] font-medium text-ink-secondary/80 transition-colors hover:border-patina/45 hover:bg-patina/10 hover:text-ink-primary"
        >
          <RotateCcw className="h-3 w-3 opacity-75" />
          <span>{t('inspector.submitTargetedRework')}</span>
        </button>
      )}
    </>
  );

  if (!task) {
    return (
      <aside
        aria-label={t('inspector.ariaLabel')}
        className="flex flex-col justify-between border-t border-rule bg-canvas lg:w-[440px] xl:w-[480px] lg:shrink-0 lg:border-l lg:border-t-0 min-h-0"
      >
        <div className="flex flex-1 items-center justify-center p-6 text-center text-[12px] text-ink-muted">
          {t('inspector.emptyHint')}
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-rule bg-rail/70 px-4 py-2.5 shrink-0">
          <span className="font-mono text-[11px] text-ink-muted tabular-nums">
            {syncLabel}
            {lastSyncedAt ? ` · ${t('workbench.updatedAt', { time: formatClock(lastSyncedAt) })}` : ''}
          </span>
          <div className="flex items-center gap-1.5">{watermarkActions}</div>
        </div>
      </aside>
    );
  }

  const isReworked = Boolean(task.reworked);
  const fault = !isReworked && isFaultState(task.state);
  const isPausedCancelled = !isReworked && task.state === 'cancelled';
  const mixinDiff = fault ? extractMixinDiff(task, run) : null;
  const pillTone = isReworked ? 'neutral' : toneFor(task.state);
  const statusText = isReworked
    ? t('status.reworked')
    : t(`status.${task.displayState ?? task.state}`, { defaultValue: task.state });
  const reworkedReplacement =
    isReworked && task.reworkedByTaskId
      ? (tasks ?? []).find((tk) => tk.id === task.reworkedByTaskId) ?? null
      : null;

  const bootstrapLogs = isBootstrapTask ? (run.bootstrap?.logs ?? []) : [];
  // Build diagnostic reports & output files list cleanly without duplicates
  const reportEntries: Array<{ key: string; displayPath: string; artifactName: string | null }> = [];
  const seenPaths = new Set<string>();
  const delivery = run.delivery;
  if (delivery?.gates) {
    for (const gate of delivery.gates) {
      if (gate.available) {
        const rel = `artifacts/${gate.artifact}`;
        if (!seenPaths.has(rel)) {
          seenPaths.add(rel);
          reportEntries.push({ key: rel, displayPath: rel, artifactName: gate.artifact });
        }
      }
    }
  }
  if (delivery?.mixin_check_available && !seenPaths.has('artifacts/mixin-target-check.json')) {
    seenPaths.add('artifacts/mixin-target-check.json');
    reportEntries.push({
      key: 'artifacts/mixin-target-check.json',
      displayPath: 'artifacts/mixin-target-check.json',
      artifactName: 'mixin-target-check.json',
    });
  }
  for (const art of task.artifacts) {
    if (!seenPaths.has(art.path)) {
      seenPaths.add(art.path);
      reportEntries.push({
        key: art.path,
        displayPath: art.path,
        artifactName: artifactFilename(art.path),
      });
    }
  }
  for (const p of task.paths) {
    if (!seenPaths.has(p)) {
      seenPaths.add(p);
      reportEntries.push({
        key: p,
        displayPath: p,
        artifactName: artifactFilename(p),
      });
    }
  }

  return (
    <aside
      aria-label={t('inspector.ariaLabel')}
      className="flex flex-col border-t border-rule bg-canvas lg:w-[440px] xl:w-[480px] lg:shrink-0 lg:border-l lg:border-t-0 min-h-0"
    >
      <div className="border-b border-rule px-5 py-4 shrink-0">
        <div className="flex items-start justify-between gap-3">
          <h3 className="text-[14.5px] font-semibold text-ink-primary leading-snug break-words min-w-0">
            {isReworked ? `${task.label}${t('workbench.reworkedParen')}` : task.label}
          </h3>
          <StatusPill tone={pillTone}>
            {isReworked ? (
              <RotateCcw aria-hidden className="h-3 w-3 shrink-0 text-ink-muted" />
            ) : (
              <StatusMark state={task.state} />
            )}
            {statusText}
          </StatusPill>
        </div>
        <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-[11px] text-ink-muted">
          <span>ID: {task.id}</span>
          <span>{t('invocations.stage')} · {task.stageId}</span>
          {task.attempts > 0 && <span>{t('inspector.attempts', { count: task.attempts })}</span>}
          {typeof heartbeatSec === 'number' && (
            <span className="tabular-nums">{t('inspector.heartbeat', { sec: heartbeatSec.toFixed(1) })}</span>
          )}
        </div>
      </div>

      <div className="flex-1 overflow-y-auto px-5 py-4 flex flex-col gap-5 min-h-0">
        {isReworked ? (
          <>
            <div className="rounded-[6px] border border-patina-rule/70 bg-patina-tint/50 p-3.5 flex flex-col gap-2">
              <div className="flex items-center gap-2 text-[12.5px] font-semibold text-ink-primary">
                <RotateCcw aria-hidden className="h-3.5 w-3.5 shrink-0 text-patina" />
                <span>{t('inspector.reworkedTitle')}</span>
              </div>
              <p className="text-[12px] text-ink-secondary leading-relaxed">
                {t('inspector.reworkedDesc')}
              </p>
              {reworkedReplacement && onSelectTask && (
                <button
                  type="button"
                  onClick={() => onSelectTask(reworkedReplacement)}
                  className="foundry-btn self-start inline-flex items-center gap-1 rounded-[4px] border border-patina-rule bg-canvas px-2.5 py-1 text-[11.5px] font-medium text-patina hover:bg-patina-tint"
                >
                  {t('inspector.jumpToLatestAttempt', { id: reworkedReplacement.label })}
                </button>
              )}
            </div>
            {task.detail && (
              <div className="rounded-[5px] border border-rule bg-bench px-3 py-2.5 font-mono text-[11.5px] text-ink-muted leading-relaxed whitespace-pre-wrap break-words">
                {task.detail}
              </div>
            )}
          </>
        ) : fault ? (
          <>
            <div className={cn('rounded-[6px] border p-3.5 flex flex-col gap-2.5', taskSurface(task.state))}>
              <div className={cn('flex items-center gap-2 text-[12.5px] font-semibold', statusColor(task.state))}>
                <StatusMark state={task.state} />
                <span>
                  {task.errorCode
                    ? t('inspector.faultTitle', { code: task.errorCode })
                    : task.state === 'failed'
                      ? t('status.failed')
                      : task.displayState === 'waiting'
                        ? t('status.waiting')
                        : t('inspector.faultGeneric')}
                </span>
              </div>
              <p className="text-[12.5px] text-ink-primary leading-relaxed whitespace-pre-wrap break-words">
                {task.detail || t('inspector.faultFallback')}
              </p>
              {mixinDiff && (
                <div className="rounded-[4px] border border-oxide-rule/70 bg-canvas px-3 py-2 font-mono text-[11.5px] leading-relaxed overflow-x-auto">
                  <div className="text-oxide">- {mixinDiff.removed}</div>
                  <div className="text-patina">+ {mixinDiff.added}</div>
                </div>
              )}
            </div>

            {run.unblock_action?.recommended_instructions && (
              <div className="flex flex-col gap-1.5">
                <div className="text-[11.5px] font-medium text-ink-muted">
                  {t('inspector.recommendedStrategy')}
                </div>
                <p className="text-[12.5px] text-ink-primary leading-relaxed whitespace-pre-wrap break-words">
                  {run.unblock_action.recommended_instructions}
                </p>
              </div>
            )}
            {run.unblock_action?.block_kind === 'budget_exhausted' ||
            run.unblock_action?.disabled_reason === 'budget_or_quota_exhausted' ? (
              <div className="rounded-[5px] border border-brass/40 bg-brass/10 px-3 py-2 text-[12px] text-ink-primary leading-relaxed">
                {t('workbench.resumeBudgetPrompt')}
              </div>
            ) : !canResumeRun &&
              resumeDisabledReason &&
              run.unblock_action?.block_kind === 'research_import_required' ? (
              <div className="rounded-[5px] border border-rule bg-bench px-3 py-2 text-[12px] text-ink-secondary leading-relaxed">
                {resumeDisabledReason}
              </div>
            ) : null}
          </>
        ) : isPausedCancelled ? (
          <div className="rounded-[6px] border border-brass-rule bg-brass-tint p-3.5 flex flex-col gap-2">
            <div className="flex items-center gap-2 text-[12.5px] font-semibold text-ink-primary">
              <span className="inline-block h-1.5 w-1.5 rounded-full bg-brass shrink-0" />
              <span>{t('inspector.pausedTitle')}</span>
            </div>
            <p className="text-[12px] text-ink-secondary leading-relaxed">
              {t('inspector.pausedDesc')}
            </p>
          </div>
        ) : (
          <>
            <div className="flex flex-col gap-1.5">
              <div className="text-[11.5px] font-medium text-ink-muted">
                {t('inspector.currentObjective')}
              </div>
              <p className="text-[12.5px] text-ink-primary leading-relaxed whitespace-pre-wrap break-words">
                {task.objective || task.detail || t('inspector.objectiveFallback', { stage: task.stageId })}
              </p>
            </div>
          </>
        )}

        {isBootstrapTask ? (
          <div className="flex flex-col gap-2">
            <div className="flex items-center justify-between text-[11.5px] text-ink-muted">
              <span>{t('bootstrapStage.consoleHeading')}</span>
              <span>{t('inspector.eventCount', { count: bootstrapLogs.length })}</span>
            </div>
            {bootstrapLogs.length === 0 ? (
              <div className="rounded-[4px] border border-rule bg-bench px-3 py-2.5 text-[12px] text-ink-muted">
                {t('bootstrapStage.waitingOutput')}
              </div>
            ) : (
              <div className="flex flex-col gap-1.5">
                {bootstrapLogs.slice(-8).map((entry) => (
                  <div
                    key={entry.seq}
                    className={cn(
                      'flex items-start justify-between gap-2 rounded-[4px] border px-2.5 py-2 text-[11.5px]',
                      entry.level === 'error'
                        ? 'border-oxide-rule bg-oxide-tint'
                        : entry.level === 'success'
                          ? 'border-patina-rule bg-patina-tint'
                          : 'border-rule bg-bench',
                    )}
                  >
                    <div className="flex items-start gap-2 min-w-0">
                      <span className="rounded-[3px] border border-rule bg-canvas px-1.5 py-0.5 font-mono text-[10.5px] text-ink-secondary shrink-0">
                        {entry.step}
                      </span>
                      <span className="font-mono text-ink-primary break-words">
                        {entry.text}
                      </span>
                    </div>
                    <span className="font-mono text-[11px] text-ink-muted shrink-0 tabular-nums">
                      {formatClock(entry.timestamp)}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>
        ) : (
          <InvocationHistory key={JSON.stringify([run.id, task.id])} run={run} task={task}
            tasks={tasks ?? [task]} capabilities={capabilities} onSelectTask={onSelectTask}
            onAskInSession={onAskInSession} onOpenRework={onOpenRework} />
        )}

        <div className="border-t border-rule pt-4 flex flex-col gap-2">
          <div className="text-[11.5px] font-medium text-ink-muted">
            {t('inspector.reportsAndFiles')}
          </div>
          {reportEntries.length === 0 ? (
            <div className="text-[12px] text-ink-muted">—</div>
          ) : (
            <div className="flex flex-col divide-y divide-rule/70">
              {reportEntries.map((entry) => (
                <div key={entry.key} className="flex items-center justify-between gap-3 py-2">
                  <span className="font-mono text-[11.5px] text-ink-secondary break-all min-w-0">
                    {entry.displayPath}
                  </span>
                  {entry.artifactName && capabilities.view_artifacts ? (
                    <button
                      type="button"
                      onClick={() => onOpenArtifact(entry.artifactName!)}
                      className="foundry-btn inline-flex items-center gap-1 text-[11.5px] text-ink-secondary hover:text-patina shrink-0"
                    >
                      <span>{t('inspector.viewReport')}</span>
                    </button>
                  ) : (
                    <span className="text-[11px] text-ink-muted shrink-0">{t('inspector.outputPath')}</span>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-rule bg-rail/70 px-4 py-2.5 shrink-0">
        <span className="font-mono text-[11px] text-ink-muted tabular-nums">
          {syncLabel}
          {lastSyncedAt ? ` · ${t('workbench.updatedAt', { time: formatClock(lastSyncedAt) })}` : ''}
        </span>
        <div className="flex flex-wrap items-center gap-1.5">
          {capabilities.view_messages && (
            <Button size="sm" variant="ghost" onClick={() => onAskInSession(task)}>
              {capabilities.chat_supervisor
                ? fault
                  ? t('inspector.diagnoseInSession')
                  : t('inspector.askInSession')
                : t('inspector.viewHistoryInSession')}
            </Button>
          )}
          {watermarkActions}
        </div>
      </div>
    </aside>
  );
}
