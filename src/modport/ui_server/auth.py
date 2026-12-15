"""Authentication, origin validation, rate limiting, and CSRF guards for ui_server."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
import hashlib
import hmac
from http.cookies import CookieError, SimpleCookie
import re
import secrets
import threading
import time
from typing import Any

from fastapi import Request

from ..desktop_i18n import t

_TEMPORARY_PASSWORD = re.compile(r"MP-[0-9]{4}-[0-9]{4}-[0-9]{4}\Z")
_COPY_FORMAT_CHARACTERS = str.maketrans(
    "",
    "",
    "\u200b\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2066\u2067\u2068\u2069\ufeff",
)
_HEX_TOKEN = re.compile(r"[a-f0-9]{64}\Z")


def copied_temporary_password(value: str) -> str | None:
    """Decode presentation-only clipboard wrappers around a generated MP token."""
    candidate = value.translate(_COPY_FORMAT_CHARACTERS).strip()
    for wrapper in ("```", "`"):
        if (
            candidate.startswith(wrapper)
            and candidate.endswith(wrapper)
            and len(candidate) >= 2 * len(wrapper)
        ):
            candidate = candidate[len(wrapper) : -len(wrapper)].strip()
            break
    return candidate if _TEMPORARY_PASSWORD.fullmatch(candidate) else None


class DesktopAuthGuard:
    """Loopback Host/Origin and constant-time 32-byte hex Bearer verification."""

    def __init__(self, token: str, *, expected_host: str | None = None) -> None:
        if not isinstance(token, str) or not _HEX_TOKEN.fullmatch(token):
            raise ValueError("desktop service requires IPv4 loopback and a random 32-byte token")
        self.token = token
        self._expected_header = ("Bearer " + token).encode("ascii")
        self._expected_host = expected_host

    def _resolve_expected_host(self, request: Request) -> str | None:
        if self._expected_host is not None:
            return self._expected_host
        bound_port = getattr(request.app.state, "bound_port", None)
        if isinstance(bound_port, int) and bound_port > 0:
            return f"127.0.0.1:{bound_port}"
        return None

    def check_request(self, request: Request) -> tuple[int, dict[str, Any]] | None:
        expected_host = self._resolve_expected_host(request)
        host = request.headers.get("host")
        origin = request.headers.get("origin")
        sec_fetch_site = request.headers.get("sec-fetch-site")
        if expected_host is not None:
            if (
                host != expected_host
                or origin not in (None, "http://" + expected_host)
                or sec_fetch_site == "cross-site"
            ):
                return 403, {"error": t("请求来源不正确。")}
        else:
            if sec_fetch_site == "cross-site" or (
                origin is not None and host is not None and origin != f"http://{host}"
            ):
                return 403, {"error": t("请求来源不正确。")}
        supplied = request.headers.get("authorization", "")
        if len(supplied) > 100 or not hmac.compare_digest(
            supplied.encode("utf-8"), self._expected_header
        ):
            return 401, {"error": t("Application authentication required")}
        return None


class WebAuthState:
    """Cookie session store, rate limiter, and CSRF guard for remote web mode."""

    def __init__(self, password: str, *, clock: Callable[[], float] = time.monotonic) -> None:
        if not isinstance(password, str) or not password or len(password.encode("utf-8")) > 4096:
            raise ValueError("web password must contain 1–4096 bytes")
        self.password_hash = hashlib.sha256(password.encode("utf-8")).digest()
        self.temporary_password = bool(_TEMPORARY_PASSWORD.fullmatch(password))
        self.clock = clock
        self.auth_lock = threading.Lock()
        self.sessions: dict[str, float] = {}
        self.failures: dict[str, deque[float]] = {}

    def prune_auth(self) -> None:
        now = self.clock()
        self.sessions = {k: v for k, v in self.sessions.items() if v > now}
        for ip in list(self.failures):
            attempts = self.failures[ip]
            while attempts and attempts[0] <= now - 60:
                attempts.popleft()
            if not attempts:
                del self.failures[ip]

    def password_matches(self, supplied: Any) -> bool:
        if not isinstance(supplied, str):
            return False
        if hmac.compare_digest(hashlib.sha256(supplied.encode("utf-8")).digest(), self.password_hash):
            return True
        if self.temporary_password:
            candidate = copied_temporary_password(supplied)
            if candidate is not None:
                return hmac.compare_digest(
                    hashlib.sha256(candidate.encode("utf-8")).digest(),
                    self.password_hash,
                )
        return False

    @staticmethod
    def extract_session_token(request: Request) -> str:
        raw_cookie = request.headers.get("cookie", "")
        if not raw_cookie:
            return ""
        try:
            cookie = SimpleCookie(raw_cookie)
            return cookie["modport_session"].value if "modport_session" in cookie else ""
        except CookieError:
            return ""

    def is_authenticated(self, request: Request) -> bool:
        token = self.extract_session_token(request)
        with self.auth_lock:
            self.prune_auth()
            return self.sessions.get(token, 0.0) > self.clock()

    @staticmethod
    def check_same_origin_json_post(request: Request) -> bool:
        origin = request.headers.get("origin")
        host = request.headers.get("host", "")
        sec_fetch_site = request.headers.get("sec-fetch-site")
        content_type = request.headers.get("content-type", "").split(";")[0].strip()
        if sec_fetch_site == "cross-site":
            return False
        if origin is not None and origin not in {f"http://{host}", f"https://{host}"}:
            return False
        if content_type != "application/json":
            return False
        return True

    def login(self, request: Request, password: Any) -> tuple[int, dict[str, Any], dict[str, str]]:
        client_ip = request.client.host if request.client and request.client.host else "unknown"
        current_token = self.extract_session_token(request)
        with self.auth_lock:
            self.prune_auth()
            failures = self.failures.get(client_ip, deque())
            if len(failures) >= 5 or len(self.failures) >= 4096:
                return 429, {"error": "尝试过于频繁，请一分钟后重试"}, {"Retry-After": "60"}
            if not self.password_matches(password):
                failures.append(self.clock())
                self.failures[client_ip] = failures
                return 401, {"error": "密码不正确"}, {}
            self.failures.pop(client_ip, None)
            self.sessions.pop(current_token, None)
            if len(self.sessions) >= 1024:
                return 503, {"error": "访问人数过多，请稍后重试"}, {}
            token = secrets.token_urlsafe(32)
            self.sessions[token] = self.clock() + 12 * 3600
            return (
                200,
                {},
                {"Set-Cookie": f"modport_session={token}; Path=/; Max-Age=43200; HttpOnly; SameSite=Strict"},
            )

    def logout(self, request: Request) -> tuple[int, dict[str, Any], dict[str, str]]:
        current_token = self.extract_session_token(request)
        with self.auth_lock:
            self.prune_auth()
            self.sessions.pop(current_token, None)
        return (
            200,
            {},
            {"Set-Cookie": "modport_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"},
        )
