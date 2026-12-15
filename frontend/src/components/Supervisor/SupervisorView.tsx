import { ArrowLeft, Eye, Send, X } from 'lucide-react';
import React, { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { Capabilities, RunDetail } from '../../api/types';
import { formatClock } from '../../lib/format';
import { extractWorkbenchTasks, isTerminalRunStatus, type WorkbenchTask } from '../../lib/stageMap';
import { Button, StatusPill, Textarea, cn } from '../ui/Primitives';

function extractReferencedArtifact(text: string): string | null {
  const match = text.match(
    /(manifest-alignment-report\.json|neoforge-server-probe-report\.json|neoforge-client-probe-report\.json|mixin-target-check\.json|delivery-report\.json|locked-manifest\.json)/,
  );
  return match ? match[1] : null;
}

export function SupervisorView({
  run,
  capabilities,
  draftText,
  onChangeDraftText,
  attachedNodeId,
  onChangeAttachedNodeId,
  sending,
  onSend,
  onBackToWorkbench,
  onPrefillRework,
  onLocateNode,
  onOpenArtifact,
}: {
  run: RunDetail | null;
  capabilities: Capabilities;
  draftText: string;
  onChangeDraftText: (text: string) => void;
  attachedNodeId: string | null;
  onChangeAttachedNodeId: (nodeId: string | null) => void;
  sending: boolean;
  onSend: (content: string) => Promise<void>;
  onBackToWorkbench: () => void;
  onPrefillRework: (instructions: string, targetTask: WorkbenchTask | null) => void;
  onLocateNode: (taskId: string) => void;
  onOpenArtifact: (filename: string) => void;
}) {
  const { t } = useTranslation();
  const [pickerOpen, setPickerOpen] = useState(false);

  const tasks = useMemo(() => extractWorkbenchTasks(run), [run]);
  const attachedTask = useMemo(
    () => (attachedNodeId ? tasks.find((tk) => tk.id === attachedNodeId) ?? null : null),
    [attachedNodeId, tasks],
  );

  if (!run) {
    return (
      <div className="flex flex-1 items-center justify-center p-8 text-[12.5px] text-ink-muted">
        {t('workbench.noRunSelected')}
      </div>
    );
  }

  const runStatus = run.status || run.state || 'unknown';
  const ended = isTerminalRunStatus(runStatus);
  const busy = Boolean(run.supervisor?.busy);
  const canChat = Boolean(capabilities.chat_supervisor) && !ended && !busy && !sending;
  const messages = run.messages ?? [];
  const srcVer = run.request?.source_minecraft || '';
  const tgtVer = run.request?.target_minecraft || '';
  const supervisorModel =
    run.model_policy?.roles?.supervisor?.model ||
    run.model_policy?.default?.model ||
    'supervisor';

  async function submitMessage() {
    if (!canChat || !draftText.trim()) return;
    const prefix = attachedTask
      ? `[Node: ${attachedTask.label} (${attachedTask.id})]\n`
      : '';
    await onSend(prefix + draftText.trim());
    onChangeDraftText('');
    onChangeAttachedNodeId(null);
  }

  function handleKeyDown(ev: React.KeyboardEvent<HTMLTextAreaElement>) {
    if ((ev.metaKey || ev.ctrlKey) && ev.key === 'Enter') {
      ev.preventDefault();
      void submitMessage();
    }
  }

  return (
    <div className="flex flex-1 flex-col min-w-0 min-h-0 overflow-hidden bg-canvas">
      {/* HEADER */}
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-rule px-5 py-3 shrink-0">
        <div className="flex flex-wrap items-center gap-2.5 min-w-0">
          <h1 className="text-[16px] font-semibold text-ink-primary">{t('supervisor.title')}</h1>
          <span className="rounded-[4px] border border-rule bg-bench px-2 py-0.5 font-mono text-[11px] text-ink-secondary">
            {run.project_name || run.mod_id || run.id}
            {srcVer || tgtVer ? ` · ${srcVer || '?'} → ${tgtVer || '?'}` : ''}
          </span>
          <StatusPill
            tone={runStatus === 'failed' ? 'oxide' : runStatus === 'running' ? 'patina' : 'neutral'}
            dot
            pulse={runStatus === 'running'}
          >
            {t(`status.${runStatus}`, { defaultValue: runStatus })}
          </StatusPill>
        </div>

        <div className="flex items-center gap-3">
          <span className="text-[12px] text-ink-muted">
            {!capabilities.chat_supervisor
              ? t('supervisor.readonlyStatus')
              : ended
                ? t('supervisor.ended')
                : busy
                  ? t('supervisor.busy')
                  : t('supervisor.canSend')}
          </span>
          <Button size="sm" onClick={onBackToWorkbench}>
            <ArrowLeft className="h-3.5 w-3.5" />
            {t('supervisor.backToWorkbench')}
          </Button>
        </div>
      </header>

      {/* CONTEXT / READONLY NOTICE BAR */}
      <div
        className={cn(
          'border-b px-5 py-2 text-center text-[11.5px] shrink-0',
          capabilities.chat_supervisor
            ? 'border-rule bg-rail/70 text-ink-muted'
            : 'border-brass-rule bg-brass-tint/70 text-brass flex items-center justify-center gap-2',
        )}
      >
        {!capabilities.chat_supervisor && <Eye className="h-3.5 w-3.5 shrink-0" />}
        <span>
          {capabilities.chat_supervisor
            ? t('supervisor.contextBanner')
            : t('supervisor.readonlyBanner')}
        </span>
      </div>

      {/* MESSAGE THREAD */}
      <div className="flex-1 overflow-y-auto px-4 py-6 min-h-0">
        <div className="mx-auto flex w-full max-w-[760px] flex-col gap-4">
          {messages.length === 0 ? (
            <div className="rounded-[6px] border border-rule bg-bench p-6 text-center text-[12.5px] text-ink-muted">
              {capabilities.chat_supervisor ? t('supervisor.empty') : t('supervisor.emptyReadonly')}
            </div>
          ) : (
            messages.map((msg) => {
              const isUser = msg.role === 'user';
              const mentionedArtifact = !isUser ? extractReferencedArtifact(msg.content) : null;
              const mentionedTask = !isUser
                ? tasks.find(
                    (tk) =>
                      msg.content.includes(tk.id) ||
                      (tk.label && msg.content.includes(tk.label.split(' ')[0])),
                  ) ?? tasks.find((tk) => tk.state === 'failed' || tk.state === 'blocked') ?? null
                : null;

              if (isUser) {
                return (
                  <div
                    key={msg.id}
                    className="rounded-[6px] border border-rule bg-bench px-4 py-3.5"
                  >
                    <div className="flex items-center justify-between gap-2 text-[11.5px]">
                      <span className="font-semibold text-ink-primary">{t('supervisor.you')}</span>
                      <span className="font-mono text-ink-muted tabular-nums">
                        {formatClock(msg.created)}
                      </span>
                    </div>
                    <p className="mt-2 whitespace-pre-wrap break-words text-[13px] text-ink-primary leading-relaxed">
                      {msg.content}
                    </p>
                  </div>
                );
              }

              return (
                <div
                  key={msg.id}
                  className="border-l-2 border-patina pl-4 py-1 flex flex-col gap-3"
                >
                  <div className="flex items-center justify-between gap-2 text-[11.5px]">
                    <span className="inline-flex items-center gap-2 font-semibold text-ink-primary">
                      <span className="h-1.5 w-1.5 rounded-full bg-patina" />
                      {t('supervisor.assistant')}
                    </span>
                    <span className="font-mono text-ink-muted tabular-nums">
                      {formatClock(msg.created)}
                    </span>
                  </div>
                  <p className="whitespace-pre-wrap break-words text-[13px] text-ink-primary leading-relaxed">
                    {msg.content}
                  </p>

                  {(capabilities.rework_run || mentionedTask || mentionedArtifact) && (
                    <div className="rounded-[6px] border border-rule bg-bench p-3 flex flex-col gap-2.5">
                      <div className="flex items-center justify-between gap-2 text-[11px] text-ink-muted">
                        <span>{t('supervisor.nextActions')}</span>
                        {mentionedTask && (
                          <span className="font-mono truncate max-w-[220px]">
                            {mentionedTask.label}
                          </span>
                        )}
                      </div>
                      <div className="flex flex-wrap items-center gap-2">
                        {capabilities.rework_run && (
                          <Button
                            size="sm"
                            variant="primary"
                            onClick={() => onPrefillRework(msg.content, mentionedTask)}
                          >
                            {t('supervisor.prefillRework')}
                          </Button>
                        )}
                        {mentionedTask && (
                          <Button size="sm" onClick={() => onLocateNode(mentionedTask.id)}>
                            {t('supervisor.locateNode')}
                          </Button>
                        )}
                        {mentionedArtifact && capabilities.view_artifacts && (
                          <Button size="sm" onClick={() => onOpenArtifact(mentionedArtifact)}>
                            {t('supervisor.viewRawReport')}
                          </Button>
                        )}
                      </div>
                    </div>
                  )}
                </div>
              );
            })
          )}

          {busy && (
            <div className="border-l-2 border-patina/60 pl-4 py-2 text-[12px] text-patina">
              {t('supervisor.thinking')}
            </div>
          )}
        </div>
      </div>

      {/* COMPOSER (Desktop only when capabilities.chat_supervisor is true) */}
      {capabilities.chat_supervisor && (
        <div className="border-t border-rule bg-canvas px-4 py-4 shrink-0">
          <div className="mx-auto w-full max-w-[760px] flex flex-col gap-2">
            <div className="rounded-[6px] border border-rule bg-bench p-3 flex flex-col gap-2.5">
              <div className="flex flex-wrap items-center gap-2 relative">
                <button
                  type="button"
                  aria-expanded={pickerOpen}
                  aria-haspopup="listbox"
                  onClick={() => setPickerOpen((v) => !v)}
                  className="foundry-btn rounded-[4px] border border-rule bg-canvas px-2.5 py-1 text-[11.5px] text-ink-secondary hover:border-rule-strong hover:text-ink-primary"
                >
                  {t('supervisor.attachNode')}
                </button>

                {attachedTask && (
                  <span className="inline-flex items-center gap-1.5 rounded-[4px] border border-patina-rule bg-patina-tint px-2.5 py-1 text-[11.5px] text-patina">
                    <span className="truncate max-w-[260px]">{attachedTask.label}</span>
                    <button
                      type="button"
                      aria-label={t('supervisor.removeAttachment')}
                      onClick={() => onChangeAttachedNodeId(null)}
                      className="hover:text-ink-primary"
                    >
                      <X className="h-3 w-3" />
                    </button>
                  </span>
                )}

                <div
                  role="listbox"
                  aria-hidden={!pickerOpen}
                  data-open={pickerOpen ? 'true' : 'false'}
                  className="foundry-popover-up absolute left-0 bottom-full mb-1.5 z-20 w-72 max-h-56 overflow-y-auto rounded-[6px] border border-rule-strong bg-bench p-1 shadow-xl"
                >
                  {tasks.length === 0 ? (
                    <div className="p-2 text-[11.5px] text-ink-muted">
                      {t('supervisor.noNodesToAttach')}
                    </div>
                  ) : (
                    tasks.map((tk) => (
                      <button
                        key={tk.id}
                        type="button"
                        role="option"
                        aria-selected={attachedNodeId === tk.id}
                        tabIndex={pickerOpen ? 0 : -1}
                        onClick={() => {
                          onChangeAttachedNodeId(tk.id);
                          setPickerOpen(false);
                        }}
                        className="foundry-popover-item flex w-full items-center justify-between gap-2 rounded-[4px] px-2.5 py-1.5 text-left text-[12px] text-ink-primary"
                      >
                        <span className="truncate">{tk.label}</span>
                        <span className="font-mono text-[10.5px] text-ink-muted shrink-0">
                          {tk.stageId}
                        </span>
                      </button>
                    ))
                  )}
                </div>
              </div>

              <Textarea
                rows={3}
                value={draftText}
                onChange={(e) => onChangeDraftText(e.target.value)}
                onKeyDown={handleKeyDown}
                disabled={ended}
                placeholder={t('supervisor.placeholder')}
                className="border-0 bg-transparent p-0 focus:ring-0 min-h-[64px]"
              />

              <div className="flex items-center justify-between gap-2 border-t border-rule pt-2.5">
                <span className="font-mono text-[11px] text-ink-muted">
                  {supervisorModel} · Supervisor · {t('supervisor.shortcutHint')}
                </span>
                <Button
                  size="sm"
                  variant="primary"
                  disabled={!canChat || !draftText.trim()}
                  onClick={() => void submitMessage()}
                >
                  <Send className="h-3 w-3" />
                  {sending ? t('supervisor.sending') : t('supervisor.send')}
                </Button>
              </div>
            </div>
            <p className="text-[11px] text-ink-muted">{t('supervisor.footerNote')}</p>
          </div>
        </div>
      )}
    </div>
  );
}
