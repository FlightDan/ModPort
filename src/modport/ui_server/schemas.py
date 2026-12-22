"""Pydantic v2 API schemas for the unified ModPort desktop & web UI service."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ErrorResponse(BaseModel):
    error: str


class Capabilities(BaseModel):
    view_runs: bool = True
    rework_run: bool = True
    view_artifacts: bool = True
    view_messages: bool = True
    create_run: bool = False
    cancel_run: bool = False
    chat_supervisor: bool = False
    configure_providers: bool = False
    configure_roles: bool = False
    configure_billing: bool = False
    configure_environment: bool = False
    local_folder_picker: bool = False
    open_workspace: bool = False
    open_artifacts: bool = False
    open_data_dir: bool = False
    wiki_contribute: bool = False
    remote_monitor_control: bool = False
    app_updates: bool = False


class JavaInstallStatus(BaseModel):
    active: bool = False
    state: Literal["idle", "running", "cancelling", "succeeded", "failed", "cancelled"] = "idle"
    stage: Literal[
        "idle",
        "checking",
        "resolving",
        "downloading",
        "extracting",
        "verifying",
        "configuring",
        "succeeded",
        "failed",
        "cancelled",
    ] = "idle"
    scope: Literal["modport", "global"] | None = None
    mirror_preference: Literal["auto", "tuna", "adoptium"] = "auto"
    mirror_id: Literal["tuna", "adoptium"] | None = None
    source_host: str | None = None
    fallback_used: bool = False
    attempt: int = 0
    total_attempts: int = 0
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    percent: float | None = None
    speed_bps: float | None = None
    eta_seconds: float | None = None
    elapsed_seconds: float = 0.0
    extracted_entries: int = 0
    total_entries: int | None = None
    stalled: bool = False
    message: str | None = None
    error: str | None = None
    error_stage: str | None = None
    started_at: float | None = None
    updated_at: float | None = None
    finished_at: float | None = None


class GitInstallStatus(BaseModel):
    active: bool = False
    state: Literal["idle", "running", "cancelling", "succeeded", "failed", "cancelled"] = "idle"
    stage: str = "idle"
    scope: Literal["modport", "global"] | None = None
    mirror_preference: Literal["auto", "npmmirror", "huaweicloud", "github"] = "auto"
    mirror_id: Literal["npmmirror", "huaweicloud", "github"] | None = None
    source_host: str | None = None
    fallback_used: bool = False
    attempt: int = 0
    total_attempts: int = 0
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    percent: float | None = None
    speed_bps: float | None = None
    eta_seconds: float | None = None
    elapsed_seconds: float = 0.0
    extracted_entries: int = 0
    total_entries: int | None = None
    stalled: bool = False
    message: str | None = None
    error: str | None = None
    error_stage: str | None = None
    started_at: float | None = None
    updated_at: float | None = None
    finished_at: float | None = None


class EnvironmentCheck(BaseModel):
    id: str
    label: str
    ready: bool
    detail: str
    source: str | None = None
    optional: bool | None = None
    action: str | None = None
    action_label: str | None = None
    secondary_action: str | None = None
    secondary_action_label: str | None = None


class EnvironmentStatus(BaseModel):
    ready: bool
    checks: list[EnvironmentCheck] = Field(default_factory=list)
    java_install: JavaInstallStatus | None = None
    git_install: GitInstallStatus | None = None


class ModelSelectionBase(BaseModel):
    model: str
    reasoning_effort: str


class ModelSelection(ModelSelectionBase):
    fallback: ModelSelectionBase | None = None


class ModelConfig(BaseModel):
    default: ModelSelection
    roles: dict[str, ModelSelection] = Field(default_factory=dict)
    stages: dict[str, ModelSelection] = Field(default_factory=dict)


class RoleEntry(BaseModel):
    id: str
    label: str
    group: str
    target: str
    stage: str | None = None
    selection: ModelSelection


class UtcTimeWindowSpec(BaseModel):
    start_utc: str
    end_utc: str
    weekdays: list[int] = Field(default_factory=lambda: [1, 2, 3, 4, 5, 6, 7])


class ModelOffPeakPriceSpec(BaseModel):
    windows: list[UtcTimeWindowSpec] = Field(default_factory=list)
    input: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0
    output: float = 0.0


class ModelPriceTierSpec(BaseModel):
    min_context_tokens: int = Field(ge=1, le=100_000_000)
    input: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0
    output: float = 0.0


class ModelPriceSpec(BaseModel):
    input: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0
    output: float = 0.0
    tiers: list[ModelPriceTierSpec] = Field(default_factory=list)
    off_peak: ModelOffPeakPriceSpec | None = None


class BillingSettings(BaseModel):
    currency: Literal["USD", "CNY"] = "USD"
    soft_alert_usd: float | None = 15.0
    default_max_hours: float = 4.0
    default_max_tokens: int = 5_000_000
    prices: dict[str, ModelPriceSpec] = Field(default_factory=dict)


class PreferencesSettings(BaseModel):
    max_parallel_coders: int = 3
    default_workspace_mode: Literal["git_worktree", "copy", "direct"] = "git_worktree"
    watchdog_enabled: bool = True
    remote_monitor_host: str = "127.0.0.1"
    remote_monitor_port: int = 8740


class RemoteMonitorStatus(BaseModel):
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8740
    url: str | None = None
    token: str | None = None


class CacheSummary(BaseModel):
    cache_bytes: int = 0
    file_count: int = 0
    probe_cache_versions: list[str] = Field(default_factory=list)


class BootstrapDefaults(BaseModel):
    max_seconds: int = 14400
    max_tokens: int = 5_000_000
    unlimited_budget: bool = False
    source_loader: str = "forge"
    target_loader: str = "neoforge"
    max_parallel_coders: int = 3
    default_workspace_mode: Literal["git_worktree", "copy", "direct"] = "git_worktree"
    validation_scope: Literal["full", "compile_package"] = "full"


class ChatThreadSummary(BaseModel):
    thread_id: str
    title: str
    title_source: Literal["llm", "fallback"] = "fallback"
    message_count: int = 0
    turn_count: int = 0
    created_at: float | None = None
    updated_at: float | None = None


class RunSummary(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    project_name: str
    mod_id: str | None = None
    status: str
    source_minecraft: str | None = None
    target_minecraft: str | None = None
    source_loader: str | None = None
    target_loader: str | None = None
    branch: str | None = None
    acceptance_status: str | None = None
    created_at: float | None = None
    updated_at: float | None = None
    message_count: int = 0
    last_message_at: float | None = None
    chat_threads: list[ChatThreadSummary] = Field(default_factory=list)


class RunListResponse(BaseModel):
    runs: list[RunSummary] = Field(default_factory=list)


class BootstrapResponse(BaseModel):
    mode: Literal["desktop", "web"]
    auth_state: Literal["authenticated", "login_required"]
    capabilities: Capabilities
    app_version: str = "2.0.0"
    workflow_version: int = 1
    platform: str | None = None
    data_root: str | None = None
    defaults: BootstrapDefaults | None = None
    model_config_data: ModelConfig | None = Field(default=None, alias="model_config")
    billing: BillingSettings | None = None
    preferences: PreferencesSettings | None = None
    remote_monitor: RemoteMonitorStatus | None = None
    cache_summary: CacheSummary | None = None
    roles: list[RoleEntry] = Field(default_factory=list)
    environment: EnvironmentStatus | None = None
    recent_runs: list[RunSummary] = Field(default_factory=list)

    model_config = ConfigDict(populate_by_name=True)


class TokenBreakdown(BaseModel):
    input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    total_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    visible_output_tokens: int | None = None
    total_tokens: int | None = None
    model_turns: int | None = None
    cache_hit_ratio: float | None = None
    reasoning_ratio: float | None = None
    breakdown_complete: bool = False


class RoleTokenUsage(TokenBreakdown):
    role: str
    calls: int = 0
    model_turns: int = 0


class RunBudget(BaseModel):
    model_config = ConfigDict(extra="allow")

    max_seconds: int | None = None
    remaining_seconds: float | None = None
    max_tokens: int | None = None
    used_tokens: int | None = None
    unlimited_budget: bool | None = None
    time_exhausted: bool | None = None
    token_exhausted: bool | None = None
    deadline_paused: bool | None = None
    token_usage_complete: bool | None = None
    exhausted: bool | None = None
    token_breakdown: TokenBreakdown | None = None


class WorkerProcessInfo(BaseModel):
    state: str = "unknown"
    reason: str | None = None
    observed_at: float | None = None


class StageItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    label: str
    stage_id: str | None = None
    state: str
    sdk_state: str | None = None
    detail: str | None = None
    attempts: int | None = None
    active_agents: int | None = None
    sdk_active_agents: int | None = None
    label_is_stage: bool | None = None
    execution_id: str | None = None
    worker_process: WorkerProcessInfo | None = None


class StageGroup(BaseModel):
    label: str
    state: str
    items: list[StageItem] = Field(default_factory=list)


class GraphArtifactRef(BaseModel):
    name: str
    path: str


class GraphNode(BaseModel):
    id: str
    stage_id: str
    label: str
    objective: str | None = None
    state: str
    dependencies: list[str] = Field(default_factory=list)
    attempt_count: int = 0
    detail: str = ""
    error_code: str | None = None
    updated_at: float | None = None
    paths: list[str] = Field(default_factory=list)
    artifacts: list[GraphArtifactRef] = Field(default_factory=list)


class LiveEvent(BaseModel):
    id: str
    request_id: str = ""
    agent: str = ""
    state: str = "unknown"
    created_at: float | None = None
    updated_at: float | None = None
    duration_seconds: float | None = None
    target_task_id: str | None = None
    target_stage_id: str | None = None
    decision_action: str | None = None
    summary: str = ""


class InvocationDecision(BaseModel):
    action: str
    target_ticket_id: str | None
    target_ticket_ids: list[str]
    reason: str


class InvocationTriggerError(BaseModel):
    error_type: str
    error_code: str
    message: str
    log_excerpt: str


class InvocationError(BaseModel):
    error_type: str
    message: str
    details: str


class InvocationDetailResponse(LiveEvent):
    trigger_kind: str | None
    decision: InvocationDecision | None
    trigger_error: InvocationTriggerError | None
    invocation_error: InvocationError | None
    input_preview: str
    output_preview: str


class DeliveryGate(BaseModel):
    id: str
    index: int
    artifact: str
    available: bool
    status: Literal["passed", "failed", "pending", "deferred"]
    summary: str | None = None
    errors: list[str] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)


class DeliveryJar(BaseModel):
    name: str
    relative_path: str = ""
    size_bytes: int | None = None


class DeliveryDiffFile(BaseModel):
    path: str
    added: int | None = None
    removed: int | None = None
    note: str = ""


class DeliverySummary(BaseModel):
    validation_scope: str = "full"
    gates: list[DeliveryGate] = Field(default_factory=list)
    passed_gates: int = 0
    total_gates: int = 3
    all_hard_gates_passed: bool = False
    jars: list[DeliveryJar] = Field(default_factory=list)
    pending_verification: list[str] = Field(default_factory=list)
    diff_files: list[DeliveryDiffFile] = Field(default_factory=list)
    mixin_check_available: bool = False
    mixin_mismatches: list[Any] = Field(default_factory=list)
    delivery_report_available: bool = False


class DriverHealthSummary(BaseModel):
    driver_identity: str = "unknown"
    worker_active: bool = False
    stalled_without_worker: bool = False
    lease_held: bool = False
    status: str = "unknown"
    heartbeat_age_seconds: float | None = None
    watchdog_state: str = "unknown"


class UnblockTarget(BaseModel):
    ticket_id: str
    role: str
    instance_key: str | None = None
    display: str
    label: str | None = None
    reworkable: bool = False
    state: str = "unknown"


class UnblockAction(BaseModel):
    can_unblock: bool = False
    can_extend_budget: bool = False
    time_exhausted: bool = False
    token_exhausted: bool = False
    block_kind: str = "unknown"
    block_reason: str | None = None
    disabled_reason: str | None = None
    recommended_targets: list[str] = Field(default_factory=list)
    recommended_displays: list[str] = Field(default_factory=list)
    recommended_labels: list[str] = Field(default_factory=list)
    recommended_instructions: str | None = None
    available_targets: list[UnblockTarget] = Field(default_factory=list)


class ChatAttachmentMeta(BaseModel):
    id: str
    name: str
    mime_type: str
    size_bytes: int = 0


class ChatAttachmentResponse(ChatAttachmentMeta):
    data_url: str


class ChatImageUpload(BaseModel):
    name: str = ""
    mime_type: str = ""
    data_base64: str


class ChatMessage(BaseModel):
    id: str
    role: Literal["user", "supervisor"]
    content: str
    state: str
    created: float | None = None
    thread_id: str = "default"
    attachments: list[ChatAttachmentMeta] = Field(default_factory=list)
    error_code: str | None = None
    error_model: str | None = None


class SupervisorState(BaseModel):
    busy: bool = False


class WorkspaceSpec(BaseModel):
    model_config = ConfigDict(extra="allow")

    mode: str | None = None
    path: str | None = None
    branch: str | None = None


class RunRequestInfo(BaseModel):
    mod_id: str | None = None
    source_minecraft: str | None = None
    target_minecraft: str | None = None
    source_loader: str | None = None
    target_loader: str | None = None
    source_loader_version: str | None = None
    target_loader_version: str | None = None
    validation_scope: str | None = None
    workflow_mode: str | None = None


class BootstrapStep(BaseModel):
    id: Literal["validate", "workspace", "artifacts", "git_store", "driver"]
    state: Literal["pending", "running", "completed", "failed"] = "pending"
    detail: str | None = None
    updated_at: float | None = None


class BootstrapLogEntry(BaseModel):
    seq: int
    step: str
    level: Literal["info", "success", "warning", "error"] = "info"
    text: str
    timestamp: float


class BootstrapProgress(BaseModel):
    active: bool = False
    phase: str = "preparing"
    revision: int = 0
    current_step: str | None = None
    error: str | None = None
    steps: list[BootstrapStep] = Field(default_factory=list)
    logs: list[BootstrapLogEntry] = Field(default_factory=list)


class RunDetail(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    execution_run_id: str | None = None
    run_id: str | None = None
    project_name: str | None = None
    mod_id: str | None = None
    status: str = "unknown"
    state: str | None = None
    desired_state: str | None = None
    acceptance_status: str | None = None
    workflow_version: int | None = None
    elapsed_seconds: float | None = None
    observed_at: float | None = None
    created_at: float | None = None
    updated_at: float | None = None
    stale: bool | None = None
    notice: str | None = None
    error: str | None = None
    sdk_state: str | None = None
    sdk_revision: int | None = None
    request: RunRequestInfo | None = None
    budget: RunBudget = Field(default_factory=RunBudget)
    token_by_role: list[RoleTokenUsage] = Field(default_factory=list)
    stages: dict[str, StageGroup] = Field(default_factory=dict)
    graph: list[GraphNode] = Field(default_factory=list)
    live_events: list[LiveEvent] = Field(default_factory=list)
    delivery: DeliverySummary | None = None
    driver_health: DriverHealthSummary | None = None
    unblock_action: UnblockAction | None = None
    messages: list[ChatMessage] = Field(default_factory=list)
    chat_threads: list[ChatThreadSummary] = Field(default_factory=list)
    supervisor: SupervisorState = Field(default_factory=SupervisorState)
    workspace: WorkspaceSpec | None = None
    workspace_branch: str | None = None
    artifacts_dir: str | None = None
    model_policy: ModelConfig | None = None
    bootstrap: BootstrapProgress | None = None
    groups: list[dict[str, Any]] | None = None


class RunArtifactResponse(BaseModel):
    name: str
    relative_path: str
    content: str
    truncated: bool = False


class ReworkRequest(BaseModel):
    target_ticket_ids: list[str] | None = None
    instructions: str | None = None
    resume_only: bool = False
    operation_id: str | None = None
    additional_seconds: int | None = Field(default=None, ge=0, le=31_536_000)
    additional_tokens: int | None = Field(default=None, ge=0, le=100_000_000_000)
    additional_agent_assignments: int | None = Field(default=None, ge=0, le=1_000_000)
    unlimited_budget: bool | None = None


class ReworkResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    ok: bool = True
    run_id: str | None = None
    reopen_epoch: int | None = None
    applied_action: str | None = None
    target_displays: list[str] = Field(default_factory=list)
    driver_launched: bool | None = None
    driver_mode: str | None = None
    run: RunDetail | None = None


class ChatModelOverride(BaseModel):
    model: str
    reasoning_effort: str | None = None


class ChatRequest(BaseModel):
    message: str = ""
    images: list[ChatImageUpload] = Field(default_factory=list)
    thread_id: str | None = None
    model_override: ChatModelOverride | None = None


class ChatResponse(BaseModel):
    id: str
    role: Literal["user"] = "user"
    content: str
    state: str
    thread_id: str = "default"
    attachments: list[ChatAttachmentMeta] = Field(default_factory=list)
    model_override: ChatModelOverride | None = None


class CancelRequest(BaseModel):
    confirmed: Literal[True]


class CreateRunRequest(BaseModel):
    operation_id: str
    project_name: str
    source_mode: Literal["remote", "local"] = "remote"
    local_source_token: str | None = None
    source_repository: str | None = None
    source_revision: str | None = None
    source_minecraft: str
    target_minecraft: str
    source_loader: Literal["forge", "neoforge", "fabric"] = "forge"
    target_loader: Literal["forge", "neoforge", "fabric"] = "neoforge"
    source_loader_version: str | None = None
    target_loader_version: str | None = None
    max_seconds: int | None = None
    max_tokens: int | None = None
    unlimited_budget: bool | None = None
    model_config_data: ModelConfig | None = Field(default=None, alias="model_config")
    max_parallel_coders: int | None = None
    local_workspace_mode: Literal["git_worktree", "copy", "direct"] | None = None
    local_branch_name: str | None = None
    direct_workspace_confirmed: bool | None = None
    validation_scope: Literal["full", "compile_package"] = "full"
    workflow_mode: Literal["migration", "artifact_verification"] | None = None
    start_stage: str | None = None
    async_submit: bool = False

    model_config = ConfigDict(populate_by_name=True)


class CreateRunResponse(BaseModel):
    id: str
    project_name: str
    status: str


class RepositoryInspectRequest(BaseModel):
    repository: str
    revision: str | None = None


class RepositoryInspectResponse(BaseModel):
    branches: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    default_revision: str | None = None
    detected: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    warnings_translations: dict[str, list[str]] | None = None


class LocalSourceRequest(BaseModel):
    path: str


class LocalSourceResponse(BaseModel):
    token: str
    display_path: str
    name: str
    detected: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    warnings_translations: dict[str, list[str]] | None = None
    git: dict[str, Any] = Field(default_factory=dict)


class LocalJavaRequest(BaseModel):
    path: str


class LocalJavaResponse(BaseModel):
    cancelled: bool = False
    java_home: str
    major: int | None = None
    detail: str
    message: str
    environment: EnvironmentStatus


class LocalGitRequest(BaseModel):
    path: str


class LocalGitResponse(BaseModel):
    cancelled: bool = False
    git_home: str
    git_executable: str
    version: str | None = None
    detail: str
    message: str
    environment: EnvironmentStatus


class LocalInstancesRequest(BaseModel):
    path: str


class LocalInstancesResponse(BaseModel):
    cancelled: bool = False
    instances_dir: str
    source: Literal["default", "custom"] = "custom"
    detail: str
    message: str
    environment: EnvironmentStatus


class SetupRequest(BaseModel):
    action: Literal[
        "prepare_workspace",
        "check_environment",
        "install_java_modport",
        "install_java_global",
        "install_git_modport",
        "install_git_global",
    ]
    mirror: Literal["auto", "tuna", "adoptium", "npmmirror", "huaweicloud", "github"] | None = None


class SetupResponse(BaseModel):
    message: str
    environment: EnvironmentStatus


class JavaInstallStartRequest(BaseModel):
    scope: Literal["modport", "global"]
    mirror: Literal["auto", "tuna", "adoptium"] = "auto"
    replace_active: bool = False


class JavaInstallStartResponse(BaseModel):
    started: bool
    message: str
    java_install: JavaInstallStatus
    environment: EnvironmentStatus


class GitInstallStartRequest(BaseModel):
    scope: Literal["modport", "global"]
    mirror: Literal["auto", "npmmirror", "huaweicloud", "github"] = "auto"
    replace_active: bool = False


class GitInstallStartResponse(BaseModel):
    started: bool
    message: str
    git_install: GitInstallStatus
    environment: EnvironmentStatus


class ProviderModelSpec(BaseModel):
    id: str
    context_window: int
    max_output_tokens: int
    reasoning_efforts: list[str]
    off_peak_pricing: bool = False


class ProviderSpec(BaseModel):
    id: str
    name: str
    api_type: Literal["openai", "openai-compatible", "anthropic"]
    base_url: str
    models: list[ProviderModelSpec]
    api_key_configured: bool | None = None
    api_key: str | None = None


class ProviderSaveSpec(BaseModel):
    id: str
    name: str
    api_type: Literal["openai", "openai-compatible", "anthropic"]
    base_url: str
    models: list[ProviderModelSpec]
    api_key: str | None = None


class ModelSettingsResponse(BaseModel):
    providers: list[ProviderSpec] = Field(default_factory=list)
    model_config_data: ModelConfig = Field(alias="model_config")
    unlimited_budget: bool = False
    billing: BillingSettings = Field(default_factory=BillingSettings)
    preferences: PreferencesSettings = Field(default_factory=PreferencesSettings)

    model_config = ConfigDict(populate_by_name=True)


class ModelSettingsSaveRequest(BaseModel):
    providers: list[ProviderSaveSpec]
    model_config_data: ModelConfig = Field(alias="model_config")
    unlimited_budget: bool | None = None
    billing: BillingSettings | None = None
    preferences: PreferencesSettings | None = None

    model_config = ConfigDict(populate_by_name=True)


class ProviderProbeRequest(BaseModel):
    provider_id: str | None = None
    base_url: str
    api_type: Literal["openai", "openai-compatible", "anthropic"] = "openai-compatible"
    api_key: str | None = None


class ProviderProbeResponse(BaseModel):
    ok: bool
    status: int
    latency_ms: int
    models: list[str] = Field(default_factory=list)
    detail: str


class BudgetSettingsRequest(BaseModel):
    unlimited_budget: bool


class BudgetSettingsResponse(BaseModel):
    unlimited_budget: bool


class BillingSettingsRequest(BaseModel):
    unlimited_budget: bool | None = None
    billing: BillingSettings | None = None


class BillingSettingsResponse(BaseModel):
    unlimited_budget: bool
    billing: BillingSettings


class PriceLookupModelItem(BaseModel):
    key: str
    provider_id: str
    model_id: str
    base_url: str | None = None
    off_peak_pricing: bool = False


class PriceLookupRequest(BaseModel):
    models: list[PriceLookupModelItem] | None = None
    force_refresh: bool = False


class PriceLookupResponse(BaseModel):
    prices: dict[str, ModelPriceSpec] = Field(default_factory=dict)
    matched_sources: dict[str, str] = Field(default_factory=dict)
    sources: list[str] = Field(default_factory=list)
    matched_count: int = 0
    unmatched_models: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class PreferencesResponse(BaseModel):
    preferences: PreferencesSettings


class RemoteMonitorRequest(BaseModel):
    action: Literal["start", "stop", "regenerate_token"]
    host: str | None = None
    port: int | None = None


class ModelUsageBucket(BaseModel):
    input_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    model_turns: int = 0


class UsageRunBucket(BaseModel):
    model: str
    created_at: float | None = None
    input_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    model_turns: int = 0


class UsageSummaryResponse(BaseModel):
    days: int = 7
    total_tokens: int = 0
    input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    total_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    runs_counted: int = 0
    runs_incomplete: int = 0
    cache_hit_ratio: float | None = None
    by_model: dict[str, ModelUsageBucket] = Field(default_factory=dict)
    by_run: list[UsageRunBucket] = Field(default_factory=list)


class CachePruneResponse(BaseModel):
    removed_files: int = 0
    freed_bytes: int = 0
    cache_summary: CacheSummary


class GitHubStatusResponse(BaseModel):
    available: bool
    authenticated: bool
    login: str | None = None
    credential_notice: str | None = None
    repository: str | None = None
    error: str | None = None


class GitHubLoginResponse(BaseModel):
    state: str
    verification_url: str | None = None
    user_code: str | None = None
    login: str | None = None
    error: str | None = None


class WikiDraftSummary(BaseModel):
    id: str
    title: str
    kind: str | None = None
    source: dict[str, str] | str | None = None
    target: dict[str, str] | str | None = None
    status: str | None = None
    pr_url: str | None = None
    schema_version: int | None = None
    receipt_id: str | None = None
    submission_mode: str | None = None


class WikiDraftListResponse(BaseModel):
    drafts: list[WikiDraftSummary] = Field(default_factory=list)


class WikiDraftDetail(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    title: str = ""
    body: str = ""
    content: str = ""
    status: str | None = None
    pr_url: str | None = None
    schema_version: int | None = None
    receipt_id: str | None = None
    submission_mode: str | None = None


class WikiDraftUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    title: str | None = None
    body: str | None = None
    content: str | None = None


class WikiExportRequest(BaseModel):
    instance_id: str


class WikiUpdateRequest(BaseModel):
    revision: str | None = None


class WikiSubmitRequest(BaseModel):
    expected_login: str


class WikiDistillStartRequest(BaseModel):
    instance_id: str
    force_restart: bool = False


class WikiDistillEvent(BaseModel):
    seq: int
    ts: str
    phase: str
    message: str


class WikiDistillSessionResponse(BaseModel):
    session_id: str | None = None
    instance_id: str | None = None
    state: str = "idle"
    events: list[WikiDistillEvent] = Field(default_factory=list)
    privacy_contract: list[str] = Field(default_factory=list)
    worker_configured: bool = False
    draft_id: str | None = None
    kind: str | None = None
    source: dict[str, str] | None = None
    target: dict[str, str] | None = None
    applies_to: dict[str, dict[str, str]] | None = None
    json_content: str = ""
    codemod_count: int = 0
    entry_count: int = 0
    submission_status: str | None = None
    receipt_id: str | None = None
    error: str | None = None


class WikiJsonSubmitRequest(BaseModel):
    worker_url: str | None = None


class WikiJsonSubmitResponse(BaseModel):
    id: str
    status: str
    submission_mode: str
    worker_configured: bool = False
    receipt_id: str | None = None
    bytes_sent: int | None = None
    bytes_queued: int | None = None


class LoginRequest(BaseModel):
    password: str


class SessionStatusResponse(BaseModel):
    authenticated: bool


class SseRunSnapshotEvent(BaseModel):
    event: Literal["run_snapshot"] = "run_snapshot"
    data: RunDetail
