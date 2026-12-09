"""Loopback fake OpenAI/Bailian SSE HTTP server for deterministic fault injection."""
from __future__ import annotations

from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any


@dataclass(frozen=True)
class SSEScriptedResponse:
    """One scripted HTTP/SSE response returned for a POST completion request."""

    status: int = 200
    headers: dict[str, str] = field(default_factory=lambda: {"Content-Type": "text/event-stream; charset=utf-8"})
    chunks: tuple[bytes, ...] = ()


def sse_text_chunks(content: str, *, model: str = "deepseek-v4-flash-0731", finish_reason: str = "stop") -> tuple[bytes, ...]:
    """Build valid SSE chunks for a normal assistant text response."""
    first = json.dumps({"id": "cmpl-1", "model": model, "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}]})
    second = json.dumps({"id": "cmpl-1", "model": model, "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}], "usage": {"prompt_tokens": 12, "completion_tokens": 8}})
    return (f"data: {first}\n\n".encode("utf-8"), f"data: {second}\n\ndata: [DONE]\n\n".encode("utf-8"))


def sse_tool_call_chunks(name: str, arguments: str, *, call_id: str = "call_1") -> tuple[bytes, ...]:
    """Build SSE chunks carrying tool call deltas."""
    chunk = json.dumps({"id": "cmpl-tc", "choices": [{"index": 0, "delta": {"role": "assistant", "content": None, "tool_calls": [{"index": 0, "id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}]}, "finish_reason": "tool_calls"}]})
    return (f"data: {chunk}\n\ndata: [DONE]\n\n".encode("utf-8"),)


def json_error_response(status: int, code: str, message: str, *, err_type: str | None = None) -> SSEScriptedResponse:
    """Build a non-200 JSON error payload matching Bailian/OpenAI envelopes."""
    payload: dict[str, Any] = {"error": {"code": code, "message": message}}
    if err_type:
        payload["error"]["type"] = err_type
    body = json.dumps(payload).encode("utf-8")
    return SSEScriptedResponse(status=status, headers={"Content-Type": "application/json"}, chunks=(body,))


class SSEFaultServer:
    """Context-managed ThreadingHTTPServer dequeuing scripted responses and logging requests."""

    def __init__(
        self,
        responses: list[SSEScriptedResponse] | None = None,
        *,
        default_response: SSEScriptedResponse | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._queue: list[SSEScriptedResponse] = list(responses or [])
        self._default_response = default_response
        self.requests: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def enqueue(self, *responses: SSEScriptedResponse) -> None:
        with self._lock:
            self._queue.extend(responses)

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def __enter__(self) -> SSEFaultServer:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                try:
                    parsed = json.loads(raw_body.decode("utf-8")) if raw_body else None
                except Exception:
                    parsed = raw_body.decode("utf-8", errors="replace")
                with parent._lock:
                    parent.requests.append({
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": parsed,
                    })
                    if parent._queue:
                        spec = parent._queue.pop(0)
                    elif parent._default_response is not None:
                        spec = parent._default_response
                    else:
                        spec = SSEScriptedResponse(chunks=sse_text_chunks("OK"))
                self.send_response(spec.status)
                for k, v in spec.headers.items():
                    self.send_header(k, v)
                if spec.status != 200 or "application/json" in spec.headers.get("Content-Type", ""):
                    body_bytes = b"".join(spec.chunks)
                    self.send_header("Content-Length", str(len(body_bytes)))
                    self.end_headers()
                    if body_bytes:
                        self.wfile.write(body_bytes)
                        self.wfile.flush()
                    return
                self.send_header("Connection", "close")
                self.end_headers()
                for chunk in spec.chunks:
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except OSError:
                        break
                self.close_connection = True

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
