import { Check, FolderOpen, GitBranch, RefreshCw, Search, X } from 'lucide-react';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api } from '../../api/client';
import { getBridge } from '../../api/transport';
import type {
  BootstrapResponse,
  Capabilities,
  CreateRunRequest,
  GitInstallStatus,
  JavaInstallStatus,
  RepositoryInspectResponse,
  RunDetail,
} from '../../api/types';
import type { LaunchpadDraft, TargetPresetId } from '../../lib/draftStore';
import { formatInteger } from '../../lib/format';
import { Button, Input, Select, cn } from '../ui/Primitives';

const PROBE_VERIFIED_TARGETS: ReadonlyArray<{
  id: Exclude<TargetPresetId, 'custom'>;
  minecraft: string;
  loader: 'neoforge';
  verifiedLoaderVersion: string;
}> = [
  { id: '26.1', minecraft: '26.1', loader: 'neoforge', verifiedLoaderVersion: '26.1.0.19-beta' },
  { id: '26.1.1', minecraft: '26.1.1', loader: 'neoforge', verifiedLoaderVersion: '26.1.1.15-beta' },
  { id: '26.1.2', minecraft: '26.1.2', loader: 'neoforge', verifiedLoaderVersion: '26.1.2.130' },
  { id: '26.3', minecraft: '26.3', loader: 'neoforge', verifiedLoaderVersion: '26.3.0.119' },
  { id: '26.4', minecraft: '26.4', loader: 'neoforge', verifiedLoaderVersion: '26.4.0.19-beta' },
];

const START_STAGES = [
  { id: 'preparation', numKey: 'stage1', nameKey: 'stage1Name', descKey: 'stage1Desc', summaryKey: 'stage1Summary' },
  { id: 'planning', numKey: 'stage2', nameKey: 'stage2Name', descKey: 'stage2Desc', summaryKey: 'stage2Summary' },
  { id: 'coding', numKey: 'stage3', nameKey: 'stage3Name', descKey: 'stage3Desc', summaryKey: 'stage3Summary' },
  { id: 'verification', numKey: 'stage4', nameKey: 'stage4Name', descKey: 'stage4Desc', summaryKey: 'stage4Summary' },
  { id: 'artifact_verification', numKey: 'stage5', nameKey: 'stage5Name', descKey: 'stage5Desc', summaryKey: 'stage5Summary' },
] as const;

