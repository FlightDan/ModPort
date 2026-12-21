"""Shared authenticated routes mounted in both desktop and web modes."""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, Request, Response

from ..desktop_i18n import t
from .http_utils import (
    MAX_BODY_DEFAULT,
    MAX_BODY_WEB_REWORK,
    MAX_RESPONSE_CHAT_ATTACHMENT,
    RequestBodyError,
    desktop_error_reply,
    json_reply,
    openapi_extra_for,
    read_json_object_body,
    run_shielded_sync,
)
from .projection import redact_error_paths
from .schemas import (
    ChatAttachmentResponse,
    InvocationDetailResponse,
    ReworkRequest,
    ReworkResponse,
    RunArtifactResponse,
    RunDetail,
    RunListResponse,
    SseRunSnapshotEvent,
)
from .sse import build_run_sse_response


def _authorize(request: Request, *, is_post: bool = False) -> Response | None:
    mode = request.app.state.mode
    if mode == "desktop":
        denied = request.app.state.desktop_auth.check_request(request)
        if denied is not None:
            return json_reply(denied[0], denied[1])
        return None
    web_auth = request.app.state.web_auth
    if is_post and not web_auth.check_same_origin_json_post(request):
        return json_reply(403, {"error": "请求来源或格式不正确"})
    if not web_auth.is_authenticated(request):
        return json_reply(401, {"error": "请先登录"})
    return None


def _validate_web_rework_body(
    body: dict[str, Any],
) -> tuple[list[str] | None, str | None, bool, str | None, dict[str, Any]] | Response:
    allowed = {
        "target_ticket_ids",
        "instructions",
        "resume_only",
        "operation_id",
        "additional_seconds",
        "additional_tokens",
        "additional_agent_assignments",
        "unlimited_budget",
    }
    if set(body) - allowed:
        return json_reply(400, {"error": "请求包含不支持的参数"})
    targets = body.get("target_ticket_ids")
    instructions = body.get("instructions")
    resume_only = body.get("resume_only", False)
    operation_id = body.get("operation_id")
    additional_seconds = body.get("additional_seconds")
    additional_tokens = body.get("additional_tokens")
    additional_agent_assignments = body.get("additional_agent_assignments")
    unlimited_budget = body.get("unlimited_budget")
    if targets is not None and (
        not isinstance(targets, list)
        or not 1 <= len(targets) <= 16
        or any(not isinstance(item, str) or not item.strip() or len(item) > 256 for item in targets)
    ):
        return json_reply(400, {"error": "返工目标参数格式不正确"})
    if instructions is not None and (not isinstance(instructions, str) or len(instructions) > 8000):
        return json_reply(400, {"error": "返工指令须为不超过 8000 字符的文本"})
    if type(resume_only) is not bool:
        return json_reply(400, {"error": "resume_only 必须为布尔值"})
    if operation_id is not None and (
        not isinstance(operation_id, str) or not operation_id.strip() or len(operation_id) > 160
    ):
        return json_reply(400, {"error": "operation_id 格式不正确"})
    if unlimited_budget is not None and type(unlimited_budget) is not bool:
        return json_reply(400, {"error": "unlimited_budget 必须为布尔值"})
    if additional_seconds is not None and (
        type(additional_seconds) is not int or not 0 <= additional_seconds <= 31_536_000
    ):
        return json_reply(400, {"error": "additional_seconds 参数范围无效"})
    if additional_tokens is not None and (
        type(additional_tokens) is not int or not 0 <= additional_tokens <= 100_000_000_000
    ):
        return json_reply(400, {"error": "additional_tokens 参数范围无效"})
    if additional_agent_assignments is not None and (
        type(additional_agent_assignments) is not int or not 0 <= additional_agent_assignments <= 1_000_000
    ):
        return json_reply(400, {"error": "additional_agent_assignments 参数范围无效"})
    budget_kwargs = {
        "additional_seconds": additional_seconds,
        "additional_tokens": additional_tokens,
        "additional_agent_assignments": additional_agent_assignments,
        "unlimited_budget": unlimited_budget,
    }
    return targets, instructions, resume_only, operation_id, budget_kwargs


