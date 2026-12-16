import { ArrowRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { Capabilities, LiveEvent, RunDetail } from '../../api/types';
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
  capabilities,
  sseStatus,
  lastSyncedAt,
  onOpenArtifact,
  onAskInSession,
  onOpenRework,
}: {
  run: RunDetail;
  task: WorkbenchTask | null;
  capabilities: Capabilities;
  sseStatus: 'connecting' | 'connected' | 'reconnecting';
  lastSyncedAt: number | null;
  onOpenArtifact: (filename: string) => void;
  onAskInSession: (task: WorkbenchTask | null) => void;
  onOpenRework: (task: WorkbenchTask | null) => void;
}) {
  const { t } = useTranslation();

  const heartbeatSec = run.driver_health?.heartbeat_age_seconds;
  const syncLabel =
    sseStatus === 'connected'
      ? t('workbench.sseConnected')
      : sseStatus === 'reconnecting'
        ? t('workbench.sseReconnecting')
        : t('workbench.sseConnecting');

  if (!task) {
    return (
      <aside
        aria-label={t('inspector.ariaLabel')}
        className="flex flex-col justify-between border-t border-rule bg-canvas lg:w-[440px] xl:w-[480px] lg:shrink-0 lg:border-l lg:border-t-0 min-h-0"
      >
        <div className="flex flex-1 items-center justify-center p-6 text-center text-[12px] text-ink-muted">
          {t('inspector.emptyHint')}
        </div>
        <div className="flex items-center justify-between gap-2 border-t border-rule px-4 py-2.5 text-[11px] text-ink-muted shrink-0">
          <span className="tabular-nums">
            {syncLabel}
            {lastSyncedAt ? ` · ${t('workbench.updatedAt', { time: formatClock(lastSyncedAt) })}` : ''}
          </span>
        </div>
      </aside>
    );
  }

  const fault = isFaultState(task.state);
  const mixinDiff = fault ? extractMixinDiff(task, run) : null;
  const pillTone = fault ? 'oxide' : task.state === 'running' ? 'patina' : 'neutral';
  const statusText = t(`status.${task.state}`, { defaultValue: task.state });

  const isBootstrapTask = task.id === BOOTSTRAP_NODE0_ID;
  const bootstrapLogs = isBootstrapTask ? (run.bootstrap?.logs ?? []) : [];
  const allEvents: LiveEvent[] = run.live_events ?? [];
  const relatedEvents = allEvents.filter(
    (ev) =>
      (ev.request_id ?? '').includes(task.id) ||
      ev.agent === task.stageId ||
      (task.stageId === 'coder' && (ev.agent ?? '').startsWith('coder')),
  );
  const shownEvents = (relatedEvents.length > 0 ? relatedEvents : allEvents).slice(0, 6);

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
            {task.label}
          </h3>
          <StatusPill tone={pillTone} dot pulse={task.state === 'running'}>
            {statusText}
          </StatusPill>
        </div>
        <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-[11px] text-ink-muted">
          <span>ID: {task.id}</span>
          <span>Stage: {task.stageId}</span>
          {task.attempts > 0 && <span>{t('inspector.attempts', { count: task.attempts })}</span>}
          {typeof heartbeatSec === 'number' && (
            <span className="tabular-nums">{t('inspector.heartbeat', { sec: heartbeatSec.toFixed(1) })}</span>
          )}
        </div>
      </div>

      <div className="flex-1 overflow-y-auto px-5 py-4 flex flex-col gap-5 min-h-0">
        {fault ? (
          <>
            <div className="rounded-[6px] border border-oxide-rule bg-oxide-tint p-3.5 flex flex-col gap-2.5">
              <div className="flex items-center gap-2 text-[12.5px] font-semibold text-oxide-text">
                <span className="inline-block h-1.5 w-1.5 rounded-full bg-oxide shrink-0" />
                <span>
                  {task.errorCode
                    ? t('inspector.faultTitle', { code: task.errorCode })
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
          </>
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

            <div className="flex flex-col gap-2">
              <div className="flex items-center justify-between text-[11.5px] text-ink-muted">
                <span>
                  {isBootstrapTask
                    ? t('bootstrapStage.consoleHeading')
                    : t('inspector.recentInvocations')}
                </span>
                <span className="font-mono">
                  {t('inspector.eventCount', {
                    count: isBootstrapTask ? bootstrapLogs.length : shownEvents.length,
                  })}
                </span>
              </div>
              {isBootstrapTask ? (
                bootstrapLogs.length === 0 ? (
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
                )
              ) : shownEvents.length === 0 ? (
                <div className="rounded-[4px] border border-rule bg-bench px-3 py-2.5 text-[12px] text-ink-muted">
                  {t('inspector.noEvents')}
                </div>
              ) : (
                <div className="flex flex-col gap-1.5">
                  {shownEvents.map((ev, idx) => {
                    const isActive = ev.state === 'running' || idx === 0;
                    return (
                      <div
                        key={ev.id || `${ev.request_id}-${idx}`}
                        className={cn(
                          'flex items-center justify-between gap-2 rounded-[4px] border px-2.5 py-2 text-[11.5px]',
                          isActive
                            ? 'border-patina-rule bg-patina-tint'
                            : 'border-rule bg-bench',
                        )}
                      >
                        <div className="flex items-center gap-2 min-w-0">
                          <span className="rounded-[3px] border border-rule bg-canvas px-1.5 py-0.5 font-mono text-[10.5px] text-ink-secondary shrink-0">
                            {ev.agent || task.stageId}
                          </span>
                          <span className="truncate font-mono text-ink-primary">
                            {ev.request_id || ev.id}
                          </span>
                        </div>
                        <span
                          className={cn(
                            'font-mono text-[11px] shrink-0 tabular-nums',
                            isActive ? 'text-patina' : 'text-ink-muted',
                          )}
                        >
                          {formatClock(ev.created_at)}
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </>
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
        <div className="flex items-center gap-2">
          {capabilities.view_messages && (
            <Button size="sm" onClick={() => onAskInSession(task)}>
              {capabilities.chat_supervisor
                ? fault
                  ? t('inspector.diagnoseInSession')
                  : t('inspector.askInSession')
                : t('inspector.viewHistoryInSession')}
            </Button>
          )}
          {capabilities.rework_run && !isBootstrapTask && (
            <Button size="sm" variant="primary" onClick={() => onOpenRework(task)}>
              {t('inspector.submitTargetedRework')}
            </Button>
          )}
        </div>
      </div>
    </aside>
  );
}

// Keep unused icon import cleanly referenced if needed
void ArrowRight;