export function LaunchpadView({
  bootstrap,
  capabilities,
  draft,
  javaInstall,
  gitInstall,
  onUpdateDraft,
  onRunCreated,
  onOpenEnvironmentSettings,
  onNotify,
}: {
  bootstrap: BootstrapResponse | null;
  capabilities: Capabilities;
  draft: LaunchpadDraft;
  javaInstall?: JavaInstallStatus | null;
  gitInstall?: GitInstallStatus | null;
  onUpdateDraft: (patch: Partial<LaunchpadDraft>) => void;
  onRunCreated: (runId: string, initialRun?: RunDetail) => void;
  onOpenEnvironmentSettings?: () => void;
  onNotify: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
}) {
  const { t } = useTranslation();
  const [detectingRepo, setDetectingRepo] = useState(false);
  const [repoInfo, setRepoInfo] = useState<RepositoryInspectResponse | null>(null);
  const [localGitCanBranch, setLocalGitCanBranch] = useState(true);
  const [localWarnings, setLocalWarnings] = useState<string[]>([]);
  const [submitting, setSubmitting] = useState(false);

  const isRemote = draft.sourceMode === 'remote';
  const envReady = Boolean(bootstrap?.environment?.ready);
  const effectiveJavaInstall = javaInstall ?? bootstrap?.environment?.java_install ?? null;
  const javaInstalling = Boolean(
    effectiveJavaInstall &&
      (effectiveJavaInstall.active ||
        effectiveJavaInstall.state === 'running' ||
        effectiveJavaInstall.state === 'cancelling'),
  );
  const javaInstallProgressText =
    typeof effectiveJavaInstall?.percent === 'number' && Number.isFinite(effectiveJavaInstall.percent)
      ? `${Math.round(effectiveJavaInstall.percent)}%`
      : t(`settings.javaSteps.${effectiveJavaInstall?.stage === 'extracting' ? 'extract' : effectiveJavaInstall?.stage === 'verifying' ? 'verify' : effectiveJavaInstall?.stage === 'configuring' ? 'configure' : effectiveJavaInstall?.stage === 'downloading' ? 'download' : 'resolve'}`);
  const effectiveGitInstall = gitInstall ?? bootstrap?.environment?.git_install ?? null;
  const gitInstalling = Boolean(
    effectiveGitInstall &&
      (effectiveGitInstall.active ||
        effectiveGitInstall.state === 'running' ||
        effectiveGitInstall.state === 'cancelling'),
  );
  const gitInstallProgressText =
    typeof effectiveGitInstall?.percent === 'number' && Number.isFinite(effectiveGitInstall.percent)
      ? `${Math.round(effectiveGitInstall.percent)}%`
      : t(`settings.javaSteps.${effectiveGitInstall?.stage === 'extracting' ? 'extract' : effectiveGitInstall?.stage === 'verifying' ? 'verify' : effectiveGitInstall?.stage === 'configuring' ? 'configure' : effectiveGitInstall?.stage === 'downloading' ? 'download' : 'resolve'}`);
  const modelConfig = bootstrap?.model_config;
  const coderModel = modelConfig?.roles?.coder?.model || modelConfig?.default?.model || '—';
  const defaults = bootstrap?.defaults;
  const unlimitedBudget = Boolean(defaults?.unlimited_budget);
  const defaultHours = defaults?.max_seconds ? Math.round((defaults.max_seconds / 3600) * 10) / 10 : 4;
  const defaultTokens = defaults?.max_tokens ?? 5_000_000;

  const isCustomTarget = draft.targetPreset === 'custom';
  const activeVerifiedTarget = PROBE_VERIFIED_TARGETS.find((item) => item.id === draft.targetPreset) ?? null;
  const activeStageMeta = START_STAGES.find((s) => s.id === draft.startStage) ?? START_STAGES[0];
  const sourceReady = isRemote ? Boolean(draft.sourceRepository.trim()) : Boolean(draft.localSourceToken);

  async function handleChooseFolder() {
    try {
      const selected = await getBridge().selectSourceDirectory();
      if (selected.cancelled) return;
      const detected = selected.detected ?? {};
      const gitObj = (selected.git ?? {}) as { can_branch?: boolean };
      const canBranch = gitObj.can_branch !== false;
      setLocalGitCanBranch(canBranch);
      setLocalWarnings(selected.warnings ?? []);
      onUpdateDraft({
        sourceMode: 'local',
        localSourceToken: selected.token,
        localDisplayPath: selected.display_path,
        projectName: draft.projectName || selected.name || '',
        localWorkspaceMode: canBranch ? draft.localWorkspaceMode : 'copy',
        sourceMinecraft: typeof detected.source_minecraft === 'string' ? detected.source_minecraft : draft.sourceMinecraft,
        sourceLoader:
          detected.source_loader === 'forge' || detected.source_loader === 'neoforge' || detected.source_loader === 'fabric'
            ? detected.source_loader
            : draft.sourceLoader,
        sourceLoaderVersion:
          typeof detected.source_loader_version === 'string'
            ? detected.source_loader_version
            : draft.sourceLoaderVersion,
      });
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    }
  }

  async function handleDetectRepository() {
    if (!draft.sourceRepository.trim() || detectingRepo) return;
    setDetectingRepo(true);
    try {
      const info = await api.inspectRepository({
        repository: draft.sourceRepository.trim(),
        revision: draft.sourceRevision.trim() || undefined,
      });
      setRepoInfo(info);
      const detected = info.detected ?? {};
      const repoSlug = draft.sourceRepository.trim().replace(/\/+$/, '').split('/').pop()?.replace(/\.git$/, '') || '';
      onUpdateDraft({
        projectName: draft.projectName || repoSlug,
        sourceRevision: draft.sourceRevision || info.default_revision || '',
        sourceMinecraft: typeof detected.source_minecraft === 'string' ? detected.source_minecraft : draft.sourceMinecraft,
        sourceLoader:
          detected.source_loader === 'forge' || detected.source_loader === 'neoforge' || detected.source_loader === 'fabric'
            ? detected.source_loader
            : draft.sourceLoader,
        sourceLoaderVersion:
          typeof detected.source_loader_version === 'string'
            ? detected.source_loader_version
            : draft.sourceLoaderVersion,
      });
      onNotify('success', t('launchpad.repoDetected'));
    } catch (err) {
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setDetectingRepo(false);
    }
  }

  function handleTargetPresetChange(preset: TargetPresetId) {
    const matched = PROBE_VERIFIED_TARGETS.find((item) => item.id === preset);
    if (matched) {
      onUpdateDraft({
        targetPreset: matched.id,
        targetMinecraft: matched.minecraft,
        targetLoader: matched.loader,
        targetLoaderVersion: '',
      });
    } else {
      onUpdateDraft({ targetPreset: 'custom' });
    }
  }

  async function handleCreate() {
    if (submitting || !modelConfig) return;
    setSubmitting(true);
    try {
      const isArtifactVerify = draft.startStage === 'artifact_verification';
      const payload: CreateRunRequest = {
        operation_id: draft.operationId,
        project_name: draft.projectName.trim(),
        source_mode: draft.sourceMode,
        source_minecraft: draft.sourceMinecraft.trim(),
        target_minecraft: draft.targetMinecraft.trim(),
        source_loader: draft.sourceLoader,
        target_loader: draft.targetLoader,
        source_loader_version: draft.sourceLoaderVersion.trim() || null,
        target_loader_version: draft.targetLoaderVersion.trim() || null,
        unlimited_budget: unlimitedBudget,
        max_seconds: unlimitedBudget ? null : (defaults?.max_seconds ?? 14400),
        max_tokens: unlimitedBudget ? null : defaultTokens,
        max_parallel_coders: defaults?.max_parallel_coders ?? 3,
        validation_scope: isArtifactVerify ? 'full' : draft.validationScope,
        workflow_mode: isArtifactVerify ? 'artifact_verification' : 'migration',
        start_stage: draft.startStage === 'preparation' ? null : draft.startStage,
        model_config: modelConfig,
        async_submit: true,
      };
      if (draft.sourceMode === 'remote') {
        payload.source_repository = draft.sourceRepository.trim();
        payload.source_revision = draft.sourceRevision.trim() || null;
      } else {
        payload.local_source_token = draft.localSourceToken;
        payload.local_workspace_mode = draft.localWorkspaceMode;
        if (draft.localWorkspaceMode === 'git_worktree' && draft.localBranchName.trim()) {
          payload.local_branch_name = draft.localBranchName.trim();
        }
        if (draft.localWorkspaceMode === 'direct') {
          payload.direct_workspace_confirmed = draft.directWorkspaceConfirmed;
        }
      }
      const nowSec = Date.now() / 1000;
      const created = await api.createRun(payload);
      const initialRun: RunDetail = {
        id: created.id,
        project_name: created.project_name,
        status: created.status,
        elapsed_seconds: 0,
        observed_at: nowSec,
        request: {
          source_minecraft: payload.source_minecraft,
          target_minecraft: payload.target_minecraft,
          source_loader: payload.source_loader,
          target_loader: payload.target_loader,
          source_loader_version: payload.source_loader_version ?? null,
          target_loader_version: payload.target_loader_version ?? null,
          validation_scope: payload.validation_scope,
          workflow_mode: payload.workflow_mode ?? 'migration',
        },
        budget: {
          max_seconds: payload.max_seconds ?? null,
          max_tokens: payload.max_tokens ?? null,
        },
        workspace_branch:
          draft.sourceMode === 'local' && draft.localWorkspaceMode === 'git_worktree' && draft.localBranchName.trim()
            ? draft.localBranchName.trim()
            : null,
        stages: {},
        graph: [],
        live_events: [],
        messages: [],
        supervisor: { busy: false },
        bootstrap: {
          active: true,
          phase: created.status || 'preparing',
          revision: 0,
          current_step: 'workspace',
          error: null,
          steps: [
            { id: 'validate', state: 'completed', detail: null, updated_at: nowSec },
            { id: 'workspace', state: 'running', detail: null, updated_at: nowSec },
            { id: 'artifacts', state: 'pending', detail: null, updated_at: null },
            { id: 'git_store', state: 'pending', detail: null, updated_at: null },
            { id: 'driver', state: 'pending', detail: null, updated_at: null },
          ],
          logs: [],
        },
      };
      onRunCreated(created.id, initialRun);
    } catch (err) {
      // If request timed out after the server already created the instance, navigate to it instead of duplicating.
      try {
        const fresh = await api.bootstrap();
        const existing = (fresh.recent_runs ?? []).find(
          (r) =>
            r.project_name === draft.projectName.trim() &&
            (r.status === 'preparing' ||
              r.status === 'preparing_workspace' ||
              r.status === 'submitting' ||
              r.status === 'launching' ||
              r.status === 'running'),
        );
        if (existing) {
          onRunCreated(existing.id);
          return;
        }
      } catch {
        // Ignore secondary probe errors and surface original failure.
      }
      onNotify('error', err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  }

  const canSubmit =
    !submitting &&
    Boolean(draft.projectName.trim()) &&
    sourceReady &&
    Boolean(draft.sourceMinecraft.trim()) &&
    Boolean(draft.targetMinecraft.trim()) &&
    (isRemote || draft.localWorkspaceMode !== 'direct' || draft.directWorkspaceConfirmed);

  return (
    <div className="flex flex-1 flex-col min-w-0 min-h-0 overflow-hidden bg-canvas">
      <header className="flex flex-wrap items-center justify-between gap-2 border-b border-rule px-6 py-3 min-h-[60px] shrink-0">
        <div className="flex flex-wrap items-baseline gap-3">
          <h1 className="text-[16px] font-semibold leading-6 text-ink-primary">{t('launchpad.title')}</h1>
          <span className="text-[12px] leading-5 text-ink-secondary">{t('launchpad.subtitle')}</span>
        </div>
        <span className="rounded-[4px] border border-rule bg-bench px-2.5 py-1 font-mono text-[11px] text-ink-muted">
          workflow v{bootstrap?.workflow_version ?? 1} · {bootstrap?.app_version ?? '2.0.0'}
        </span>
      </header>

      <div className="flex-1 overflow-y-auto min-h-0">
        <div className="grid grid-cols-1 xl:grid-cols-[minmax(0,1fr)_368px] min-h-full">
          {/* LEFT 3-STEP FORM */}
          <div className="flex flex-col gap-6 p-6 border-b border-rule xl:border-b-0 xl:border-r">
            {/* 01 Source location & workspace */}
            <section className="flex flex-col gap-3">
              <div className="flex items-baseline gap-2.5">
                <span className="font-mono text-[12px] font-semibold text-patina">01</span>
                <h2 className="text-[13.5px] font-semibold text-ink-primary">{t('launchpad.step1Title')}</h2>
                <span className="text-[12px] text-ink-muted">{t('launchpad.step1Desc')}</span>
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2" role="radiogroup" aria-label={t('launchpad.step1Title')}>
                <button
                  type="button"
                  role="radio"
                  aria-checked={!isRemote}
                  onClick={() => onUpdateDraft({ sourceMode: 'local' })}
                  className={cn(
                    'foundry-btn rounded-[6px] border p-3 text-left transition-colors',
                    !isRemote
                      ? 'border-patina-rule bg-patina-tint'
                      : 'border-rule bg-bench hover:border-rule-strong',
                  )}
                >
                  <div className="flex items-center gap-2 text-[12.5px] font-semibold text-ink-primary">
                    <FolderOpen className={cn('h-3.5 w-3.5 shrink-0', !isRemote ? 'text-patina' : 'text-ink-muted')} />
                    <span>{t('launchpad.sourceLocalCardTitle')}</span>
                  </div>
                  <div className="mt-1 text-[11px] text-ink-secondary">{t('launchpad.sourceLocalCardDesc')}</div>
                </button>

                <button
                  type="button"
                  role="radio"
                  aria-checked={isRemote}
                  onClick={() => onUpdateDraft({ sourceMode: 'remote' })}
                  className={cn(
                    'foundry-btn rounded-[6px] border p-3 text-left transition-colors',
                    isRemote
                      ? 'border-patina-rule bg-patina-tint'
                      : 'border-rule bg-bench hover:border-rule-strong',
                  )}
                >
                  <div className="flex items-center gap-2 text-[12.5px] font-semibold text-ink-primary">
                    <GitBranch className={cn('h-3.5 w-3.5 shrink-0', isRemote ? 'text-patina' : 'text-ink-muted')} />
                    <span>{t('launchpad.sourceRemoteCardTitle')}</span>
                  </div>
                  <div className="mt-1 text-[11px] text-ink-secondary">{t('launchpad.sourceRemoteCardDesc')}</div>
                </button>
              </div>

              {!isRemote ? (
                <>
                  <div className="flex gap-2">
                    <Input
                      readOnly
                      value={draft.localDisplayPath}
                      placeholder={t('launchpad.localPlaceholder')}
                      className="font-mono"
                    />
                    <Button
                      disabled={!capabilities.local_folder_picker}
                      onClick={() => void handleChooseFolder()}
                    >
                      <FolderOpen className="h-3.5 w-3.5" />
                      {t('launchpad.chooseFolder')}
                    </Button>
                  </div>

                  <div className="rounded-[6px] border border-rule bg-bench p-3.5 flex flex-col gap-3">
                    <div className="text-[12px] font-medium text-ink-primary">{t('launchpad.workspaceMode')}</div>
                    <div className="grid grid-cols-1 md:grid-cols-3 gap-2">
                      {([
                        { id: 'git_worktree', title: t('launchpad.modeWorktree'), desc: t('launchpad.modeWorktreeDesc'), disabled: !localGitCanBranch },
                        { id: 'copy', title: t('launchpad.modeCopy'), desc: t('launchpad.modeCopyDesc'), disabled: false },
                        { id: 'direct', title: t('launchpad.modeDirect'), desc: t('launchpad.modeDirectDesc'), disabled: false },
                      ] as const).map((opt) => (
                        <button
                          key={opt.id}
                          type="button"
                          disabled={opt.disabled}
                          onClick={() => onUpdateDraft({ localWorkspaceMode: opt.id })}
                          className={cn(
                            'rounded-[4px] border p-2.5 text-left transition-colors disabled:opacity-40',
                            draft.localWorkspaceMode === opt.id
                              ? 'border-patina-rule bg-patina-tint'
                              : 'border-rule bg-canvas hover:border-rule-strong',
                          )}
                        >
                          <div className="text-[12px] font-semibold text-ink-primary">{opt.title}</div>
                          <div className="mt-0.5 text-[11px] text-ink-secondary">{opt.desc}</div>
                        </button>
                      ))}
                    </div>

                    {draft.localWorkspaceMode === 'git_worktree' && (
                      <div className="grid grid-cols-[100px_minmax(0,1fr)] items-center gap-3">
                        <label htmlFor="lp-branch" className="text-[12px] text-ink-secondary">
                          {t('launchpad.branchName')}
                        </label>
                        <Input
                          id="lp-branch"
                          value={draft.localBranchName}
                          onChange={(e) => onUpdateDraft({ localBranchName: e.target.value })}
                          placeholder={t('launchpad.branchPlaceholder')}
                          className="font-mono"
                        />
                      </div>
                    )}

                    {draft.localWorkspaceMode === 'direct' && (
                      <label className="flex items-start gap-2 rounded-[4px] border border-brass-rule bg-brass-tint p-2.5 text-[12px] text-brass cursor-pointer">
                        <input
                          type="checkbox"
                          checked={draft.directWorkspaceConfirmed}
                          onChange={(e) => onUpdateDraft({ directWorkspaceConfirmed: e.target.checked })}
                          className="mt-0.5 accent-patina"
                        />
                        <span>{t('launchpad.directConfirm')}</span>
                      </label>
                    )}

                    {localWarnings.length > 0 && (
                      <div className="rounded-[4px] border border-brass-rule bg-brass-tint px-3 py-2 text-[11.5px] text-brass">
                        {localWarnings.join(' ')}
                      </div>
                    )}
                  </div>
                </>
              ) : (
                <>
                  <div className="grid grid-cols-1 md:grid-cols-[minmax(0,1fr)_160px_auto] gap-2">
                    <Input
                      value={draft.sourceRepository}
                      onChange={(e) => onUpdateDraft({ sourceRepository: e.target.value })}
                      placeholder={t('launchpad.repoPlaceholder')}
                      className="font-mono"
                    />
                    <Input
                      value={draft.sourceRevision}
                      onChange={(e) => onUpdateDraft({ sourceRevision: e.target.value })}
                      placeholder={t('launchpad.revisionPlaceholder')}
                      className="font-mono"
                    />
                    <Button
                      disabled={detectingRepo || !draft.sourceRepository.trim()}
                      onClick={() => void handleDetectRepository()}
                    >
                      <Search className="h-3.5 w-3.5" />
                      {detectingRepo ? t('launchpad.detecting') : t('launchpad.detectRepo')}
                    </Button>
                  </div>

                  <p className="text-[11.5px] text-ink-muted">{t('launchpad.remoteWorkspaceNote')}</p>

                  {repoInfo?.warnings && repoInfo.warnings.length > 0 && (
                    <div className="rounded-[4px] border border-brass-rule bg-brass-tint px-3 py-2 text-[12px] text-brass">
                      {repoInfo.warnings.join(' · ')}
                    </div>
                  )}
                </>
              )}

              <div className="grid grid-cols-[88px_minmax(0,1fr)] items-center gap-3">
                <label htmlFor="lp-project-name" className="text-[12px] text-ink-secondary">
                  {t('launchpad.projectName')}
                </label>
                <Input
                  id="lp-project-name"
                  value={draft.projectName}
                  onChange={(e) => onUpdateDraft({ projectName: e.target.value })}
                  placeholder={t('launchpad.projectNamePlaceholder')}
                />
              </div>
            </section>

            {/* 02 Version targets */}
            <section className="flex flex-col gap-3 border-t border-rule pt-5">
              <div className="flex items-baseline gap-2.5">
                <span className="font-mono text-[12px] font-semibold text-patina">02</span>
                <h2 className="text-[13.5px] font-semibold text-ink-primary">{t('launchpad.step3Title')}</h2>
                <span className="text-[12px] text-ink-muted">{t('launchpad.step3Desc')}</span>
              </div>

              <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                {/* Source version box */}
                <div className="rounded-[6px] border border-rule bg-bench p-3.5 flex flex-col gap-2.5">
                  <div className="flex items-center justify-between text-[12px]">
                    <span className="font-semibold text-ink-primary">{t('launchpad.sourceVersion')}</span>
                    <span className="text-[11px] text-ink-muted">{t('launchpad.sourceHint')}</span>
                  </div>
                  <div className="grid grid-cols-3 gap-2">
                    <Input
                      aria-label="Source MC"
                      value={draft.sourceMinecraft}
                      onChange={(e) => onUpdateDraft({ sourceMinecraft: e.target.value })}
                      placeholder="1.20.1"
                      className="font-mono"
                    />
                    <Select
                      aria-label="Source Loader"
                      value={draft.sourceLoader}
                      onChange={(e) =>
                        onUpdateDraft({
                          sourceLoader: e.target.value as 'forge' | 'neoforge' | 'fabric',
                        })
                      }
                    >
                      <option value="forge">Forge</option>
                      <option value="neoforge">NeoForge</option>
                      <option value="fabric">Fabric</option>
                    </Select>
                    <Input
                      aria-label="Source Loader Version"
                      value={draft.sourceLoaderVersion}
                      onChange={(e) => onUpdateDraft({ sourceLoaderVersion: e.target.value })}
                      placeholder="47.3.0"
                      className="font-mono"
                    />
                  </div>
                </div>

                {/* Target version box */}
                <div className="rounded-[6px] border border-rule bg-bench p-3.5 flex flex-col gap-2.5">
                  <div className="flex items-center justify-between text-[12px]">
                    <span className="font-semibold text-ink-primary">{t('launchpad.targetVersion')}</span>
                    <span className={cn('text-[11px] font-medium', isCustomTarget ? 'text-brass' : 'text-patina')}>
                      {isCustomTarget ? t('launchpad.betaTag') : t('launchpad.probeVerifiedTag')}
                    </span>
                  </div>
                  <div className="grid grid-cols-2 gap-2">
                    <Select
                      aria-label="Target Preset"
                      value={draft.targetPreset}
                      onChange={(e) =>
                        handleTargetPresetChange(e.target.value as TargetPresetId)
                      }
                    >
                      {PROBE_VERIFIED_TARGETS.map((preset) => (
                        <option key={preset.id} value={preset.id}>
                          {t('launchpad.presetVerified', { version: preset.minecraft })}
                        </option>
                      ))}
                      <option value="custom">{t('launchpad.presetCustom')}</option>
                    </Select>
                    {!isCustomTarget && activeVerifiedTarget ? (
                      <Select
                        aria-label="Target Loader Preset"
                        value={draft.targetLoaderVersion}
                        onChange={(e) => onUpdateDraft({ targetLoaderVersion: e.target.value })}
                      >
                        <option value="">
                          {t('launchpad.loaderAutoLatestOption')}
                        </option>
                        <option value={activeVerifiedTarget.verifiedLoaderVersion}>
                          NeoForge {activeVerifiedTarget.verifiedLoaderVersion}
                        </option>
                      </Select>
                    ) : (
                      <Select
                        aria-label="Target Loader"
                        value={draft.targetLoader}
                        onChange={(e) =>
                          onUpdateDraft({
                            targetLoader: e.target.value as 'forge' | 'neoforge' | 'fabric',
                          })
                        }
                      >
                        <option value="neoforge">NeoForge</option>
                        <option value="forge">Forge</option>
                        <option value="fabric">Fabric</option>
                      </Select>
                    )}
                  </div>
                  {isCustomTarget && (
                    <div className="grid grid-cols-2 gap-2">
                      <Input
                        value={draft.targetMinecraft}
                        onChange={(e) => onUpdateDraft({ targetMinecraft: e.target.value })}
                        placeholder="1.21.4"
                        className="font-mono"
                      />
                      <Input
                        value={draft.targetLoaderVersion}
                        onChange={(e) => onUpdateDraft({ targetLoaderVersion: e.target.value })}
                        placeholder="21.4.x"
                        className="font-mono"
                      />
                    </div>
                  )}
                </div>
              </div>

              <div className="flex items-center gap-2.5 rounded-[4px] border border-dashed border-brass-rule bg-brass-tint/60 px-3 py-2 text-[11.5px] text-brass">
                <span className="rounded-[3px] border border-brass-rule px-1.5 py-0.5 font-mono text-[10.5px] shrink-0">
                  Beta
                </span>
                <span>{t('launchpad.betaNotice')}</span>
              </div>
            </section>

            {/* 03 Starting stage */}
            <section className="flex flex-col gap-3 border-t border-rule pt-5">
              <div className="flex items-baseline gap-2.5">
                <span className="font-mono text-[12px] font-semibold text-patina">03</span>
                <h2 className="text-[13.5px] font-semibold text-ink-primary">{t('launchpad.step4Title')}</h2>
                <span className="text-[12px] text-ink-muted">{t('launchpad.step4Desc')}</span>
              </div>

              <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-2">
                {START_STAGES.map((st) => {
                  const selected = draft.startStage === st.id;
                  return (
                    <button
                      key={st.id}
                      type="button"
                      onClick={() =>
                        onUpdateDraft({
                          startStage: st.id,
                          validationScope: st.id === 'artifact_verification' ? 'full' : draft.validationScope,
                        })
                      }
                      className={cn(
                        'foundry-btn rounded-[6px] border p-3 text-left transition-colors',
                        selected
                          ? 'border-patina-rule bg-patina-tint'
                          : 'border-rule bg-bench hover:border-rule-strong',
                      )}
                    >
                      <div className="flex items-center justify-between text-[11px]">
                        <span className={selected ? 'text-patina font-medium' : 'text-ink-muted'}>
                          {t(`launchpad.${st.numKey}`)}
                        </span>
                        {selected && (
                          <span className="text-patina font-medium">
                            {t('launchpad.stageStartBadge')}
                          </span>
                        )}
                      </div>
                      <div className="mt-1.5 text-[13px] font-semibold text-ink-primary">
                        {t(`launchpad.${st.nameKey}`)}
                      </div>
                      <div className="mt-1 text-[11px] text-ink-secondary leading-snug">
                        {t(`launchpad.${st.descKey}`)}
                      </div>
                    </button>
                  );
                })}
              </div>

              <p className="text-[11.5px] text-ink-muted">{t(`launchpad.${activeStageMeta.summaryKey}`)}</p>
            </section>
          </div>

          {/* RIGHT 368px PREFLIGHT PANEL */}
          <aside className="flex flex-col justify-between gap-5 p-6 bg-rail/50">
            <div className="flex flex-col gap-5">
              <div>
                <h2 className="text-[15px] font-semibold text-ink-primary">{t('launchpad.preflightTitle')}</h2>
                <p className="mt-1 text-[11.5px] text-ink-muted">{t('launchpad.preflightDesc')}</p>
              </div>

              <dl className="flex flex-col gap-2.5 text-[12px] border-b border-rule pb-4">
                <div className="flex items-center justify-between gap-2">
                  <dt className="text-ink-muted">{t('launchpad.summaryName')}</dt>
                  <dd className="font-mono text-ink-primary truncate">{draft.projectName || '—'}</dd>
                </div>
                <div className="flex items-center justify-between gap-2">
                  <dt className="text-ink-muted">{t('launchpad.summaryPath')}</dt>
                  <dd className="font-mono text-ink-primary truncate">
                    {draft.sourceMinecraft || '?'} {draft.sourceLoader} → {draft.targetMinecraft || '?'} {draft.targetLoader}
                  </dd>
                </div>
                <div className="flex items-center justify-between gap-2">
                  <dt className="text-ink-muted">{t('launchpad.summarySource')}</dt>
                  <dd className="text-ink-primary">
                    {isRemote ? t('launchpad.remoteSourceLabel') : t('launchpad.localSourceLabel')}
                  </dd>
                </div>
                <div className="flex items-center justify-between gap-2">
                  <dt className="text-ink-muted">{t('launchpad.summaryStage')}</dt>
                  <dd className="text-patina font-medium">
                    {t(`launchpad.${activeStageMeta.numKey}`)} · {t(`launchpad.${activeStageMeta.nameKey}`)}
                  </dd>
                </div>
              </dl>

              <div className="flex flex-col gap-2">
                <div className="text-[12px] font-medium text-ink-secondary">{t('launchpad.scopeHeading')}</div>
                {([
                  { id: 'full', title: t('launchpad.scopeFullTitle'), desc: t('launchpad.scopeFullDesc') },
                  { id: 'compile_package', title: t('launchpad.scopeCompileTitle'), desc: t('launchpad.scopeCompileDesc') },
                ] as const).map((sc) => {
                  const active = draft.validationScope === sc.id;
                  const disabled = draft.startStage === 'artifact_verification' && sc.id === 'compile_package';
                  return (
                    <button
                      key={sc.id}
                      type="button"
                      disabled={disabled}
                      onClick={() => onUpdateDraft({ validationScope: sc.id })}
                      className={cn(
                        'rounded-[6px] border p-3 text-left transition-colors disabled:opacity-45',
                        active
                          ? 'border-patina-rule bg-patina-tint'
                          : 'border-rule bg-bench hover:border-rule-strong',
                      )}
                    >
                      <div className="flex items-center gap-2 text-[12.5px] font-semibold text-ink-primary">
                        <span
                          className={cn(
                            'h-1.5 w-1.5 rounded-full',
                            active ? 'bg-patina' : 'bg-ink-muted',
                          )}
                        />
                        {sc.title}
                      </div>
                      <div className="mt-1 pl-3.5 text-[11px] text-ink-secondary">{sc.desc}</div>
                    </button>
                  );
                })}
              </div>

              <div className="flex flex-col gap-2 border-t border-rule pt-4">
                <div className="text-[12px] font-medium text-ink-secondary">{t('launchpad.localChecks')}</div>
                <ul className="flex flex-col gap-1.5 text-[12px]">
                  <li className="flex items-center gap-2">
                    {envReady ? (
                      <Check className="h-3.5 w-3.5 text-patina shrink-0" />
                    ) : javaInstalling || gitInstalling ? (
                      <RefreshCw
                        className={cn(
                          'h-3.5 w-3.5 shrink-0 animate-spin',
                          (javaInstalling ? effectiveJavaInstall?.stalled : effectiveGitInstall?.stalled)
                            ? 'text-brass'
                            : 'text-patina',
                        )}
                      />
                    ) : (
                      <X className="h-3.5 w-3.5 text-oxide shrink-0" />
                    )}
                    {envReady || !onOpenEnvironmentSettings ? (
                      <span className={envReady ? 'text-ink-secondary' : 'text-oxide-text'}>
                        {envReady ? t('launchpad.envPassed') : t('launchpad.envFailed')}
                      </span>
                    ) : javaInstalling ? (
                      <button
                        type="button"
                        onClick={onOpenEnvironmentSettings}
                        className={cn(
                          'text-left underline underline-offset-2 tabular-nums',
                          effectiveJavaInstall?.stalled
                            ? 'text-brass hover:opacity-85'
                            : 'text-patina hover:opacity-85',
                        )}
                      >
                        {t('launchpad.envInstallingJava', { progress: javaInstallProgressText })}
                      </button>
                    ) : gitInstalling ? (
                      <button
                        type="button"
                        onClick={onOpenEnvironmentSettings}
                        className={cn(
                          'text-left underline underline-offset-2 tabular-nums',
                          effectiveGitInstall?.stalled
                            ? 'text-brass hover:opacity-85'
                            : 'text-patina hover:opacity-85',
                        )}
                      >
                        {t('launchpad.envInstallingGit', { progress: gitInstallProgressText })}
                      </button>
                    ) : (
                      <button
                        type="button"
                        onClick={onOpenEnvironmentSettings}
                        className="text-left text-oxide-text underline underline-offset-2 hover:text-oxide-text-hover"
                      >
                        {t('launchpad.envFailed')}
                      </button>
                    )}
                  </li>
                  <li className="flex items-center gap-2 text-ink-secondary">
                    <Check className="h-3.5 w-3.5 text-patina shrink-0" />
                    <span className="truncate">{t('launchpad.coderModel', { model: coderModel })}</span>
                  </li>
                  <li className="flex items-center gap-2 text-ink-secondary">
                    <Check className="h-3.5 w-3.5 text-patina shrink-0" />
                    <span>
                      {unlimitedBudget
                        ? t('launchpad.budgetUnlimited')
                        : t('launchpad.budgetCapped', {
                            hours: defaultHours,
                            tokens: formatInteger(defaultTokens),
                          })}
                    </span>
                  </li>
                  <li className="flex items-center gap-2">
                    {sourceReady ? (
                      <Check className="h-3.5 w-3.5 text-patina shrink-0" />
                    ) : (
                      <X className="h-3.5 w-3.5 text-brass shrink-0" />
                    )}
                    <span className={sourceReady ? 'text-ink-secondary' : 'text-brass'}>
                      {sourceReady
                        ? t('launchpad.sourceReady')
                        : isRemote
                          ? t('launchpad.needRepoUrl')
                          : t('launchpad.needLocalFolder')}
                    </span>
                  </li>
                </ul>
              </div>
            </div>

            <div className="flex flex-col gap-3 pt-4 border-t border-rule">
              <p className="text-[11px] text-ink-muted leading-relaxed">{t('launchpad.draftNote')}</p>
              <Button
                variant="primary"
                disabled={!canSubmit}
                onClick={() => void handleCreate()}
                className="w-full h-10 text-[13px]"
              >
                {submitting ? t('launchpad.creating') : t('launchpad.createCta')}
              </Button>
            </div>
          </aside>
        </div>
      </div>
    </div>
  );
}
