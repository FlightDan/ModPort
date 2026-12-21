import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api } from '../../api/client';
import type { Capabilities, InvocationDetailResponse, LiveEvent, RunDetail } from '../../api/types';
import { formatClock, formatDuration } from '../../lib/format';
import type { WorkbenchTask } from '../../lib/stageMap';
import { Button, FoundryModal, StatusPill, cn } from '../ui/Primitives';
import { StatusMark, toneFor } from './StatusMark';

interface HistoryProps {
  run: RunDetail;
  task: WorkbenchTask;
  tasks: WorkbenchTask[];
  capabilities: Capabilities;
  onSelectTask?: (task: WorkbenchTask) => void;
  onAskInSession: (task: WorkbenchTask | null) => void;
  onOpenRework: (task: WorkbenchTask | null) => void;
}

function linkedTaskId(ev: LiveEvent, tasks: WorkbenchTask[]) {
  if (ev.target_task_id) return ev.target_task_id;
  if (tasks.some(task => ev.request_id === task.id)) return ev.request_id;
  if (!ev.agent || ev.agent === 'supervisor') return null;
  const matches = tasks.filter(task => task.stageId === ev.agent);
  return matches.length === 1 ? matches[0].id : null;
}

function InvocationStatus({ state }: { state?: string }) {
  const { t } = useTranslation();
  return (
    <StatusPill tone={toneFor(state)} dot={state === 'launching'}>
      {state !== 'launching' && <StatusMark state={state} />}
      {t(`status.${state || 'unknown'}`, { defaultValue: state || t('status.unknown') })}
    </StatusPill>
  );
}

export function InvocationHistory(props: HistoryProps) {
  const { t } = useTranslation();
  const { run, task, tasks } = props;
  const [scope, setScope] = useState<'task' | 'all'>('task');
  const [selected, setSelected] = useState<LiveEvent | null>(null);
  const allEvents = run.live_events ?? [];
  const events = scope === 'task' ? allEvents.filter((ev) => linkedTaskId(ev, tasks) === task.id) : allEvents;

  return (
    <section className="flex flex-col gap-2 text-[11.5px]">
      <div className="flex items-center justify-between gap-2 text-ink-secondary">
        <h4>{t(scope === 'all' ? 'invocations.all' : 'inspector.recentInvocations')}</h4>
        <span className="tabular-nums text-ink-muted">{t('inspector.eventCount', { count: events.length })}</span>
      </div>
      {events.length === 0 && (
        <p className="rounded-[4px] border border-rule bg-bench px-3 py-3 text-ink-muted">
          {t(scope === 'task' ? 'inspector.noEvents' : 'invocations.none')}
        </p>
      )}
      {(scope === 'all' || allEvents.length > 0) && (
        <button type="button" className="self-start text-patina hover:underline"
          onClick={() => setScope(scope === 'task' ? 'all' : 'task')}>
          {scope === 'all' ? t('invocations.onlyTask') : t('invocations.showAll', { count: allEvents.length })}
        </button>
      )}
      {events.map((ev) => (
        <button type="button" key={ev.id} onClick={() => setSelected(ev)}
          className={cn(
            'group flex flex-col gap-1.5 rounded-[5px] border px-3 py-2.5 text-left hover:border-rule-strong focus-visible:outline-patina',
            ev.state === 'running' ? 'border-patina-rule bg-patina-tint'
              : ev.state === 'queued' ? 'border-brass-rule bg-brass-tint' : 'border-rule bg-bench',
          )}>
          <span className="flex w-full items-center gap-2">
            <span className="truncate rounded-[3px] border border-rule bg-canvas px-1.5 py-0.5 font-mono text-ink-secondary">
              {ev.agent || t('status.unknown')}
            </span>
            <InvocationStatus state={ev.state} />
            <span className="ml-auto font-mono tabular-nums text-ink-muted">{formatClock(ev.created_at)}</span>
          </span>
          <span className="flex w-full items-center gap-1.5 font-mono text-ink-primary">
            <span className={cn('truncate', scope === 'all' && 'rounded border border-rule bg-canvas px-1.5 py-0.5')}>
              {linkedTaskId(ev, tasks) || t('invocations.unassigned')}
            </span>
            {ev.decision_action && <span>· {ev.decision_action}</span>}
          </span>
          <span className="line-clamp-2 break-all text-ink-secondary">{ev.summary || ev.request_id || ev.id}</span>
        </button>
      ))}
      {selected && <InvocationDetailModal {...props} event={allEvents.find(ev => ev.id === selected.id) ?? selected}
        onClose={() => setSelected(null)} />}
    </section>
  );
}

