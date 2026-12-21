import { getBridge } from './transport';
import type {
  BillingSettingsRequest,
  BillingSettingsResponse,
  BootstrapResponse,
  BudgetSettingsResponse,
  CachePruneResponse,
  ChatAttachmentResponse,
  ChatImageUpload,
  ChatResponse,
  CreateRunRequest,
  CreateRunResponse,
  GitHubLoginResponse,
  GitHubStatusResponse,
  GitInstallStartRequest,
  GitInstallStartResponse,
  GitInstallStatus,
  JavaInstallStartRequest,
  JavaInstallStartResponse,
  JavaInstallStatus,
  ModelSettingsResponse,
  ModelSettingsSaveRequest,
  PreferencesResponse,
  PreferencesSettings,
  PriceLookupRequest,
  PriceLookupResponse,
  ProviderProbeRequest,
  ProviderProbeResponse,
  RemoteMonitorRequest,
  RemoteMonitorStatus,
  RepositoryInspectRequest,
  RepositoryInspectResponse,
  ReworkRequest,
  ReworkResponse,
  InvocationDetailResponse,
  RunArtifactResponse,
  RunDetail,
  RunListResponse,
  SetupRequest,
  SetupResponse,
  UsageSummaryResponse,
  WikiDistillSessionResponse,
  WikiDistillStartRequest,
  WikiDraftDetail,
  WikiDraftListResponse,
  WikiDraftUpdateRequest,
  WikiJsonSubmitRequest,
  WikiJsonSubmitResponse,
} from './types';

