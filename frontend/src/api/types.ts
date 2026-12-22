import type { components } from './schema';

export type Schemas = components['schemas'];

export type Capabilities = Schemas['Capabilities'];
export type BootstrapResponse = Schemas['BootstrapResponse'];
export type BootstrapDefaults = Schemas['BootstrapDefaults'];
export type EnvironmentCheck = Schemas['EnvironmentCheck'];
export type EnvironmentStatus = Schemas['EnvironmentStatus'];
export type JavaInstallStatus = Schemas['JavaInstallStatus'];
export type JavaInstallStartRequest = Schemas['JavaInstallStartRequest'];
export type JavaInstallStartResponse = Schemas['JavaInstallStartResponse'];
export type LocalJavaResponse = Schemas['LocalJavaResponse'];
export type GitInstallStatus = Schemas['GitInstallStatus'];
export type GitInstallStartRequest = Schemas['GitInstallStartRequest'];
export type GitInstallStartResponse = Schemas['GitInstallStartResponse'];
export type LocalGitResponse = Schemas['LocalGitResponse'];
export type LocalInstancesResponse = Schemas['LocalInstancesResponse'];
export type ModelSelectionBase = Schemas['ModelSelectionBase'];
export type ModelSelection = Schemas['ModelSelection'];
export type ModelConfig = Schemas['ModelConfig'];
export type RoleEntry = Schemas['RoleEntry'];
export type UtcTimeWindowSpec = Schemas['UtcTimeWindowSpec'];
export type ModelOffPeakPriceSpec = Schemas['ModelOffPeakPriceSpec'];
export type ModelPriceTierSpec = Schemas['ModelPriceTierSpec'];
export type ModelPriceSpec = Schemas['ModelPriceSpec'];
export type BillingSettings = Schemas['BillingSettings'];
export type PreferencesSettings = Schemas['PreferencesSettings'];
export type RemoteMonitorStatus = Schemas['RemoteMonitorStatus'];
export type CacheSummary = Schemas['CacheSummary'];

export type RunSummary = Schemas['RunSummary'];
export type RunListResponse = Schemas['RunListResponse'];
export type TokenBreakdown = Schemas['TokenBreakdown'];
export type RoleTokenUsage = Schemas['RoleTokenUsage'];
export type RunBudget = Schemas['RunBudget'];
export type StageItem = Schemas['StageItem'];
export type StageGroup = Schemas['StageGroup'];
export type GraphArtifactRef = Schemas['GraphArtifactRef'];
export type GraphNode = Schemas['GraphNode'];
export type InvocationDetailResponse = Schemas['InvocationDetailResponse'];
export type LiveEvent = Schemas['LiveEvent'];
export type DeliveryGate = Schemas['DeliveryGate'];
export type DeliveryJar = Schemas['DeliveryJar'];
export type DeliveryDiffFile = Schemas['DeliveryDiffFile'];
export type DeliverySummary = Schemas['DeliverySummary'];
export type DriverHealthSummary = Schemas['DriverHealthSummary'];
export type UnblockTarget = Schemas['UnblockTarget'];
export type UnblockAction = Schemas['UnblockAction'];
export type ChatAttachmentMeta = Schemas['ChatAttachmentMeta'];
export type ChatAttachmentResponse = Schemas['ChatAttachmentResponse'];
export type ChatImageUpload = Schemas['ChatImageUpload'];
export type ChatMessage = Schemas['ChatMessage'];
export type ChatThreadSummary = Schemas['ChatThreadSummary'];
export type SupervisorState = Schemas['SupervisorState'];
export type WorkspaceSpec = Schemas['WorkspaceSpec'];
export type RunRequestInfo = Schemas['RunRequestInfo'];
export type BootstrapStep = Schemas['BootstrapStep'];
export type BootstrapLogEntry = Schemas['BootstrapLogEntry'];
export type BootstrapProgress = Schemas['BootstrapProgress'];
export type RunDetail = Schemas['RunDetail'];
export type RunArtifactResponse = Schemas['RunArtifactResponse'];

