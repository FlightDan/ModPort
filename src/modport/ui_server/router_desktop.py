"""Desktop-only routes. Physically NOT mounted when running in `web` mode."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, Response

from .http_utils import (
    MAX_BODY_CHAT,
    MAX_BODY_DEFAULT,
    MAX_BODY_WIKI,
    RequestBodyError,
    desktop_error_reply,
    json_reply,
    openapi_extra_for,
    read_json_object_body,
    run_shielded_sync,
)
from .projection import DESKTOP_CAPABILITIES
from .schemas import (
    BillingSettingsRequest,
    BillingSettingsResponse,
    BootstrapResponse,
    BudgetSettingsRequest,
    BudgetSettingsResponse,
    CachePruneResponse,
    CancelRequest,
    ChatRequest,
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
    LocalGitRequest,
    LocalGitResponse,
    LocalInstancesRequest,
    LocalInstancesResponse,
    LocalJavaRequest,
    LocalJavaResponse,
    LocalSourceRequest,
    LocalSourceResponse,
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
    RunDetail,
    SetupRequest,
    SetupResponse,
    UsageSummaryResponse,
    WikiDistillSessionResponse,
    WikiDistillStartRequest,
    WikiDraftDetail,
    WikiDraftListResponse,
    WikiDraftUpdateRequest,
    WikiExportRequest,
    WikiJsonSubmitRequest,
    WikiJsonSubmitResponse,
    WikiSubmitRequest,
    WikiUpdateRequest,
)


async def _dispatch_desktop(
    request: Request,
    method: str,
    path: str,
    *,
    max_body: int = MAX_BODY_DEFAULT,
    enrich_bootstrap: bool = False,
) -> Response:
    denied = request.app.state.desktop_auth.check_request(request)
    if denied is not None:
        return json_reply(denied[0], denied[1])
    body: dict[str, Any] | None = None
    if method == "POST":
        try:
            body = await read_json_object_body(request, max_bytes=max_body, mode="desktop")
        except RequestBodyError as err:
            return json_reply(err.status_code, {"error": err.message})
    try:
        data = await run_shielded_sync(request, request.app.state.application.request, method, path, body)
        if enrich_bootstrap and isinstance(data, dict):
            data = {
                **data,
                "mode": "desktop",
                "auth_state": "authenticated",
                "capabilities": dict(DESKTOP_CAPABILITIES),
            }
        return json_reply(200, data)
    except Exception as exc:
        return desktop_error_reply(exc)


def build_desktop_router() -> APIRouter:
    router = APIRouter(tags=["desktop"])

    @router.get(
        "/api/bootstrap",
        openapi_extra=openapi_extra_for(response_model=BootstrapResponse),
    )
    async def desktop_bootstrap(request: Request) -> Response:
        return await _dispatch_desktop(request, "GET", "/api/bootstrap", enrich_bootstrap=True)

    @router.get(
        "/api/model-settings",
        openapi_extra=openapi_extra_for(response_model=ModelSettingsResponse),
    )
    async def get_model_settings(request: Request) -> Response:
        return await _dispatch_desktop(request, "GET", "/api/model-settings")

    @router.post(
        "/api/model-settings",
        openapi_extra=openapi_extra_for(
            request_model=ModelSettingsSaveRequest,
            response_model=ModelSettingsResponse,
        ),
    )
    async def save_model_settings(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/model-settings")

    @router.post(
        "/api/model-settings/probe",
        openapi_extra=openapi_extra_for(
            request_model=ProviderProbeRequest,
            response_model=ProviderProbeResponse,
        ),
    )
    async def probe_provider(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/model-settings/probe")

    @router.get(
        "/api/budget-settings",
        openapi_extra=openapi_extra_for(response_model=BudgetSettingsResponse),
    )
    async def get_budget_settings(request: Request) -> Response:
        return await _dispatch_desktop(request, "GET", "/api/budget-settings")

    @router.post(
        "/api/budget-settings",
        openapi_extra=openapi_extra_for(
            request_model=BudgetSettingsRequest,
            response_model=BudgetSettingsResponse,
        ),
    )
    async def save_budget_settings(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/budget-settings")

    @router.post(
        "/api/billing-settings",
        openapi_extra=openapi_extra_for(
            request_model=BillingSettingsRequest,
            response_model=BillingSettingsResponse,
        ),
    )
    async def save_billing_settings(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/billing-settings")

    @router.post(
        "/api/billing-settings/fetch-prices",
        openapi_extra=openapi_extra_for(
            request_model=PriceLookupRequest,
            response_model=PriceLookupResponse,
        ),
    )
    async def fetch_billing_prices(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/billing-settings/fetch-prices")

    @router.post(
        "/api/preferences",
        openapi_extra=openapi_extra_for(
            request_model=PreferencesSettings,
            response_model=PreferencesResponse,
        ),
    )
    async def save_preferences(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/preferences")

    @router.get(
        "/api/usage-summary",
        openapi_extra=openapi_extra_for(response_model=UsageSummaryResponse),
    )
    async def get_usage_summary(request: Request) -> Response:
        return await _dispatch_desktop(request, "GET", "/api/usage-summary")

    @router.get(
        "/api/remote-monitor",
        openapi_extra=openapi_extra_for(response_model=RemoteMonitorStatus),
    )
    async def get_remote_monitor(request: Request) -> Response:
        return await _dispatch_desktop(request, "GET", "/api/remote-monitor")

    @router.post(
        "/api/remote-monitor",
        openapi_extra=openapi_extra_for(
            request_model=RemoteMonitorRequest,
            response_model=RemoteMonitorStatus,
        ),
    )
    async def control_remote_monitor(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/remote-monitor")

    @router.post(
        "/api/cache/prune",
        openapi_extra=openapi_extra_for(response_model=CachePruneResponse),
    )
    async def prune_cache(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/cache/prune")

    @router.post(
        "/api/local-source",
        openapi_extra=openapi_extra_for(
            request_model=LocalSourceRequest,
            response_model=LocalSourceResponse,
        ),
    )
    async def register_local_source(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/local-source")

    @router.post(
        "/api/local-java",
        openapi_extra=openapi_extra_for(
            request_model=LocalJavaRequest,
            response_model=LocalJavaResponse,
        ),
    )
    async def register_local_java(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/local-java")

    @router.post(
        "/api/local-git",
        openapi_extra=openapi_extra_for(
            request_model=LocalGitRequest,
            response_model=LocalGitResponse,
        ),
    )
    async def register_local_git(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/local-git")

    @router.post(
        "/api/local-instances",
        openapi_extra=openapi_extra_for(
            request_model=LocalInstancesRequest,
            response_model=LocalInstancesResponse,
        ),
    )
    async def register_local_instances(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/local-instances")

    @router.post(
        "/api/repository",
        openapi_extra=openapi_extra_for(
            request_model=RepositoryInspectRequest,
            response_model=RepositoryInspectResponse,
        ),
    )
    async def inspect_repository(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/repository")

    @router.post(
        "/api/runs",
        openapi_extra=openapi_extra_for(
            request_model=CreateRunRequest,
            response_model=CreateRunResponse,
        ),
    )
    async def create_run(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/runs")

    @router.post(
        "/api/setup",
        openapi_extra=openapi_extra_for(
            request_model=SetupRequest,
            response_model=SetupResponse,
        ),
    )
    async def run_setup(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/setup")

    @router.get(
        "/api/setup/java",
        openapi_extra=openapi_extra_for(response_model=JavaInstallStatus),
    )
    async def get_java_install_status(request: Request) -> Response:
        return await _dispatch_desktop(request, "GET", "/api/setup/java")

    @router.post(
        "/api/setup/java/start",
        openapi_extra=openapi_extra_for(
            request_model=JavaInstallStartRequest,
            response_model=JavaInstallStartResponse,
        ),
    )
    async def start_java_install(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/setup/java/start")

    @router.post(
        "/api/setup/java/cancel",
        openapi_extra=openapi_extra_for(response_model=JavaInstallStatus),
    )
    async def cancel_java_install(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/setup/java/cancel")

    @router.post(
        "/api/setup/java/clear-custom",
        openapi_extra=openapi_extra_for(response_model=SetupResponse),
    )
    async def clear_custom_java(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/setup/java/clear-custom")

    @router.get(
        "/api/setup/git",
        openapi_extra=openapi_extra_for(response_model=GitInstallStatus),
    )
    async def get_git_install_status(request: Request) -> Response:
        return await _dispatch_desktop(request, "GET", "/api/setup/git")

    @router.post(
        "/api/setup/git/start",
        openapi_extra=openapi_extra_for(
            request_model=GitInstallStartRequest,
            response_model=GitInstallStartResponse,
        ),
    )
    async def start_git_install(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/setup/git/start")

    @router.post(
        "/api/setup/git/cancel",
        openapi_extra=openapi_extra_for(response_model=GitInstallStatus),
    )
    async def cancel_git_install(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/setup/git/cancel")

    @router.post(
        "/api/setup/git/clear-custom",
        openapi_extra=openapi_extra_for(response_model=SetupResponse),
    )
    async def clear_custom_git(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/setup/git/clear-custom")

    @router.post(
        "/api/setup/instances/clear-custom",
        openapi_extra=openapi_extra_for(response_model=SetupResponse),
    )
    async def clear_custom_instances(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/setup/instances/clear-custom")

    @router.post(
        "/api/runs/{run_id}/chat",
        openapi_extra=openapi_extra_for(
            request_model=ChatRequest,
            response_model=ChatResponse,
        ),
    )
    async def send_chat(request: Request, run_id: str) -> Response:
        return await _dispatch_desktop(
            request, "POST", f"/api/runs/{run_id}/chat", max_body=MAX_BODY_CHAT
        )

    @router.post(
        "/api/runs/{run_id}/cancel",
        openapi_extra=openapi_extra_for(
            request_model=CancelRequest,
            response_model=RunDetail,
        ),
    )
    async def cancel_run(request: Request, run_id: str) -> Response:
        return await _dispatch_desktop(request, "POST", f"/api/runs/{run_id}/cancel")

    @router.get(
        "/api/github/status",
        openapi_extra=openapi_extra_for(response_model=GitHubStatusResponse),
    )
    async def github_status(request: Request) -> Response:
        return await _dispatch_desktop(request, "GET", "/api/github/status")

    @router.get(
        "/api/github/login",
        openapi_extra=openapi_extra_for(response_model=GitHubLoginResponse),
    )
    async def github_login_status(request: Request) -> Response:
        return await _dispatch_desktop(request, "GET", "/api/github/login")

    @router.post(
        "/api/github/login",
        openapi_extra=openapi_extra_for(response_model=GitHubLoginResponse),
    )
    async def github_start_login(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/github/login")

    @router.post(
        "/api/github/login/cancel",
        openapi_extra=openapi_extra_for(response_model=GitHubLoginResponse),
    )
    async def github_cancel_login(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/github/login/cancel")

    @router.get(
        "/api/wiki/contributions",
        openapi_extra=openapi_extra_for(response_model=WikiDraftListResponse),
    )
    async def list_wiki_drafts(request: Request) -> Response:
        return await _dispatch_desktop(request, "GET", "/api/wiki/contributions")

    @router.post(
        "/api/wiki/export",
        openapi_extra=openapi_extra_for(request_model=WikiExportRequest),
    )
    async def export_wiki_findings(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/wiki/export")

    @router.post(
        "/api/wiki/update",
        openapi_extra=openapi_extra_for(request_model=WikiUpdateRequest),
    )
    async def update_wiki_cache(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/wiki/update")

    @router.get(
        "/api/wiki/contributions/{draft_id}",
        openapi_extra=openapi_extra_for(response_model=WikiDraftDetail),
    )
    async def get_wiki_draft(request: Request, draft_id: str) -> Response:
        return await _dispatch_desktop(request, "GET", f"/api/wiki/contributions/{draft_id}")

    @router.post(
        "/api/wiki/contributions/{draft_id}",
        openapi_extra=openapi_extra_for(
            request_model=WikiDraftUpdateRequest,
            response_model=WikiDraftDetail,
        ),
    )
    async def update_wiki_draft(request: Request, draft_id: str) -> Response:
        return await _dispatch_desktop(
            request, "POST", f"/api/wiki/contributions/{draft_id}", max_body=MAX_BODY_WIKI
        )

    @router.get(
        "/api/wiki/distill",
        openapi_extra=openapi_extra_for(response_model=WikiDistillSessionResponse),
    )
    async def get_latest_wiki_distill(request: Request) -> Response:
        return await _dispatch_desktop(request, "GET", "/api/wiki/distill")

    @router.post(
        "/api/wiki/distill",
        openapi_extra=openapi_extra_for(
            request_model=WikiDistillStartRequest,
            response_model=WikiDistillSessionResponse,
        ),
    )
    async def start_wiki_distill(request: Request) -> Response:
        return await _dispatch_desktop(request, "POST", "/api/wiki/distill")

    @router.get(
        "/api/wiki/distill/{session_id}",
        openapi_extra=openapi_extra_for(response_model=WikiDistillSessionResponse),
    )
    async def get_wiki_distill_session(request: Request, session_id: str) -> Response:
        return await _dispatch_desktop(request, "GET", f"/api/wiki/distill/{session_id}")

    @router.post(
        "/api/wiki/contributions/{draft_id}/submit-json",
        openapi_extra=openapi_extra_for(
            request_model=WikiJsonSubmitRequest,
            response_model=WikiJsonSubmitResponse,
        ),
    )
    async def submit_wiki_draft_json(request: Request, draft_id: str) -> Response:
        return await _dispatch_desktop(
            request, "POST", f"/api/wiki/contributions/{draft_id}/submit-json"
        )

    @router.post(
        "/api/wiki/contributions/{draft_id}/submit",
        openapi_extra=openapi_extra_for(request_model=WikiSubmitRequest),
    )
    async def submit_wiki_draft(request: Request, draft_id: str) -> Response:
        return await _dispatch_desktop(request, "POST", f"/api/wiki/contributions/{draft_id}/submit")

    return router
