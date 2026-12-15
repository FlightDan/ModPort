"""Web-only routes (cookie auth, bootstrap, read-only diagnostics, static SPA)."""

from __future__ import annotations

from importlib.resources import files
import mimetypes
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, Request, Response

from ..workflow import WORKFLOW_VERSION
from .http_utils import (
    MAX_BODY_WEB_AUTH,
    RequestBodyError,
    json_reply,
    openapi_extra_for,
    read_json_object_body,
    run_shielded_sync,
)
from .projection import WEB_CAPABILITIES
from .schemas import BootstrapResponse, LoginRequest, SessionStatusResponse

_EXTRA_MIME = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def _resolve_ui_static_dir() -> Path | None:
    try:
        candidate = Path(str(files("modport").joinpath("ui_static")))
        if candidate.is_dir():
            return candidate.resolve()
    except Exception:
        pass
    fallback = Path(__file__).resolve().parents[1] / "ui_static"
    if fallback.is_dir():
        return fallback.resolve()
    return None


def _serve_static_asset(rel_path: str) -> Response | None:
    static_root = _resolve_ui_static_dir()
    if static_root is None:
        return None
    clean = rel_path.lstrip("/")
    if not clean:
        clean = "index.html"
    if ".." in clean.split("/") or "\\" in clean or "\x00" in clean:
        return None
    target = static_root / clean
    if target.is_symlink():
        return None
    try:
        resolved = target.resolve(strict=True)
    except (FileNotFoundError, OSError):
        return None
    if not resolved.is_relative_to(static_root) or not resolved.is_file():
        return None
    # Verify no intermediate symlink inside static_root
    cursor = static_root
    for part in resolved.relative_to(static_root).parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return None
    content_type = _EXTRA_MIME.get(resolved.suffix.lower())
    if content_type is None:
        guessed, _ = mimetypes.guess_type(str(resolved))
        content_type = guessed or "application/octet-stream"
    return Response(content=resolved.read_bytes(), status_code=200, media_type=content_type)


