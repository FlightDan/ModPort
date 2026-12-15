"""Authenticated LAN monitor with explicit operator rework/unblock control. Never creates new migration Runs."""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path
import time
from typing import Any

from .ui_server.app import UvicornServerHandle, create_app
from .ui_server.auth import WebAuthState, copied_temporary_password


class WebServer(UvicornServerHandle):
    """Unified FastAPI/Uvicorn web-mode server with full compatibility interface."""

    def __init__(self, address: tuple[str, int], store: Any, password: str, *, clock=time.monotonic) -> None:
        host, port = address
        app = create_app(mode="web", store=store, password=password, clock=clock)
        self.store = store
        self._auth: WebAuthState = app.state.web_auth
        self.password_hash = self._auth.password_hash
        self.temporary_password = self._auth.temporary_password
        self.clock = self._auth.clock
        self.auth_lock = self._auth.auth_lock
        super().__init__(app, host, port, allow_reuse_address=True, install_signals=False)

    @property
    def sessions(self) -> dict[str, float]:
        return self._auth.sessions

    @sessions.setter
    def sessions(self, value: dict[str, float]) -> None:
        self._auth.sessions = value

    @property
    def failures(self) -> dict[str, Any]:
        return self._auth.failures

    @failures.setter
    def failures(self, value: dict[str, Any]) -> None:
        self._auth.failures = value

    def prune_auth(self) -> None:
        self._auth.prune_auth()

    def password_matches(self, supplied: Any) -> bool:
        auth = getattr(self, "_auth", None)
        if auth is not None:
            return auth.password_matches(supplied)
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


def serve(runs_root: str | Path, host: str, port: int, password_file: str | Path) -> int:
    from .web_data import ProgressStore

    if not 0 <= port <= 65535:
        raise ValueError("port must be between 0 and 65535")
    root = Path(runs_root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError("runs root must be an existing directory")
    with Path(password_file).expanduser().open("rb") as stream:
        raw = stream.read(4098)
    if len(raw) > 4096:
        raise ValueError("password file must be at most 4096 bytes")
    password = raw.decode("utf-8").rstrip("\r\n")
    with WebServer((host, port), ProgressStore(root), password) as server:
        print(f"ModPort 网页：http://{host}:{server.server_port} （Ctrl+C 停止）", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.shutdown()
    return 0


__all__ = ["WebServer", "copied_temporary_password", "serve"]
