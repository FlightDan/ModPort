"""Shared bounded HTTP streaming and explicit redirect validation over HTTPX."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
import time
from typing import Any
from urllib.parse import urljoin

import httpx

RedirectValidator = Callable[[str, str], bool]


def _remaining(deadline: float | None, fallback: float) -> float:
    if deadline is None:
        return max(0.05, float(fallback))
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise TimeoutError("HTTP transfer deadline expired")
    return rem


class BoundedHTTPStream:
    """Context-managed HTTPX stream exposing ``status``, ``headers``, ``geturl()``, and bounded ``read()``."""

    def __init__(
        self,
        client: httpx.Client,
        stream_cm: Any,
        response: httpx.Response,
        final_url: str,
        *,
        deadline: float | None = None,
    ) -> None:
        self._client = client
        self._stream_cm = stream_cm
        self._response = response
        self._final_url = final_url
        self._deadline = deadline
        self._iter: Iterator[bytes] | None = None
        self._buf = bytearray()
        self._eof = False

    @property
    def status(self) -> int:
        return self._response.status_code

    @property
    def headers(self) -> httpx.Headers:
        return self._response.headers

    def geturl(self) -> str:
        return self._final_url

    def read(self, size: int = -1) -> bytes:
        if self._deadline is not None:
            _remaining(self._deadline, 1.0)
        if self._iter is None:
            self._iter = self._response.iter_bytes(chunk_size=65536)
        while not self._eof and (size < 0 or len(self._buf) < size):
            if self._deadline is not None:
                _remaining(self._deadline, 1.0)
            try:
                chunk = next(self._iter)
            except StopIteration:
                self._eof = True
                break
            except httpx.TimeoutException as exc:
                raise TimeoutError("HTTP stream read timed out") from exc
            if chunk:
                self._buf.extend(chunk)
            if self._deadline is not None:
                _remaining(self._deadline, 1.0)
        if size < 0 or size >= len(self._buf):
            out = bytes(self._buf)
            self._buf.clear()
            return out
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    def close(self) -> None:
        try:
            self._stream_cm.__exit__(None, None, None)
        finally:
            self._client.close()

    def __enter__(self) -> "BoundedHTTPStream":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            self._stream_cm.__exit__(exc_type, exc, tb)
        finally:
            self._client.close()


@contextmanager
def open_bounded_stream(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    content: bytes | None = None,
    timeout: float = 10.0,
    deadline: float | None = None,
    max_redirects: int = 0,
    validate_redirect: RedirectValidator | None = None,
    raise_for_status: bool = True,
    transport: httpx.BaseTransport | None = None,
) -> Iterator[BoundedHTTPStream]:
    """Open an HTTPX stream with explicit hop-by-hop redirect validation and deadline tracking."""
    eff_deadline = deadline if deadline is not None else (time.monotonic() + float(timeout))
    step_timeout = min(10.0, _remaining(eff_deadline, timeout))
    client = httpx.Client(
        follow_redirects=False,
        timeout=httpx.Timeout(step_timeout),
        headers=dict(headers or {}),
        transport=transport,
    )
    current_url = url
    hops = 0
    stream_cm: Any = None
    try:
        while True:
            rem = min(10.0, _remaining(eff_deadline, timeout))
            stream_cm = client.stream(method, current_url, content=content, timeout=httpx.Timeout(rem))
            response = stream_cm.__enter__()
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location") or response.headers.get("uri")
                if not location:
                    if max_redirects == 0 and raise_for_status:
                        stream_cm.__exit__(None, None, None)
                        stream_cm = None
                        raise ValueError("HTTP redirect missing Location header")
                    break
                next_url = urljoin(current_url, location)
                stream_cm.__exit__(None, None, None)
                stream_cm = None
                hops += 1
                if hops > max_redirects:
                    raise httpx.TooManyRedirects(f"HTTP request exceeded redirect limit ({max_redirects})")
                if validate_redirect is not None and not validate_redirect(current_url, next_url):
                    raise httpx.RequestError("HTTP request redirected to an untrusted URL")
                current_url = next_url
                continue
            if raise_for_status and response.status_code >= 400:
                response.read()
                stream_cm.__exit__(None, None, None)
                stream_cm = None
                response.raise_for_status()
            break
    except httpx.TimeoutException as exc:
        if stream_cm is not None:
            stream_cm.__exit__(type(exc), exc, exc.__traceback__)
        client.close()
        raise TimeoutError(str(exc)) from exc
    except BaseException as exc:
        if stream_cm is not None:
            stream_cm.__exit__(type(exc), exc, exc.__traceback__)
        client.close()
        raise

    wrapper = BoundedHTTPStream(client, stream_cm, response, current_url, deadline=eff_deadline)
    try:
        yield wrapper
    finally:
        wrapper.close()


def fetch_bounded_bytes(
    url: str,
    *,
    max_bytes: int,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    timeout: float = 10.0,
    deadline: float | None = None,
    max_redirects: int = 0,
    validate_redirect: RedirectValidator | None = None,
    raise_for_status: bool = True,
    overflow_message: str = "download exceeds size limit",
) -> tuple[bytes, int, httpx.Headers, str]:
    """Read at most ``max_bytes`` from ``url`` within ``timeout``/``deadline``."""
    with open_bounded_stream(
        url,
        method=method,
        headers=headers,
        timeout=timeout,
        deadline=deadline,
        max_redirects=max_redirects,
        validate_redirect=validate_redirect,
        raise_for_status=raise_for_status,
    ) as stream:
        raw = b"" if method.upper() == "HEAD" else stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(overflow_message)
        return raw, stream.status, stream.headers, stream.geturl()
