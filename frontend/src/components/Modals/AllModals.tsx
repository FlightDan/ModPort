import { Copy, ExternalLink, RefreshCw } from 'lucide-react';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api } from '../../api/client';
import { getBridge } from '../../api/transport';
import type {
  GitHubLoginResponse,
  GitHubStatusResponse,
  ModelConfig,
  ModelSelection,
  ProviderSpec,
  RunArtifactResponse,
  RunDetail,
  WikiDraftDetail,
  WikiDraftSummary,
} from '../../api/types';
import { generateUuidHex, safeContributionUrl } from '../../lib/format';
import {
  buildModelCatalog,
  canonicalizeModelId,
  findActiveFallback,
  findCatalogEntry,
  isValidSelectionBase,
} from '../../lib/modelSettings';
import { Button, FoundryModal, Input, Select, StatusPill, Textarea, cn } from '../ui/Primitives';

/* 1. Rework Modal */
export function ReworkModal({
  open,
  onOpenChange,
  run,
  initialTargetIds,
  initialInstructions,
  onSubmitted,
  onNotify,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  run: RunDetail | null;
  initialTargetIds: string[];
  initialInstructions: string;
  onSubmitted: () => void;
  onNotify: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
}) {
  const { t } = useTranslation();
  const [selectedTargets, setSelectedTargets] = useState<string[]>([]);
  const [instructions, setInstructions] = useState('');
  const [resumeOnly, setResumeOnly] = useState(false);
  const [busy, setBusy] = useState(false);

  const targets = run?.unblock_action?.available_targets ?? [];
  const recommended = new Set(run?.unblock_action?.recommended_targets ?? []);

  useEffect(() => {
    if (!open) return;
    if (initialTargetIds.length > 0) {
      setSelectedTargets(initialTargetIds);
    } else if (run?.unblock_action?.recommended_targets?.length) {
      setSelectedTargets([...run.unblock_action.recommended_targets]);
    } else {
      setSelectedTargets([]);
    }
    setInstructions(initialInstructions || run?.unblock_action?.recommended_instructions || '');
    setResumeOnly(false);
  }, [initialInstructions, initialTargetIds, open, run]);

  function toggleTarget(tid: string) {
    setSelectedTargets((prev) =>
      prev.includes(tid) ? prev.filter((id) => id !== tid) : [...prev, tid],
    );
  }

  async function handleSubmit() {
    if (!run || busy) return;
    setBusy(true);
    try {
      await api.submitRework(run.id, {
        target_ticket_ids: !resumeOnly && selectedTargets.length > 0 ? selectedTargets : undefined,
        instructions: instructions.trim() || undefined,
        resume_only: resumeOnly,
        operation_id: generateUuidHex(),
      });
      onNotify('success', t('modals.reworkSubmitted'));
      onOpenChange(false);
      onSubmitted();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <FoundryModal
      open={open}
      onOpenChange={onOpenChange}
      title={t('modals.reworkTitle')}
      description={t('modals.reworkDesc')}
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>{t('app.cancel')}</Button>
          <Button variant="primary" disabled={busy || !run} onClick={() => void handleSubmit()}>
            {t('modals.reworkSubmit')}
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-4">
        <div className="flex flex-col gap-2">
          <div className="text-[12px] font-medium text-ink-secondary">{t('modals.reworkTargets')}</div>
          {targets.length === 0 ? (
            <div className="rounded-[4px] border border-rule bg-canvas px-3 py-2.5 text-[12px] text-ink-muted">
              {t('modals.reworkDefaultStrategy')}
            </div>
          ) : (
            <div className="flex flex-col gap-1.5 max-h-48 overflow-y-auto">
              {targets.map((tg) => {
                const checked = selectedTargets.includes(tg.ticket_id);
                const isRec = recommended.has(tg.ticket_id);
                return (
                  <label
                    key={tg.ticket_id}
                    className="flex items-center justify-between gap-2 rounded-[4px] border border-rule bg-canvas px-3 py-2 text-[12px] cursor-pointer hover:border-rule-strong"
                  >
                    <span className="inline-flex items-center gap-2 min-w-0">
                      <input
                        type="checkbox"
                        disabled={resumeOnly}
                        checked={checked}
                        onChange={() => toggleTarget(tg.ticket_id)}
                        className="accent-patina"
                      />
                      <span className="truncate text-ink-primary">{tg.label || tg.display}</span>
                    </span>
                    <span className="flex items-center gap-2 shrink-0">
                      {isRec && <StatusPill tone="patina">{t('modals.reworkRecommended')}</StatusPill>}
                      <span className="font-mono text-[11px] text-ink-muted">{tg.state}</span>
                    </span>
                  </label>
                );
              })}
            </div>
          )}
        </div>

        <label className="flex items-center gap-2 text-[12px] text-ink-secondary cursor-pointer">
          <input
            type="checkbox"
            checked={resumeOnly}
            onChange={(e) => setResumeOnly(e.target.checked)}
            className="accent-patina"
          />
          <span>{t('modals.reworkResumeOnly')}</span>
        </label>

        <div className="flex flex-col gap-1.5">
          <label htmlFor="rework-instructions" className="text-[12px] font-medium text-ink-secondary">
            {t('modals.reworkInstructions')}
          </label>
          <Textarea
            id="rework-instructions"
            rows={4}
            value={instructions}
            onChange={(e) => setInstructions(e.target.value)}
            placeholder={t('modals.reworkPlaceholder')}
          />
        </div>
      </div>
    </FoundryModal>
  );
}

/* 2. Redacted Artifact Viewer Modal */
export function ArtifactModal({
  open,
  onOpenChange,
  artifact,
  loading,
  error,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  artifact: RunArtifactResponse | null;
  loading: boolean;
  error: string | null;
}) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);

  let formatted = artifact?.content ?? '';
  if (formatted) {
    try {
      formatted = JSON.stringify(JSON.parse(formatted), null, 2);
    } catch {
      // Keep raw text
    }
  }

  async function handleCopy() {
    if (!formatted) return;
    try {
      await navigator.clipboard.writeText(formatted);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // Ignore clipboard failures
    }
  }

  return (
    <FoundryModal
      open={open}
      onOpenChange={onOpenChange}
      title={artifact?.name || t('inspector.reportsAndFiles')}
      description={
        artifact
          ? `${artifact.relative_path} · ${
              artifact.truncated ? t('modals.artifactTruncated') : t('modals.artifactFull')
            }`
          : undefined
      }
      maxWidthClass="max-w-[780px]"
      footer={
        <>
          <Button size="sm" disabled={!formatted} onClick={() => void handleCopy()}>
            <Copy className="h-3.5 w-3.5" />
            {copied ? t('app.copied') : t('app.copy')}
          </Button>
          <Button size="sm" onClick={() => onOpenChange(false)}>
            {t('app.close')}
          </Button>
        </>
      }
    >
      {loading ? (
        <div className="py-8 text-center text-[12.5px] text-ink-muted">{t('app.loading')}</div>
      ) : error ? (
        <div className="rounded-[4px] border border-oxide-rule bg-oxide-tint p-3 text-[12px] text-oxide-text">
          {error}
        </div>
      ) : (
        <pre className="rounded-[6px] border border-rule bg-rail p-4 font-mono text-[11.5px] text-ink-primary leading-relaxed overflow-x-auto whitespace-pre-wrap break-words max-h-[60dvh]">
          {formatted}
        </pre>
      )}
    </FoundryModal>
  );
}