def build_common_router() -> APIRouter:
    router = APIRouter(tags=["runs"])

    @router.get(
        "/api/runs",
        openapi_extra=openapi_extra_for(response_model=RunListResponse),
    )
    async def list_runs(request: Request) -> Response:
        denied = _authorize(request)
        if denied is not None:
            return denied
        mode = request.app.state.mode
        provider = request.app.state.provider
        try:
            runs = await run_shielded_sync(request, provider.list_runs)
            return json_reply(200, {"runs": runs})
        except Exception as exc:
            if mode == "desktop":
                return desktop_error_reply(exc)
            return json_reply(503, {"error": "暂时无法读取进度，请稍后重试"})

    @router.get(
        "/api/runs/{run_id}",
        openapi_extra=openapi_extra_for(response_model=RunDetail),
    )
    async def get_run(request: Request, run_id: str) -> Response:
        denied = _authorize(request)
        if denied is not None:
            return denied
        mode = request.app.state.mode
        decoded_id = unquote(run_id)
        try:
            if mode == "desktop":
                data = await run_shielded_sync(
                    request, request.app.state.application.request, "GET", f"/api/runs/{decoded_id}", None
                )
                if isinstance(data, dict):
                    data.setdefault("state", data.get("status"))
                    data.setdefault("run_id", data.get("execution_run_id") or data.get("id"))
            else:
                data = await run_shielded_sync(request, request.app.state.provider.get_run, decoded_id)
            return json_reply(200, data)
        except (KeyError, FileNotFoundError):
            if mode == "desktop":
                return json_reply(404, {"error": t("实例或接口不存在。")})
            return json_reply(404, {"error": "未找到该运行或步骤"})
        except Exception as exc:
            if mode == "desktop":
                return desktop_error_reply(exc)
            return json_reply(503, {"error": "暂时无法读取进度，请稍后重试"})

    @router.get(
        "/api/runs/{run_id}/invocations/{invocation_id}",
        openapi_extra=openapi_extra_for(response_model=InvocationDetailResponse),
    )
    async def get_invocation(request: Request, run_id: str, invocation_id: str) -> Response:
        denied = _authorize(request)
        if denied is not None:
            return denied
        try:
            if request.app.state.mode == "desktop":
                data = await run_shielded_sync(
                    request, request.app.state.application.request, "GET",
                    f"/api/runs/{run_id}/invocations/{invocation_id}", None,
                )
            else:
                data = await run_shielded_sync(
                    request, request.app.state.provider.read_invocation_detail, run_id, invocation_id,
                )
            return json_reply(200, data)
        except (KeyError, FileNotFoundError):
            return json_reply(404, {"error": "未找到该调用记录"})
        except Exception:
            return json_reply(503, {"error": "暂时无法读取调用记录"})

    @router.get(
        "/api/runs/{run_id}/artifact/{filename}",
        openapi_extra=openapi_extra_for(response_model=RunArtifactResponse),
    )
    async def get_run_artifact(request: Request, run_id: str, filename: str) -> Response:
        denied = _authorize(request)
        if denied is not None:
            return denied
        mode = request.app.state.mode
        decoded_id = unquote(run_id)
        decoded_name = unquote(filename)
        try:
            if mode == "desktop":
                data = await run_shielded_sync(
                    request,
                    request.app.state.application.request,
                    "GET",
                    f"/api/runs/{decoded_id}/artifact/{decoded_name}",
                    None,
                )
            else:
                data = await run_shielded_sync(
                    request, request.app.state.provider.read_artifact, decoded_id, decoded_name
                )
            return json_reply(200, data)
        except (KeyError, FileNotFoundError):
            if mode == "desktop":
                return json_reply(404, {"error": t("实例或接口不存在。")})
            return json_reply(404, {"error": "未找到该运行或步骤"})
        except Exception as exc:
            if mode == "desktop":
                return desktop_error_reply(exc)
            return json_reply(503, {"error": "暂时无法读取进度，请稍后重试"})

    @router.get(
        "/api/runs/{run_id}/chat-attachments/{attachment_id}",
        openapi_extra=openapi_extra_for(response_model=ChatAttachmentResponse),
    )
    async def get_chat_attachment(request: Request, run_id: str, attachment_id: str) -> Response:
        denied = _authorize(request)
        if denied is not None:
            return denied
        mode = request.app.state.mode
        decoded_id = unquote(run_id)
        decoded_att = unquote(attachment_id)
        try:
            if mode == "desktop":
                data = await run_shielded_sync(
                    request,
                    request.app.state.application.request,
                    "GET",
                    f"/api/runs/{decoded_id}/chat-attachments/{decoded_att}",
                    None,
                )
            else:
                data = await run_shielded_sync(
                    request,
                    request.app.state.provider.read_chat_attachment,
                    decoded_id,
                    decoded_att,
                )
            return json_reply(200, data, max_response=MAX_RESPONSE_CHAT_ATTACHMENT)
        except (KeyError, FileNotFoundError):
            if mode == "desktop":
                return json_reply(404, {"error": t("实例或接口不存在。")})
            return json_reply(404, {"error": "未找到该图片附件"})
        except Exception as exc:
            if mode == "desktop":
                return desktop_error_reply(exc)
            return json_reply(503, {"error": "暂时无法读取图片附件，请稍后重试"})

    @router.get(
        "/api/runs/{run_id}/events",
        openapi_extra=openapi_extra_for(sse_event_model=SseRunSnapshotEvent),
    )
    async def stream_run_events(request: Request, run_id: str) -> Response:
        denied = _authorize(request)
        if denied is not None:
            return denied
        mode = request.app.state.mode
        decoded_id = unquote(run_id)
        try:
            return await build_run_sse_response(
                request,
                provider=request.app.state.provider,
                run_id=decoded_id,
                poll_interval=request.app.state.sse_poll_interval,
                keepalive_interval=request.app.state.sse_keepalive_interval,
            )
        except (KeyError, FileNotFoundError):
            if mode == "desktop":
                return json_reply(404, {"error": t("实例或接口不存在。")})
            return json_reply(404, {"error": "未找到该运行或步骤"})
        except Exception as exc:
            if mode == "desktop":
                return desktop_error_reply(exc)
            return json_reply(503, {"error": "暂时无法读取进度，请稍后重试"})

    @router.post(
        "/api/runs/{run_id}/rework",
        openapi_extra=openapi_extra_for(request_model=ReworkRequest, response_model=ReworkResponse),
    )
    async def submit_rework(request: Request, run_id: str) -> Response:
        denied = _authorize(request, is_post=True)
        if denied is not None:
            return denied
        mode = request.app.state.mode
        decoded_id = unquote(run_id)
        try:
            body = await read_json_object_body(
                request,
                max_bytes=MAX_BODY_DEFAULT if mode == "desktop" else MAX_BODY_WEB_REWORK,
                mode=mode,
            )
        except RequestBodyError as err:
            return json_reply(err.status_code, {"error": err.message})

        if mode == "desktop":
            try:
                data = await run_shielded_sync(
                    request,
                    request.app.state.application.request,
                    "POST",
                    f"/api/runs/{decoded_id}/rework",
                    body,
                )
                return json_reply(200, data)
            except Exception as exc:
                return desktop_error_reply(exc)

        validated = _validate_web_rework_body(body)
        if isinstance(validated, Response):
            return validated
        targets, instructions, resume_only, operation_id, budget_kwargs = validated
        try:
            data = await run_shielded_sync(
                request,
                request.app.state.provider.submit_rework,
                decoded_id,
                target_ticket_ids=targets,
                instructions=instructions,
                resume_only=resume_only,
                operation_id=operation_id,
                **budget_kwargs,
            )
            return json_reply(200, data)
        except (KeyError, FileNotFoundError):
            return json_reply(404, {"error": "未找到该运行或步骤"})
        except ValueError as error:
            cleaned = redact_error_paths(str(error), limit=300)
            return json_reply(400, {"error": cleaned or "当前状态不允许提交返工"})
        except Exception:
            return json_reply(503, {"error": "暂时无法提交返工或恢复，请稍后重试"})

    return router
