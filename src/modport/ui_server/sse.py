"""Change-driven Server-Sent Events stream for run snapshots."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
import time
from typing import Any

import anyio
from fastapi import Request
from fastapi.responses import StreamingResponse

from .projection import signature_of_run_detail


def _format_sse_frame(event_name: str, payload: Any) -> bytes:
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    return f"event: {event_name}\ndata: {encoded}\n\n".encode("utf-8")


async def build_run_sse_response(
    request: Request,
    *,
    provider: Any,
    run_id: str,
    poll_interval: float = 0.75,
    keepalive_interval: float = 15.0,
) -> StreamingResponse:
    """Validate run existence eagerly, then stream change-driven `run_snapshot` SSE events."""
    initial = await anyio.to_thread.run_sync(provider.get_run, run_id)
    last_sig = signature_of_run_detail(initial)
    shutdown_event: asyncio.Event | None = getattr(request.app.state, "shutdown_event", None)

    async def event_stream() -> AsyncIterator[bytes]:
        nonlocal last_sig
        yield _format_sse_frame("run_snapshot", initial)
        last_activity = time.monotonic()
        base_step = max(0.02, float(poll_interval))
        keepalive = max(0.05, float(keepalive_interval))
        current: Any = initial
        while True:
            if shutdown_event is not None and shutdown_event.is_set():
                break
            if await request.is_disconnected():
                break
            boot_active = isinstance(current, dict) and (
                str(current.get("status") or "") in {"preparing", "preparing_workspace", "submitting", "launching"}
                or bool((current.get("bootstrap") or {}).get("active"))
            )
            sleep_step = min(base_step, 0.2) if boot_active else base_step
            if shutdown_event is not None:
                try:
                    await asyncio.wait_for(shutdown_event.wait(), timeout=sleep_step)
                    break
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(sleep_step)
            if await request.is_disconnected():
                break
            try:
                current = await anyio.to_thread.run_sync(provider.get_run, run_id)
            except (KeyError, FileNotFoundError):
                break
            except Exception:
                now = time.monotonic()
                if now - last_activity >= keepalive:
                    last_activity = now
                    yield b": keepalive\n\n"
                continue
            sig = signature_of_run_detail(current)
            now = time.monotonic()
            if sig != last_sig:
                last_sig = sig
                last_activity = now
                yield _format_sse_frame("run_snapshot", current)
            elif now - last_activity >= keepalive:
                last_activity = now
                yield b": keepalive\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