def build_web_router(*, serve_static: bool = True) -> APIRouter:
    router = APIRouter(tags=["web"])

    @router.get(
        "/api/bootstrap",
        openapi_extra=openapi_extra_for(response_model=BootstrapResponse),
    )
    async def web_bootstrap(request: Request) -> Response:
        web_auth = request.app.state.web_auth
        authenticated = web_auth.is_authenticated(request)
        if not authenticated:
            return json_reply(
                200,
                {
                    "mode": "web",
                    "auth_state": "login_required",
                    "capabilities": dict(WEB_CAPABILITIES),
                    "app_version": "2.0.0",
                    "workflow_version": WORKFLOW_VERSION,
                    "recent_runs": [],
                    "roles": [],
                },
            )
        try:
            runs = await run_shielded_sync(request, request.app.state.provider.list_runs)
        except Exception:
            return json_reply(503, {"error": "暂时无法读取进度，请稍后重试"})
        return json_reply(
            200,
            {
                "mode": "web",
                "auth_state": "authenticated",
                "capabilities": dict(WEB_CAPABILITIES),
                "app_version": "2.0.0",
                "workflow_version": WORKFLOW_VERSION,
                "recent_runs": runs,
                "roles": [],
            },
        )

    @router.post(
        "/api/login",
        openapi_extra=openapi_extra_for(request_model=LoginRequest),
    )
    async def web_login(request: Request) -> Response:
        web_auth = request.app.state.web_auth
        if not web_auth.check_same_origin_json_post(request):
            return json_reply(403, {"error": "请求来源或格式不正确"})
        try:
            body = await read_json_object_body(request, max_bytes=MAX_BODY_WEB_AUTH, mode="web")
        except RequestBodyError as err:
            return json_reply(err.status_code, {"error": err.message})
        status_code, payload, headers = web_auth.login(request, body.get("password"))
        return json_reply(status_code, payload, headers=headers)

    @router.post("/api/logout")
    async def web_logout(request: Request) -> Response:
        web_auth = request.app.state.web_auth
        if not web_auth.check_same_origin_json_post(request):
            return json_reply(403, {"error": "请求来源或格式不正确"})
        try:
            await read_json_object_body(request, max_bytes=MAX_BODY_WEB_AUTH, mode="web")
        except RequestBodyError as err:
            return json_reply(err.status_code, {"error": err.message})
        status_code, payload, headers = web_auth.logout(request)
        return json_reply(status_code, payload, headers=headers)

    @router.get(
        "/api/session",
        openapi_extra=openapi_extra_for(response_model=SessionStatusResponse),
    )
    async def web_session(request: Request) -> Response:
        if not request.app.state.web_auth.is_authenticated(request):
            return json_reply(401, {"error": "请先登录"})
        return json_reply(200, {"authenticated": True})

    @router.get("/api/runs/{run_id}/evidence")
    async def web_run_evidence(request: Request, run_id: str) -> Response:
        if not request.app.state.web_auth.is_authenticated(request):
            return json_reply(401, {"error": "请先登录"})
        try:
            data = await run_shielded_sync(request, request.app.state.store.get_evidence, unquote(run_id))
            return json_reply(200, data)
        except (KeyError, FileNotFoundError):
            return json_reply(404, {"error": "未找到该运行或步骤"})
        except Exception:
            return json_reply(503, {"error": "暂时无法读取进度，请稍后重试"})

    @router.get("/api/runs/{run_id}/live")
    async def web_run_live(request: Request, run_id: str) -> Response:
        if not request.app.state.web_auth.is_authenticated(request):
            return json_reply(401, {"error": "请先登录"})
        try:
            data = await run_shielded_sync(request, request.app.state.store.get_live_agents, unquote(run_id))
            return json_reply(200, data)
        except (KeyError, FileNotFoundError):
            return json_reply(404, {"error": "未找到该运行或步骤"})
        except Exception:
            return json_reply(503, {"error": "暂时无法读取进度，请稍后重试"})

    @router.get("/api/runs/{run_id}/tasks/{task_id}")
    async def web_run_task(request: Request, run_id: str, task_id: str) -> Response:
        if not request.app.state.web_auth.is_authenticated(request):
            return json_reply(401, {"error": "请先登录"})
        try:
            data = await run_shielded_sync(
                request, request.app.state.store.get_task, unquote(run_id), unquote(task_id)
            )
            return json_reply(200, data)
        except (KeyError, FileNotFoundError):
            return json_reply(404, {"error": "未找到该运行或步骤"})
        except Exception:
            return json_reply(503, {"error": "暂时无法读取进度，请稍后重试"})

    @router.get("/api/runs/{run_id}/steps/{step_id}")
    async def web_run_step(request: Request, run_id: str, step_id: str) -> Response:
        if not request.app.state.web_auth.is_authenticated(request):
            return json_reply(401, {"error": "请先登录"})
        try:
            data = await run_shielded_sync(
                request, request.app.state.store.get_step, unquote(run_id), unquote(step_id)
            )
            return json_reply(200, data)
        except (KeyError, FileNotFoundError):
            return json_reply(404, {"error": "未找到该运行或步骤"})
        except Exception:
            return json_reply(503, {"error": "暂时无法读取进度，请稍后重试"})

    if serve_static:
        @router.get("/", include_in_schema=False)
        async def web_index() -> Response:
            resp = _serve_static_asset("index.html")
            if resp is not None:
                return resp
            return Response(
                content="<!doctype html><html><head><meta charset='utf-8'><title>ModPort</title></head>"
                "<body><div id='root'>ModPort UI assets are not built yet.</div></body></html>",
                status_code=200,
                media_type="text/html; charset=utf-8",
            )

        @router.get("/{asset_path:path}", include_in_schema=False)
        async def web_static_or_not_found(request: Request, asset_path: str) -> Response:
            if asset_path == "api" or asset_path.startswith("api/"):
                if not request.app.state.web_auth.is_authenticated(request):
                    return json_reply(401, {"error": "请先登录"})
                return json_reply(404, {"error": "页面不存在"})
            resp = _serve_static_asset(asset_path)
            if resp is not None:
                return resp
            return json_reply(404, {"error": "页面不存在"})

    return router