export const api = {
  bootstrap: () => getBridge().request<BootstrapResponse>('GET', '/api/bootstrap'),
  listRuns: () => getBridge().request<RunListResponse>('GET', '/api/runs'),
  getRun: (runId: string) =>
    getBridge().request<RunDetail>('GET', `/api/runs/${encodeURIComponent(runId)}`),
  getInvocationDetail: (runId: string, invocationId: string) =>
    getBridge().request<InvocationDetailResponse>(
      'GET',
      `/api/runs/${encodeURIComponent(runId)}/invocations/${encodeURIComponent(invocationId)}`,
    ),
  getRunArtifact: (runId: string, filename: string) =>
    getBridge().request<RunArtifactResponse>(
      'GET',
      `/api/runs/${encodeURIComponent(runId)}/artifact/${encodeURIComponent(filename)}`,
    ),
  submitRework: (runId: string, body: ReworkRequest) =>
    getBridge().request<ReworkResponse>('POST', `/api/runs/${encodeURIComponent(runId)}/rework`, body),
  sendChat: (
    runId: string,
    message: string,
    images?: ChatImageUpload[],
    threadId?: string,
  ) =>
    getBridge().request<ChatResponse>(
      'POST',
      `/api/runs/${encodeURIComponent(runId)}/chat`,
      {
        message,
        ...(images && images.length > 0 ? { images } : {}),
        ...(threadId && threadId !== 'default' ? { thread_id: threadId } : {}),
      },
    ),
  getChatAttachment: (runId: string, attachmentId: string) =>
    getBridge().request<ChatAttachmentResponse>(
      'GET',
      `/api/runs/${encodeURIComponent(runId)}/chat-attachments/${encodeURIComponent(attachmentId)}`,
    ),
  cancelRun: (runId: string) =>
    getBridge().request<RunDetail>('POST', `/api/runs/${encodeURIComponent(runId)}/cancel`, { confirmed: true }),
  createRun: (body: CreateRunRequest) =>
    getBridge().request<CreateRunResponse>('POST', '/api/runs', body),
  inspectRepository: (body: RepositoryInspectRequest) =>
    getBridge().request<RepositoryInspectResponse>('POST', '/api/repository', body),
  runSetup: (body: SetupRequest) =>
    getBridge().request<SetupResponse>('POST', '/api/setup', body),
  getJavaInstallStatus: () =>
    getBridge().request<JavaInstallStatus>('GET', '/api/setup/java'),
  startJavaInstall: (body: JavaInstallStartRequest) =>
    getBridge().request<JavaInstallStartResponse>('POST', '/api/setup/java/start', body),
  cancelJavaInstall: () =>
    getBridge().request<JavaInstallStatus>('POST', '/api/setup/java/cancel', {}),
  clearCustomJava: () =>
    getBridge().request<SetupResponse>('POST', '/api/setup/java/clear-custom', {}),
  getGitInstallStatus: () =>
    getBridge().request<GitInstallStatus>('GET', '/api/setup/git'),
  startGitInstall: (body: GitInstallStartRequest) =>
    getBridge().request<GitInstallStartResponse>('POST', '/api/setup/git/start', body),
  cancelGitInstall: () =>
    getBridge().request<GitInstallStatus>('POST', '/api/setup/git/cancel', {}),
  clearCustomGit: () =>
    getBridge().request<SetupResponse>('POST', '/api/setup/git/clear-custom', {}),
  clearCustomInstances: () =>
    getBridge().request<SetupResponse>('POST', '/api/setup/instances/clear-custom', {}),

  getModelSettings: () => getBridge().request<ModelSettingsResponse>('GET', '/api/model-settings'),
  saveModelSettings: (body: ModelSettingsSaveRequest) =>
    getBridge().request<ModelSettingsResponse>('POST', '/api/model-settings', body),
  probeProvider: (body: ProviderProbeRequest) =>
    getBridge().request<ProviderProbeResponse>('POST', '/api/model-settings/probe', body),
  saveBudgetSettings: (unlimited_budget: boolean) =>
    getBridge().request<BudgetSettingsResponse>('POST', '/api/budget-settings', { unlimited_budget }),
  saveBillingSettings: (body: BillingSettingsRequest) =>
    getBridge().request<BillingSettingsResponse>('POST', '/api/billing-settings', body),
  fetchModelPrices: (body: PriceLookupRequest) =>
    getBridge().request<PriceLookupResponse>('POST', '/api/billing-settings/fetch-prices', body),
  savePreferences: (body: PreferencesSettings) =>
    getBridge().request<PreferencesResponse>('POST', '/api/preferences', body),
  getUsageSummary: () => getBridge().request<UsageSummaryResponse>('GET', '/api/usage-summary'),
  getRemoteMonitor: () => getBridge().request<RemoteMonitorStatus>('GET', '/api/remote-monitor'),
  controlRemoteMonitor: (body: RemoteMonitorRequest) =>
    getBridge().request<RemoteMonitorStatus>('POST', '/api/remote-monitor', body),
  pruneCache: () => getBridge().request<CachePruneResponse>('POST', '/api/cache/prune', {}),

  githubStatus: () => getBridge().request<GitHubStatusResponse>('GET', '/api/github/status'),
  githubLoginStatus: () => getBridge().request<GitHubLoginResponse>('GET', '/api/github/login'),
  githubStartLogin: () => getBridge().request<GitHubLoginResponse>('POST', '/api/github/login', {}),
  githubCancelLogin: () => getBridge().request<GitHubLoginResponse>('POST', '/api/github/login/cancel', {}),
  listWikiDrafts: () => getBridge().request<WikiDraftListResponse>('GET', '/api/wiki/contributions'),
  getWikiDraft: (draftId: string) =>
    getBridge().request<WikiDraftDetail>('GET', `/api/wiki/contributions/${encodeURIComponent(draftId)}`),
  updateWikiDraft: (draftId: string, body: WikiDraftUpdateRequest) =>
    getBridge().request<WikiDraftDetail>('POST', `/api/wiki/contributions/${encodeURIComponent(draftId)}`, body),
  submitWikiDraft: (draftId: string, expected_login: string) =>
    getBridge().request<Record<string, unknown>>(
      'POST',
      `/api/wiki/contributions/${encodeURIComponent(draftId)}/submit`,
      { expected_login },
    ),
  exportWikiFindings: (instance_id: string) =>
    getBridge().request<Record<string, unknown>>('POST', '/api/wiki/export', { instance_id }),
  updateWikiCache: (revision?: string) =>
    getBridge().request<Record<string, unknown>>('POST', '/api/wiki/update', revision ? { revision } : {}),
  getLatestWikiDistill: () =>
    getBridge().request<WikiDistillSessionResponse>('GET', '/api/wiki/distill'),
  startWikiDistill: (body: WikiDistillStartRequest) =>
    getBridge().request<WikiDistillSessionResponse>('POST', '/api/wiki/distill', body),
  getWikiDistillSession: (sessionId: string) =>
    getBridge().request<WikiDistillSessionResponse>(
      'GET',
      `/api/wiki/distill/${encodeURIComponent(sessionId)}`,
    ),
  submitWikiDraftJson: (draftId: string, body?: WikiJsonSubmitRequest) =>
    getBridge().request<WikiJsonSubmitResponse>(
      'POST',
      `/api/wiki/contributions/${encodeURIComponent(draftId)}/submit-json`,
      body ?? {},
    ),

  login: (password: string) =>
    getBridge().request<Record<string, unknown>>('POST', '/api/login', { password }),
  logout: () => getBridge().request<Record<string, unknown>>('POST', '/api/logout', {}),
};
