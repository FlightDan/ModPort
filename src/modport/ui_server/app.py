"""Unified FastAPI + Uvicorn application factory for desktop and web modes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait as wait_futures
import socket
import threading
import time
from typing import Any, Literal

from fastapi import FastAPI, Request, Response
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute
from pydantic import BaseModel
from pydantic.json_schema import models_json_schema
from starlette.exceptions import HTTPException as StarletteHTTPException
import uvicorn

from ..desktop_i18n import language_scope, request_language, t
from .auth import DesktopAuthGuard, WebAuthState
from .http_utils import json_reply, resolve_schema_model
from .projection import DesktopProjectionProvider, StandaloneProjectionProvider
from .router_common import build_common_router
from .router_desktop import build_desktop_router
from .router_web import build_web_router

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "font-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)


def iter_api_routes(routes: Any) -> list[APIRoute]:
    """Flatten FastAPI APIRoute objects including nested `_IncludedRouter` wrappers."""
    result: list[APIRoute] = []
    for route in routes:
        if isinstance(route, APIRoute):
            result.append(route)
        elif hasattr(route, "original_router") and hasattr(route.original_router, "routes"):
            result.extend(iter_api_routes(route.original_router.routes))
    return result


def _attach_custom_openapi(app: FastAPI) -> None:
    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        models_to_register: list[tuple[type[BaseModel], Literal["validation", "serialization"]]] = []
        seen_models: set[tuple[type[BaseModel], str]] = set()
        route_meta: dict[tuple[str, str], dict[str, Any]] = {}

        for route in iter_api_routes(app.routes):
            if not route.include_in_schema:
                continue
            extra = route.openapi_extra or {}
            req_m = resolve_schema_model(extra.get("x-modport-request-model"))
            res_m = resolve_schema_model(extra.get("x-modport-response-model"))
            sse_m = resolve_schema_model(extra.get("x-modport-sse-model"))
            for m, mode_kind in ((req_m, "validation"), (res_m, "validation"), (sse_m, "validation")):
                if m is not None and (m, mode_kind) not in seen_models:
                    seen_models.add((m, mode_kind))
                    models_to_register.append((m, mode_kind))
            for method in route.methods or ():
                route_meta[(route.path, method.lower())] = {
                    "request": req_m,
                    "response": res_m,
                    "sse": sse_m,
                }

        components = schema.setdefault("components", {})
        comp_schemas = components.setdefault("schemas", {})
        if models_to_register:
            _, top_schema = models_json_schema(
                models_to_register,
                ref_template="#/components/schemas/{model}",
            )
            for name, definition in (top_schema.get("$defs") or {}).items():
                comp_schemas[name] = definition

        for path_str, path_item in (schema.get("paths") or {}).items():
            if not isinstance(path_item, dict):
                continue
            for method, operation in path_item.items():
                if not isinstance(operation, dict):
                    continue
                for internal_key in (
                    "x-modport-request-model",
                    "x-modport-response-model",
                    "x-modport-sse-model",
                ):
                    operation.pop(internal_key, None)
                meta = route_meta.get((path_str, method.lower()))
                if not meta:
                    continue
                if meta["request"] is not None:
                    req_name = meta["request"].__name__
                    operation["requestBody"] = {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": f"#/components/schemas/{req_name}"}
                            }
                        },
                    }
                if meta["response"] is not None:
                    res_name = meta["response"].__name__
                    operation.setdefault("responses", {})["200"] = {
                        "description": "Successful Response",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": f"#/components/schemas/{res_name}"}
                            }
                        },
                    }
                if meta["sse"] is not None:
                    sse_name = meta["sse"].__name__
                    operation.setdefault("responses", {})["200"] = {
                        "description": "Server-Sent Events Stream",
                        "content": {
                            "text/event-stream": {
                                "schema": {"$ref": f"#/components/schemas/{sse_name}"}
                            }
                        },
                    }

        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi  # type: ignore[method-assign]


def create_app(
    *,
    mode: Literal["desktop", "web"],
    application: Any = None,
    store: Any = None,
    token: str | None = None,
    password: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    expected_host: str | None = None,
    sse_poll_interval: float = 0.75,
    sse_keepalive_interval: float = 15.0,
    serve_static: bool | None = None,
    max_workers: int = 16,
) -> FastAPI:
    """Create a FastAPI application physically scoped to either `desktop` or `web` mode."""
    if mode not in ("desktop", "web"):
        raise ValueError(f"Unsupported ui_server mode: {mode!r}")

    app = FastAPI(
        title="ModPort UI Service",
        version="2.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.mode = mode
    app.state.application = application
    app.state.store = store
    app.state.bound_port = None
    app.state.sse_poll_interval = float(sse_poll_interval)
    app.state.sse_keepalive_interval = float(sse_keepalive_interval)
    app.state.executor = ThreadPoolExecutor(max_workers=max(4, int(max_workers)), thread_name_prefix=f"modport-{mode}")
    app.state.in_flight = set()
    app.state.in_flight_lock = threading.Lock()
    app.state.shutdown_event = None
    app.state.loop = None

    def drain_in_flight() -> None:
        while True:
            with app.state.in_flight_lock:
                pending: list[Future[Any]] = list(app.state.in_flight)
            if not pending:
                break
            wait_futures(pending)
        app.state.executor.shutdown(wait=True)

    app.state.drain_in_flight = drain_in_flight

    if mode == "desktop":
        if token is None:
            raise ValueError("desktop mode requires a 32-byte hex token")
        if application is None:
            raise ValueError("desktop mode requires a DesktopApplication instance")
        app.state.desktop_auth = DesktopAuthGuard(token, expected_host=expected_host)
        app.state.web_auth = None
        app.state.provider = DesktopProjectionProvider(application)
    else:
        if password is None:
            raise ValueError("web mode requires a password")
        if store is None:
            raise ValueError("web mode requires a ProgressStore instance")
        app.state.desktop_auth = None
        app.state.web_auth = WebAuthState(password, clock=clock)
        app.state.provider = StandaloneProjectionProvider(store)

    @app.middleware("http")
    async def security_and_locale_middleware(request: Request, call_next: Callable[[Request], Any]) -> Response:
        if mode == "desktop":
            locale = request_language(request.headers.get("accept-language"))
            with language_scope(locale):
                response = await call_next(request)
        else:
            response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Content-Security-Policy", CSP_HEADER)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> Response:
        if mode == "desktop":
            locale = request_language(request.headers.get("accept-language"))
            with language_scope(locale):
                denied = app.state.desktop_auth.check_request(request)
                if denied is not None:
                    return json_reply(denied[0], denied[1])
                if exc.status_code == 405:
                    return json_reply(405, {"error": t("Unsupported application request")})
                return json_reply(exc.status_code, {"error": t("实例或接口不存在。")})

        # Web mode: physically unmounted POST routes return 403 (if cross-site/non-JSON) or 405.
        if request.method == "POST":
            if not app.state.web_auth.check_same_origin_json_post(request):
                return json_reply(403, {"error": "请求来源或格式不正确"})
            return json_reply(405, {"error": "此页面仅支持查看"})
        if request.url.path.startswith("/api/") and not app.state.web_auth.is_authenticated(request):
            return json_reply(401, {"error": "请先登录"})
        if exc.status_code == 405:
            return json_reply(405, {"error": "此页面仅支持查看"})
        return json_reply(exc.status_code, {"error": "页面不存在"})

    # Physically mount only the routers belonging to the selected mode.
    app.include_router(build_common_router())
    if mode == "desktop":
        app.include_router(build_desktop_router())
        if serve_static:
            from .router_web import _serve_static_asset

            @app.get("/", include_in_schema=False)
            async def desktop_dev_index() -> Response:
                resp = _serve_static_asset("index.html")
                if resp is not None:
                    return resp
                return json_reply(404, {"error": t("实例或接口不存在。")})

            @app.get("/{asset_path:path}", include_in_schema=False)
            async def desktop_dev_static(request: Request, asset_path: str) -> Response:
                if asset_path == "api" or asset_path.startswith("api/"):
                    denied = app.state.desktop_auth.check_request(request)
                    if denied is not None:
                        return json_reply(denied[0], denied[1])
                    return json_reply(404, {"error": t("实例或接口不存在。")})
                resp = _serve_static_asset(asset_path)
                if resp is not None:
                    return resp
                return json_reply(404, {"error": t("实例或接口不存在。")})
    else:
        app.include_router(build_web_router(serve_static=True if serve_static is None else serve_static))

    _attach_custom_openapi(app)
    return app


def export_unified_openapi_schema() -> dict[str, Any]:
    """Export the combined desktop + web OpenAPI 3.1 contract for frontend typegen."""
    schema_app = FastAPI(title="ModPort UI Service", version="2.0.0")
    schema_app.include_router(build_common_router())
    schema_app.include_router(build_desktop_router())
    # Include web-only auth endpoints (login/logout/session/evidence/live/tasks/steps) without colliding /api/bootstrap.
    web_router = build_web_router(serve_static=False)
    for route in web_router.routes:
        if isinstance(route, APIRoute) and route.path == "/api/bootstrap":
            continue
        schema_app.router.routes.append(route)
    _attach_custom_openapi(schema_app)
    return schema_app.openapi()


class _EmbeddedUvicornServer(uvicorn.Server):
    """Uvicorn server variant that does not overwrite process signal handlers."""

    def install_signal_handlers(self) -> None:
        return None


class UvicornServerHandle:
    """Synchronous socket-prebound Uvicorn runner compatible with serve_forever/shutdown/server_close."""

    def __init__(
        self,
        app: FastAPI,
        host: str,
        port: int,
        *,
        allow_reuse_address: bool = True,
        install_signals: bool = False,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self.app = app
        self.host = host
        self._install_signals = install_signals
        self._on_close = on_close
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: uvicorn.Server | None = None
        self._started = threading.Event()
        self._finished = threading.Event()
        self._shutdown_requested = False
        self._closed = False
        self._serve_called = False

        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        if allow_reuse_address:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            sock.listen(128)
            sock.setblocking(False)
        except BaseException:
            sock.close()
            raise
        self._sock = sock
        bound = sock.getsockname()
        self.server_address = (bound[0], bound[1])
        self.server_port = int(bound[1])
        self.app.state.bound_port = self.server_port

    def serve_forever(self, poll_interval: float = 0.25) -> None:
        del poll_interval
        with self._lock:
            self._serve_called = True
            if self._shutdown_requested:
                self._started.set()
                self._finished.set()
                return

        config = uvicorn.Config(
            self.app,
            host=self.host,
            port=self.server_port,
            log_level="critical",
            access_log=False,
            timeout_graceful_shutdown=1,
            lifespan="off",
        )
        server_cls = uvicorn.Server if self._install_signals else _EmbeddedUvicornServer
        server = server_cls(config)
        loop = asyncio.new_event_loop()

        async def _run() -> None:
            shutdown_event = asyncio.Event()
            self.app.state.shutdown_event = shutdown_event
            self.app.state.loop = loop
            with self._lock:
                self._loop = loop
                self._server = server
                if self._shutdown_requested:
                    shutdown_event.set()
                    server.should_exit = True
                self._started.set()
            await server.serve(sockets=[self._sock])

        try:
            asyncio.set_event_loop(loop)
            loop.run_until_complete(_run())
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()
            with self._lock:
                self._loop = None
                self._server = None
            self._started.set()
            self._finished.set()

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown_requested = True
            loop = self._loop
            server = self._server
            serve_called = self._serve_called
        if server is not None:
            server.should_exit = True
        if loop is not None and not loop.is_closed():
            ev = getattr(self.app.state, "shutdown_event", None)
            if ev is not None:
                try:
                    loop.call_soon_threadsafe(ev.set)
                except RuntimeError:
                    pass
        if serve_called:
            self._finished.wait(timeout=10.0)

    def server_close(self) -> None:
        self.shutdown()
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self.app.state.drain_in_flight()
        finally:
            try:
                self._sock.close()
            except OSError:
                pass
            if self._on_close is not None:
                self._on_close()

    def __enter__(self) -> "UvicornServerHandle":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.server_close()