/* 3. Cancel Run Confirmation Modal */
export function CancelRunModal({
  open,
  onOpenChange,
  runId,
  onCancelled,
  onNotify,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  runId: string | null;
  onCancelled: () => void;
  onNotify: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
}) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);

  async function handleConfirm() {
    if (!runId || busy) return;
    setBusy(true);
    try {
      await api.cancelRun(runId);
      onNotify('info', t('modals.cancelSubmitted'));
      onOpenChange(false);
      onCancelled();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <FoundryModal
      open={open}
      onOpenChange={onOpenChange}
      title={t('modals.cancelTitle')}
      description={t('modals.cancelDesc')}
      maxWidthClass="max-w-[460px]"
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>{t('modals.keepRunning')}</Button>
          <Button variant="danger" disabled={busy || !runId} onClick={() => void handleConfirm()}>
            {t('modals.confirmCancel')}
          </Button>
        </>
      }
    >
      <div className="text-[12px] text-ink-secondary font-mono">{runId}</div>
    </FoundryModal>
  );
}

/* 4. Per-stage Model Overrides Modal */
const OVERRIDABLE_STAGES = [
  'architect',
  'compile_inventory',
  'coder',
  'code_review',
  'probe_adapter',
  'skill_diff',
  'skill_review',
  'artifact_test_report',
] as const;

