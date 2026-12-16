"""Shared HTTP helpers, shielded thread dispatch, and OpenAPI schema metadata."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextvars
import json
import socket
import subprocess
from typing import Any

from fastapi import Request, Response
from pydantic import BaseModel

from ..desktop_i18n import t, validation_message

MAX_BODY_DEFAULT = 65536
MAX_BODY_WIKI = 2 * 1024 * 1024
MAX_BODY_CHAT = 20 * 1024 * 1024
MAX_BODY_WEB_AUTH = 8192
MAX_BODY_WEB_REWORK = 32768
MAX_RESPONSE = 4 * 1024 * 1024
MAX_RESPONSE_CHAT_ATTACHMENT = 8 * 1024 * 1024


class RequestBodyError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def json_reply(
    status_code: int,
    data: Any,
    *,
    headers: dict[str, str] | None = None,
    max_response: int = MAX_RESPONSE,
) -> Response:
    payload = (
        data
        if isinstance(data, bytes)
        else json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    )
    if len(payload) > max_response:
        status_code = 503
        payload = json.dumps(
            {"error": t("Application response exceeds its limit")},
            ensure_ascii=False,
        ).encode("utf-8")
    return Response(
        content=payload,
        status_code=status_code,
        media_type="application/json; charset=utf-8",
        headers=headers,
    )


def _reject_non_finite(_value: str) -> Any:
    raise ValueError(t("JSON numbers must be finite"))


async def read_json_object_body(
    request: Request,
    *,
    max_bytes: int = MAX_BODY_DEFAULT,
    mode: str = "desktop",
) -> dict[str, Any]:
    """Read and validate a bounded JSON object request body."""
    transfer_encoding = request.headers.get("transfer-encoding")
    content_type = request.headers.get("content-type", "").split(";")[0].strip()
    if mode == "desktop":
        if transfer_encoding or content_type != "application/json":
            raise RequestBodyError(415, t("请求须使用 JSON。"))
    else:
        if transfer_encoding:
            raise RequestBodyError(400, "请求格式不正确")

    raw_cl = request.headers.get("content-length")
    if raw_cl is not None:
        try:
            declared_len = int(raw_cl)
        except ValueError as exc:
            raise RequestBodyError(413 if mode == "desktop" else 400, t("请求大小不正确。") if mode == "desktop" else "请求格式不正确") from exc
        if declared_len <= 0 or declared_len > max_bytes:
            raise RequestBodyError(413 if mode == "desktop" else 400, t("请求大小不正确。") if mode == "desktop" else "请求格式不正确")

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise RequestBodyError(413 if mode == "desktop" else 400, t("请求大小不正确。") if mode == "desktop" else "请求格式不正确")
        chunks.append(chunk)
    raw = b"".join(chunks)
    if total <= 0:
        raise RequestBodyError(413 if mode == "desktop" else 400, t("请求大小不正确。") if mode == "desktop" else "请求格式不正确")
    if raw_cl is not None and total != int(raw_cl):
        raise RequestBodyError(400, t("Incomplete request body") if mode == "desktop" else "请求格式不正确")

    try:
        parsed = json.loads(raw, parse_constant=_reject_non_finite)
    except ValueError as exc:
        raise RequestBodyError(400, str(exc) if mode == "desktop" else "请求格式不正确") from exc
    if not isinstance(parsed, dict):
        raise RequestBodyError(400, t("请求必须是 JSON 对象。") if mode == "desktop" else "请求格式不正确")
    return parsed


async def run_shielded_sync(request: Request, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Execute synchronous handler logic in a non-cancellable worker pool, preserving ContextVars.

    Accepted mutations finish cleanly even if the HTTP peer disconnects early;
    server shutdown drains all tracked in-flight futures before exit.
    """
    executor = request.app.state.executor
    in_flight = request.app.state.in_flight
    in_flight_lock = request.app.state.in_flight_lock
    ctx = contextvars.copy_context()

    future = executor.submit(ctx.run, fn, *args, **kwargs)
    with in_flight_lock:
        in_flight.add(future)

    def _cleanup(done: Any) -> None:
        with in_flight_lock:
            in_flight.discard(done)

    future.add_done_callback(_cleanup)
    wrapped = asyncio.wrap_future(future)
    shutdown_event = getattr(request.app.state, "shutdown_event", None)
    if shutdown_event is None:
        return await asyncio.shield(wrapped)
    wait_shutdown = asyncio.create_task(shutdown_event.wait())
    shielded = asyncio.shield(wrapped)
    try:
        done, _ = await asyncio.wait(
            {shielded, wait_shutdown},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if wait_shutdown in done and not future.done():
            wrapped.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            shielded.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            raise ConnectionResetError("server shutting down; accepted request continues draining")
        return await shielded
    finally:
        if not wait_shutdown.done():
            wait_shutdown.cancel()


def desktop_error_reply(error: BaseException) -> Response:
    if isinstance(error, RequestBodyError):
        return json_reply(error.status_code, {"error": error.message})
    if isinstance(error, (KeyError, FileNotFoundError)):
        return json_reply(404, {"error": t("实例或接口不存在。")})
    if isinstance(error, (ValueError, TypeError)):
        return json_reply(400, {"error": validation_message(error)})
    if isinstance(error, (OSError, RuntimeError, subprocess.TimeoutExpired, socket.timeout)):
        return json_reply(503, {"error": str(error)})
    return json_reply(503, {"error": t("本机服务无法完成此请求，请查看实例诊断。")})


_SCHEMA_MODEL_REGISTRY: dict[str, type[BaseModel]] = {}


def resolve_schema_model(name: str | None) -> type[BaseModel] | None:
    if not isinstance(name, str):
        return None
    return _SCHEMA_MODEL_REGISTRY.get(name)


def openapi_extra_for(
    *,
    request_model: type[BaseModel] | None = None,
    response_model: type[BaseModel] | None = None,
    sse_event_model: type[BaseModel] | None = None,
) -> dict[str, Any]:
    """Attach JSON-safe Pydantic model names for deterministic OpenAPI schema generation."""
    meta: dict[str, Any] = {}
    if request_model is not None:
        _SCHEMA_MODEL_REGISTRY[request_model.__name__] = request_model
        meta["x-modport-request-model"] = request_model.__name__
    if response_model is not None:
        _SCHEMA_MODEL_REGISTRY[response_model.__name__] = response_model
        meta["x-modport-response-model"] = response_model.__name__
    if sse_event_model is not None:
        _SCHEMA_MODEL_REGISTRY[sse_event_model.__name__] = sse_event_model
        meta["x-modport-sse-model"] = sse_event_model.__name__
    return meta