function InvocationDetailModal({
  event, run, task, tasks, capabilities, onSelectTask, onAskInSession, onOpenRework, onClose,
}: HistoryProps & { event: LiveEvent; onClose: () => void }) {
  const { t, i18n } = useTranslation();
  const [data, setData] = useState<InvocationDetailResponse | null>(null);
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let current = true;
    setFailed(false);
    api.getInvocationDetail(run.id, event.id).then(
      (value) => { if (current) setData(value); },
      () => { if (current) setFailed(true); },
    );
    return () => { current = false; };
  }, [run.id, event.id, event.state, event.updated_at, event.decision_action, event.target_task_id, retry]);

  const targetId = linkedTaskId(data ?? event, tasks);
  const target = tasks.find((item) => item.id === targetId) ?? null;
  const active = data?.state === 'running' || data?.state === 'queued';
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  const duration = active && data?.created_at ? Math.max(0, now - data.created_at) : data?.duration_seconds;
  const date = (value?: number | null) => value ? new Date(value * 1000).toLocaleString(i18n.language) : '—';
  const decision = data?.decision;
  const destinations = [...new Set([decision?.target_ticket_id, ...(decision?.target_ticket_ids ?? [])].filter(Boolean))];
  const faults = [
    { title: t('invocations.triggerError'), error: data?.trigger_error, code: data?.trigger_error?.error_code, detail: data?.trigger_error?.log_excerpt },
    { title: t('invocations.callError'), error: data?.invocation_error, code: null, detail: data?.invocation_error?.details },
  ];
  return (
    <FoundryModal open onOpenChange={(open) => { if (!open) onClose(); }}
      title={t('invocations.title')} description={event.agent || t('status.unknown')} maxWidthClass="max-w-[760px]"
      footer={
        <div className="flex flex-wrap justify-end gap-2">
          {capabilities.view_messages && (
            <Button size="sm" variant="ghost" onClick={() => { onClose(); onAskInSession(target); }}>
              {capabilities.chat_supervisor ? t('invocations.ask') : t('inspector.viewHistoryInSession')}
            </Button>
          )}
          {capabilities.rework_run && (
            <Button size="sm" onClick={() => { onClose(); onOpenRework(target); }}>
              {t('inspector.submitTargetedRework')}
            </Button>
          )}
        </div>
      }>
      {failed ? (
        <div role="alert" className="flex items-center justify-between text-oxide">
          {t('invocations.error')}
          <Button size="sm" onClick={() => setRetry(n => n + 1)}>{t('invocations.retry')}</Button>
        </div>
      ) : !data ? <p role="status">{t('app.loading')}</p> : (
        <div className="flex flex-col gap-4 break-words text-[12.5px]">
          <dl className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            {[
              [t('invocations.agent'), data.agent],
              [t('invocations.state'), <InvocationStatus key="state" state={data.state} />],
              [t('invocations.task'), target && target.id !== task.id && onSelectTask ? (
                <button key="jump" type="button" className="text-patina hover:underline"
                  onClick={() => { onClose(); onSelectTask(target); }}>{target.id} →</button>
              ) : targetId || target?.id || t('invocations.unassigned')],
              [t('invocations.trigger'), data.trigger_kind],
              [t('invocations.start'), date(data.created_at)],
              [t('invocations.end'), active ? '—' : date(data.updated_at)],
              [t('invocations.duration'), duration == null ? '—' : formatDuration(duration)],
              [t('invocations.stage'), data.target_stage_id],
              ['invocation_id', data.id], ['request_id', data.request_id],
            ].map(([label, value]) => (
              <div key={String(label)} className="min-w-0">
                <dt className="mb-1 text-[11px] text-ink-muted">{label}</dt>
                <dd className="break-all font-mono">{value || '—'}</dd>
              </div>
            ))}
          </dl>
          {decision && (
            <section className="space-y-2 rounded border border-rule bg-canvas p-3">
              <h4 className="flex items-center gap-2 font-semibold">{t('invocations.result')}
                <StatusPill tone={decision.action === 'ok' ? 'patina' : 'brass'}>{decision.action}</StatusPill>
              </h4>
              {destinations.length > 0 && <div className="break-all font-mono text-ink-secondary">{destinations.join(' · ')}</div>}
              <p className="whitespace-pre-wrap">{decision.reason || '—'}</p>
            </section>
          )}
          {faults.map(({ title, error, code, detail }) => error && (
            <section key={title} className="space-y-2 rounded border border-oxide-rule bg-oxide-tint p-3">
              <h4 className="font-semibold text-oxide-text">{[title, error.error_type, code].filter(Boolean).join(' · ')}</h4>
              <p className="whitespace-pre-wrap">{error.message}</p>
              {detail && <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-all text-[11.5px]">{detail}</pre>}
            </section>
          ))}
          {[[t('invocations.input'), data.input_preview], [t('invocations.output'), data.output_preview]].map(([title, text]) => (
            <details className="rounded border border-rule bg-canvas p-3" key={title}>
              <summary className="cursor-pointer text-ink-secondary">{title}</summary>
              <pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-all text-[11.5px]">{text || '—'}</pre>
            </details>
          ))}
        </div>
      )}
    </FoundryModal>
  );
}