export function StageOverridesModal({
  open,
  onOpenChange,
  providers,
  modelConfig,
  onChangeStages,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  providers: ProviderSpec[];
  modelConfig: ModelConfig;
  onChangeStages: (stages: Record<string, ModelSelection>) => void;
}) {
  const { t } = useTranslation();
  const catalog = buildModelCatalog(providers);
  const currentStages = modelConfig.stages ?? {};
  const extraStages = Object.keys(currentStages)
    .filter((stage) => !(OVERRIDABLE_STAGES as readonly string[]).includes(stage))
    .sort();
  const displayedStages = [...OVERRIDABLE_STAGES, ...extraStages];
  const activeFallback = findActiveFallback(modelConfig, catalog);
  const validGlobalFallback =
    activeFallback && isValidSelectionBase(activeFallback, catalog) ? activeFallback : null;
  const invalidSelectCls = 'border-oxide-rule bg-oxide-tint text-oxide-text';

  function setStageOverride(stage: string, modelId: string, effort?: string) {
    const next = { ...currentStages };
    if (!modelId) {
      delete next[stage];
    } else {
      const entry = findCatalogEntry(catalog, modelId);
      const resolvedModel = entry ? entry.id : modelId;
      const prev = currentStages[stage];
      const allowed = entry?.efforts ?? ['none'];
      const desiredEffort = effort ?? prev?.reasoning_effort;
      const eff =
        desiredEffort && allowed.includes(desiredEffort) ? desiredEffort : allowed[0] || 'none';
      const candidateFallback = prev?.fallback ?? validGlobalFallback;
      const keepFallback =
        candidateFallback &&
        !(
          canonicalizeModelId(candidateFallback.model) === canonicalizeModelId(resolvedModel) &&
          candidateFallback.reasoning_effort === eff
        );
      next[stage] = {
        model: resolvedModel,
        reasoning_effort: eff,
        ...(keepFallback ? { fallback: candidateFallback } : {}),
      };
    }
    onChangeStages(next);
  }

  return (
    <FoundryModal
      open={open}
      onOpenChange={onOpenChange}
      title={t('modals.stageOverridesTitle')}
      description={t('modals.stageOverridesDesc')}
      maxWidthClass="max-w-[680px]"
      footer={
        <Button variant="primary" onClick={() => onOpenChange(false)}>
          {t('app.done')}
        </Button>
      }
    >
      <div className="flex flex-col gap-2.5">
        {displayedStages.map((stage) => {
          const sel = currentStages[stage];
          const chosenEntry = findCatalogEntry(catalog, sel?.model);
          const isModelMissing = Boolean(sel?.model && !chosenEntry);
          const modelValue = chosenEntry ? chosenEntry.id : (sel?.model || '');
          const efforts = chosenEntry ? chosenEntry.efforts : [];
          const isEffortInvalid = Boolean(sel?.model && !efforts.includes(sel.reasoning_effort));
          return (
            <div
              key={stage}
              className="grid grid-cols-1 sm:grid-cols-[180px_minmax(0,1fr)_120px] items-center gap-2 rounded-[4px] border border-rule bg-canvas p-2.5"
            >
              <span className="font-mono text-[12px] text-ink-primary">{stage}</span>
              <Select
                value={modelValue}
                onChange={(e) => setStageOverride(stage, e.target.value)}
                className={cn('font-mono', isModelMissing && invalidSelectCls)}
              >
                <option value="">{t('modals.inheritRole')}</option>
                {isModelMissing && sel && (
                  <option value={sel.model}>
                    {t('settings.modelUnavailableOption', { model: sel.model })}
                  </option>
                )}
                {catalog.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.id}
                  </option>
                ))}
              </Select>
              <Select
                disabled={!sel?.model || isModelMissing}
                value={sel?.reasoning_effort || ''}
                onChange={(e) => setStageOverride(stage, modelValue, e.target.value)}
                className={cn('font-mono', isEffortInvalid && invalidSelectCls)}
              >
                {isEffortInvalid && sel && (
                  <option value={sel.reasoning_effort}>
                    {t('settings.effortUnavailableOption', { effort: sel.reasoning_effort })}
                  </option>
                )}
                {(efforts.length ? efforts : ['none']).map((ef) => (
                  <option key={ef} value={ef}>
                    {ef}
                  </option>
                ))}
              </Select>
            </div>
          );
        })}
      </div>
    </FoundryModal>
  );
}