export type ReworkRequest = Schemas['ReworkRequest'];
export type ReworkResponse = Schemas['ReworkResponse'];
export type ChatRequest = Schemas['ChatRequest'];
export type ChatResponse = Schemas['ChatResponse'];
export type CancelRequest = Schemas['CancelRequest'];
export type CreateRunRequest = Schemas['CreateRunRequest'];
export type CreateRunResponse = Schemas['CreateRunResponse'];
export type RepositoryInspectRequest = Schemas['RepositoryInspectRequest'];
export type RepositoryInspectResponse = Schemas['RepositoryInspectResponse'];
export type LocalSourceResponse = Schemas['LocalSourceResponse'];
export type SetupRequest = Schemas['SetupRequest'];
export type SetupResponse = Schemas['SetupResponse'];

export type ProviderModelSpec = Schemas['ProviderModelSpec'];
export type ProviderSpec = Schemas['ProviderSpec'];
export type ModelSettingsResponse = Schemas['ModelSettingsResponse'];
export type ModelSettingsSaveRequest = Schemas['ModelSettingsSaveRequest'];
export type ProviderProbeRequest = Schemas['ProviderProbeRequest'];
export type ProviderProbeResponse = Schemas['ProviderProbeResponse'];
export type BudgetSettingsResponse = Schemas['BudgetSettingsResponse'];
export type BillingSettingsRequest = Schemas['BillingSettingsRequest'];
export type BillingSettingsResponse = Schemas['BillingSettingsResponse'];
export type PriceLookupModelItem = Schemas['PriceLookupModelItem'];
export type PriceLookupRequest = Schemas['PriceLookupRequest'];
export type PriceLookupResponse = Schemas['PriceLookupResponse'];
export type PreferencesResponse = Schemas['PreferencesResponse'];
export type RemoteMonitorRequest = Schemas['RemoteMonitorRequest'];
export type UsageRunBucket = Schemas['UsageRunBucket'];
export type UsageSummaryResponse = Schemas['UsageSummaryResponse'];
export type CachePruneResponse = Schemas['CachePruneResponse'];

export type GitHubStatusResponse = Schemas['GitHubStatusResponse'];
export type GitHubLoginResponse = Schemas['GitHubLoginResponse'];
export type WikiDraftSummary = Schemas['WikiDraftSummary'];
export type WikiDraftListResponse = Schemas['WikiDraftListResponse'];
export type WikiDraftDetail = Schemas['WikiDraftDetail'];
export type WikiDraftUpdateRequest = Schemas['WikiDraftUpdateRequest'];
export type WikiDistillStartRequest = Schemas['WikiDistillStartRequest'];
export type WikiDistillEvent = Schemas['WikiDistillEvent'];
export type WikiDistillSessionResponse = Schemas['WikiDistillSessionResponse'];
export type WikiJsonSubmitRequest = Schemas['WikiJsonSubmitRequest'];
export type WikiJsonSubmitResponse = Schemas['WikiJsonSubmitResponse'];

export interface UpdateStatus {
  status: 'idle' | 'checking' | 'current' | 'available' | 'error';
  currentVersion: string;
  latestVersion: string | null;
  releaseUrl: string | null;
  checkedAt: string | null;
  errorCode: string | null;
}

export type LocalSourceSelection =
  | { cancelled: true }
  | (LocalSourceResponse & { cancelled?: false });

export type LocalJavaSelection =
  | { cancelled: true }
  | (LocalJavaResponse & { cancelled?: false });

export type LocalGitSelection =
  | { cancelled: true }
  | (LocalGitResponse & { cancelled?: false });

export type LocalInstancesSelection =
  | { cancelled: true }
  | (LocalInstancesResponse & { cancelled?: false });