/* 5. Community Wiki Research Contributions Modal */
export function WikiModal({
  open,
  onOpenChange,
  onNotify,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onNotify: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
}) {
  const { t } = useTranslation();
  const [ghStatus, setGhStatus] = useState<GitHubStatusResponse | null>(null);
  const [ghLogin, setGhLogin] = useState<GitHubLoginResponse | null>(null);
  const [drafts, setDrafts] = useState<WikiDraftSummary[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<WikiDraftDetail | null>(null);
  const [editTitle, setEditTitle] = useState('');
  const [editBody, setEditBody] = useState('');
  const [editContent, setEditContent] = useState('');
  const [busy, setBusy] = useState(false);

  async function loadAll() {
    try {
      const [status, list] = await Promise.all([api.githubStatus(), api.listWikiDrafts()]);
      setGhStatus(status);
      setDrafts(list.drafts ?? []);
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    }
  }

  useEffect(() => {
    if (open) void loadAll();
  }, [open]);

  async function selectDraft(id: string) {
    setSelectedId(id);
    try {
      const d = await api.getWikiDraft(id);
      setDetail(d);
      setEditTitle(d.title || '');
      setEditBody(d.body || '');
      setEditContent(d.content || '');
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    }
  }

  async function handleStartLogin() {
    try {
      const res = await api.githubStartLogin();
      setGhLogin(res);
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    }
  }

  async function handlePollLogin() {
    try {
      const res = await api.githubLoginStatus();
      setGhLogin(res);
      if (res.state === 'authenticated') {
        await loadAll();
      }
    } catch {
      // Ignore poll errors
    }
  }

  async function handleSaveDraft() {
    if (!selectedId || busy) return;
    setBusy(true);
    try {
      const saved = await api.updateWikiDraft(selectedId, {
        title: editTitle,
        body: editBody,
        content: editContent,
      });
      setDetail(saved);
      onNotify('success', t('modals.wikiSaved'));
      await loadAll();
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleSubmitPr() {
    if (!selectedId || !ghStatus?.login || busy) return;
    setBusy(true);
    try {
      await api.submitWikiDraft(selectedId, ghStatus.login);
      onNotify('success', t('modals.wikiSubmitted'));
      await loadAll();
      await selectDraft(selectedId);
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleUpdateLocalWiki() {
    setBusy(true);
    try {
      await api.updateWikiCache();
      onNotify('success', t('modals.wikiUpdated'));
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  const safeDeviceUrl = safeContributionUrl(ghLogin?.verification_url);
  const safePrUrl = safeContributionUrl(detail?.pr_url);

  return (
    <FoundryModal
      open={open}
      onOpenChange={onOpenChange}
      title={t('modals.wikiTitle')}
      description={t('modals.wikiDesc')}
      maxWidthClass="max-w-[820px]"
      footer={
        <>
          <Button size="sm" disabled={busy} onClick={() => void handleUpdateLocalWiki()}>
            <RefreshCw className="h-3.5 w-3.5" />
            {t('modals.wikiUpdateLocal')}
          </Button>
          <Button size="sm" onClick={() => onOpenChange(false)}>
            {t('app.close')}
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-4">
        <div className="rounded-[6px] border border-rule bg-canvas p-3.5 flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="text-[12px] font-semibold text-ink-primary">{t('modals.wikiGithubAccount')}</div>
            <div className="mt-0.5 text-[12px] text-ink-secondary">
              {ghStatus?.authenticated && ghStatus.login
                ? t('modals.wikiSignedIn', { login: ghStatus.login })
                : ghStatus?.error || t('modals.wikiNotSignedIn')}
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {!ghStatus?.authenticated && ghStatus?.available && (
              <Button size="sm" onClick={() => void handleStartLogin()}>
                {t('modals.wikiSignIn')}
              </Button>
            )}
            {ghLogin?.user_code && (
              <span className="rounded-[4px] border border-patina-rule bg-patina-tint px-2.5 py-1 font-mono text-[12px] font-bold text-patina">
                {ghLogin.user_code}
              </span>
            )}
            {safeDeviceUrl && (
              <Button
                size="sm"
                variant="primary"
                onClick={() => void getBridge().openContributionLink(safeDeviceUrl)}
              >
                <ExternalLink className="h-3.5 w-3.5" />
                {t('modals.wikiOpenDevice')}
              </Button>
            )}
            {ghLogin?.state === 'waiting' && (
              <Button size="sm" onClick={() => void handlePollLogin()}>
                <RefreshCw className="h-3.5 w-3.5" />
              </Button>
            )}
          </div>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-[240px_minmax(0,1fr)] gap-4">
          <div className="flex flex-col gap-2">
            <div className="text-[12px] font-medium text-ink-secondary">{t('modals.wikiDrafts')}</div>
            {drafts.length === 0 ? (
              <div className="rounded-[4px] border border-rule bg-canvas p-3 text-[12px] text-ink-muted">
                {t('modals.wikiNoDrafts')}
              </div>
            ) : (
              <div className="flex flex-col gap-1.5">
                {drafts.map((d) => (
                  <button
                    key={d.id}
                    type="button"
                    onClick={() => void selectDraft(d.id)}
                    className={`rounded-[4px] border p-2.5 text-left text-[12px] ${
                      selectedId === d.id
                        ? 'border-patina-rule bg-patina-tint text-ink-primary'
                        : 'border-rule bg-canvas text-ink-secondary hover:border-rule-strong'
                    }`}
                  >
                    <div className="font-medium truncate">{d.title || d.id}</div>
                    <div className="mt-0.5 font-mono text-[11px] text-ink-muted">
                      {d.status || 'draft'}
                    </div>
                  </button>
                ))}
              </div>
            )}
          </div>

          {detail && (
            <div className="flex flex-col gap-3">
              <div className="flex flex-col gap-1">
                <label className="text-[11.5px] text-ink-secondary">{t('modals.wikiDraftTitle')}</label>
                <Input value={editTitle} onChange={(e) => setEditTitle(e.target.value)} />
              </div>
              <div className="flex flex-col gap-1">
                <label className="text-[11.5px] text-ink-secondary">{t('modals.wikiDraftBody')}</label>
                <Textarea rows={2} value={editBody} onChange={(e) => setEditBody(e.target.value)} />
              </div>
              <div className="flex flex-col gap-1">
                <label className="text-[11.5px] text-ink-secondary">{t('modals.wikiDraftContent')}</label>
                <Textarea
                  rows={8}
                  value={editContent}
                  onChange={(e) => setEditContent(e.target.value)}
                  className="font-mono text-[11.5px]"
                />
              </div>
              <div className="flex flex-wrap items-center justify-end gap-2">
                {safePrUrl && (
                  <Button
                    size="sm"
                    onClick={() => void getBridge().openContributionLink(safePrUrl)}
                  >
                    <ExternalLink className="h-3.5 w-3.5" />
                    {t('modals.wikiViewPr')}
                  </Button>
                )}
                <Button size="sm" disabled={busy} onClick={() => void handleSaveDraft()}>
                  {t('modals.wikiSaveDraft')}
                </Button>
                <Button
                  size="sm"
                  variant="primary"
                  disabled={busy || !ghStatus?.authenticated}
                  onClick={() => void handleSubmitPr()}
                >
                  {t('modals.wikiSubmitPr')}
                </Button>
              </div>
            </div>
          )}
        </div>
      </div>
    </FoundryModal>
  );
}
