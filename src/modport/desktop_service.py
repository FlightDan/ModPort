"""Authenticated loopback API for the native ModPort renderer."""
from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import html
from http import HTTPStatus
import http.client
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from typing import Any
from urllib.parse import quote, urlsplit
import uuid
import zipfile

import click
import httpx

from .http_transport import fetch_bounded_bytes

from .desktop_i18n import (t, stage_label, language_scope, request_language, current_language,
                           owned_display, validation_message, localize_run_display,
                           git_reason_display, warning_display)
from .desktop_driver import PersistentSupervisor
from .desktop_model_settings import ModelSettingsStore
from .desktop_local_source import inspect_local_source, prepare_local_workspace, validate_new_workspace_branch, workspace_destination
from .desktop_state import DesktopState, INSTANCE_ID, read_json, publish_snapshot_safely
from .execution_budget import unlimited_budget_from_env
from .platform_files import FileLock
from .model_policy import validate_model_config, resolve_model_selection, resolve_role_selection, ROLE_STAGES
from .models import Budget, MigrationRequest
from .workflow import WORKFLOW_VERSION, AGENT_STAGES, REVIEW_STAGES
from .user_paths import configured_path

MAX_BODY = 65536
MAX_RESPONSE = 4 * 1024 * 1024


def repository_address(value):
    if not isinstance(value, str) or len(value) > 500 or any(ord(c) < 32 for c in value):
        raise ValueError(t('请提供有效的 GitHub 或 Gitee HTTPS 仓库地址。'))
    parsed = urlsplit(value.strip())
    if parsed.scheme != 'https' or parsed.hostname not in {'github.com', 'gitee.com'} or parsed.username or parsed.password or parsed.port is not None or parsed.query or parsed.fragment:
        raise ValueError(t('仅支持不含凭据、端口或参数的 GitHub / Gitee HTTPS 仓库地址。'))
    match = re.fullmatch(r'/([A-Za-z0-9][A-Za-z0-9_.-]{0,99})/([A-Za-z0-9][A-Za-z0-9_.-]{0,99})/?', parsed.path)
    if not match:
        raise ValueError(t('仓库地址应为 https://github.com/owner/repository 或 Gitee 同类地址。'))
    owner, name = match.groups()
    name = name[:-4] if name.endswith('.git') else name
    if owner in {'.', '..'} or name in {'', '.', '..'}:
        raise ValueError(t('仓库路径不正确。'))
    return parsed.hostname, owner, name


def revision_name(value):
    if value is None or value == '':
        return None
    if not isinstance(value, str) or len(value) > 200 or value.startswith('-') or any(c.isspace() or ord(c) < 32 for c in value) or any(part in value for part in ('..', '@{', '\\')):
        raise ValueError(t('分支或标签名称不正确。'))
    if any(c in value for c in '~^:?*['):
        raise ValueError(t('请提供分支或标签名称，不使用 Git 版本表达式。'))
    return value


def _read_remote(url, *, timeout=8, limit=512 * 1024):
    try:
        raw, status, _, _ = fetch_bounded_bytes(
            url,
            max_bytes=limit,
            headers={'User-Agent': 'ModPort-Desktop', 'Accept': 'text/plain'},
            timeout=timeout,
            max_redirects=0,
            raise_for_status=False,
            overflow_message=t('Repository metadata file exceeds the read limit'),
        )
    except httpx.TooManyRedirects as exc:
        raise ValueError(t('Repository metadata redirects are not followed')) from exc
    if status == 404:
        return ''
    if 300 <= status < 400:
        raise ValueError(t('Repository metadata redirects are not followed'))
    if status >= 400:
        raise httpx.HTTPStatusError(f'HTTP {status}', request=httpx.Request('GET', url), response=httpx.Response(status))
    return raw.decode('utf-8', errors='replace')


def detect_versions(documents):
    """Read literals only. Gradle, wrappers and repository scripts never run."""
    text = '\n'.join(documents.values())
    values = {}
    for key, value in re.findall(r'^\s*([A-Za-z_][\w.-]*)\s*[=:]\s*["\']?([^\s"\'\r\n]+)', text, re.MULTILINE):
        if re.fullmatch(r'[0-9][0-9A-Za-z_.+-]*', value):
            values.setdefault(key.lower(), value)
    result = {}
    identifiers = re.findall(r'^\s*mod_id\s*[=:]\s*["\']?([a-z][a-z0-9_]{0,63})["\']?\s*(?:#.*)?$', text, re.MULTILINE)
    if not identifiers:
        identifiers = re.findall(r'^\s*modId\s*=\s*["\']([a-z][a-z0-9_]{0,63})["\']', text, re.MULTILINE)
    if identifiers:
        result['mod_id'] = identifiers[0]
    minecraft = next((values[key] for key in ['minecraft_version', 'minecraftversion', 'mc_version'] if key in values), None)
    neo = next((values[key] for key in ['neo_version', 'neoforge_version'] if key in values), None)
    forge = values.get('forge_version')
    fabric = values.get('fabric_loader_version') or values.get('loader_version')
    quilt = values.get('quilt_loader_version')
    direct = re.search(r'net\.minecraftforge:forge:([0-9.]+)-([0-9.]+)', text)
    if direct:
        minecraft = minecraft or direct.group(1)
        forge = forge or direct.group(2)

    raw_fabric = documents.get('src/main/resources/fabric.mod.json', '')
    if raw_fabric:
        try:
            fdoc = json.loads(raw_fabric)
        except ValueError:
            fdoc = None
        if isinstance(fdoc, dict):
            fid = fdoc.get('id')
            if isinstance(fid, str) and re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', fid) and 'mod_id' not in result:
                result['mod_id'] = fid
            fdeps = fdoc.get('depends') if isinstance(fdoc.get('depends'), dict) else {}
            raw_mc = fdeps.get('minecraft')
            if isinstance(raw_mc, str):
                m_mc = re.search(r'([0-9]+\.[0-9]+(?:\.[0-9]+)?)', raw_mc)
                if m_mc:
                    minecraft = minecraft or m_mc.group(1)
            raw_fl = fdeps.get('fabricloader')
            if isinstance(raw_fl, str):
                m_fl = re.search(r'([0-9]+\.[0-9]+(?:\.[0-9A-Za-z._-]+)?)', raw_fl)
                if m_fl:
                    fabric = fabric or m_fl.group(1)

    if minecraft:
        result['source_minecraft'] = minecraft
    if neo or 'net.neoforged' in text:
        result['source_loader'] = 'neoforge'
        if neo:
            result['source_loader_version'] = neo
    elif forge or 'net.minecraftforge' in text:
        result['source_loader'] = 'forge'
        if forge:
            result['source_loader_version'] = forge
    elif raw_fabric or 'fabric-loom' in text or 'net.fabricmc' in text or values.get('fabric_loader_version'):
        result['source_loader'] = 'fabric'
        if fabric:
            result['source_loader_version'] = fabric
    elif documents.get('src/main/resources/quilt.mod.json') or 'org.quiltmc' in text or quilt:
        result['source_loader'] = 'quilt'
        if quilt:
            result['source_loader_version'] = quilt
    return result


def inspect_repository(repository, revision=None, *, cwd, reader=_read_remote):
    from .platform_runtime import capture_process
    host, owner, name = repository_address(repository)
    revision = revision_name(revision)
    remote = f'https://{host}/{owner}/{name}.git'
    environment = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull}
    observed = capture_process(['git', '-c', 'http.followRedirects=false', 'ls-remote', '--symref', remote],
                               cwd=cwd, timeout=30, environment=environment, max_output_bytes=1024 * 1024)
    if observed.timed_out or observed.drain_incomplete or observed.returncode != 0:
        raise ValueError(t('无法读取远程仓库：{detail}', detail=observed.stderr.decode('utf-8', errors='replace')[-1500:]))
    if observed.stdout_truncated:
        raise ValueError(t('仓库引用列表超出读取上限，请指定较小的仓库或手动填写版本。'))
    raw = observed.stdout.decode('utf-8', errors='replace')
    branches, tags = [], []
    default = None
    warnings = []
    for line in raw.splitlines():
        if line.startswith('ref: refs/heads/') and line.endswith('\tHEAD'):
            default = line.split('\t')[0].removeprefix('ref: refs/heads/')
        elif '\trefs/heads/' in line:
            branches.append(line.split('\trefs/heads/', 1)[1])
        elif '\trefs/tags/' in line and not line.endswith('^{}'):
            tags.append(line.split('\trefs/tags/', 1)[1])
    if not default:
        warnings.append('未读到仓库默认分支，请明确选择分支或标签。')
    if len(branches) > 1000 or len(tags) > 1000:
        warnings.append('分支或标签较多，仅展示前 1000 项；仍可直接输入名称。')
    selected = revision or default
    detected = {}
    if selected:
        ref = quote(selected, safe='')
        paths = [
            'gradle.properties', 'build.gradle', 'build.gradle.kts', 'gradle/libs.versions.toml',
            'src/main/resources/META-INF/mods.toml', 'src/main/resources/META-INF/neoforge.mods.toml',
            'src/main/resources/fabric.mod.json', 'src/main/resources/quilt.mod.json',
        ]
        prefix = f'https://raw.githubusercontent.com/{owner}/{name}/{ref}/' if host == 'github.com' else f'https://gitee.com/{owner}/{name}/raw/{ref}/'
        def read(path):
            try:
                return path, reader(prefix + path)
            except (OSError, ValueError) as error:
                return path, ''
        with ThreadPoolExecutor(max_workers=4) as pool:
            documents = dict(pool.map(read, paths))
        detected = detect_versions(documents)
        if not documents.get('gradle.properties') and not documents.get('build.gradle') and not documents.get('build.gradle.kts'):
            warnings.append('未读取到构建版本声明。仓库可能需要认证，或使用其他目录结构；请手动确认版本。')
    if not detected.get('source_minecraft'):
        warnings.append('未能可靠识别源 Minecraft 版本，请手动填写。')
    return {'branches': sorted(set(branches))[:1000], 'tags': sorted(set(tags))[:1000], 'default_revision': default,
            'detected': detected, 'warnings': warnings}


def _generate_temporary_password() -> str:
    return f"MP-{secrets.randbelow(10000):04d}-{secrets.randbelow(10000):04d}-{secrets.randbelow(10000):04d}"


_PROBE_ERROR_MAX_CHARS = 512
_PROBE_REDACTED_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{10,}|cpa-local-[A-Za-z0-9_-]{10,}|oc_sk_[A-Za-z0-9_-]{10,})"
)
_PROBE_URL_CRED_RE = re.compile(r"(?i)(https?://)[^\s/@]+:[^\s/@]+@")
_PROBE_HTML_TITLE_RE = re.compile(r"(?is)<title\b[^>]*>(.*?)</title>")
_PROBE_HTML_H1_RE = re.compile(r"(?is)<h1\b[^>]*>(.*?)</h1>")
_PROBE_HTML_TAG_RE = re.compile(r"(?s)<[^>]+>")
_PROBE_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _sanitize_probe_text(
    text: str,
    *,
    api_key: str | None = None,
    max_chars: int = _PROBE_ERROR_MAX_CHARS,
) -> str:
    cleaned = "".join(
        " " if ch in "\r\n\t" else ("" if ord(ch) < 32 or ord(ch) == 127 else ch)
        for ch in str(text or "")
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if isinstance(api_key, str):
        secret = api_key.strip()
        if len(secret) >= 4:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = _PROBE_URL_CRED_RE.sub(r"\1[REDACTED]@", cleaned)
    cleaned = _PROBE_REDACTED_TOKEN_RE.sub("[REDACTED]", cleaned)
    if max_chars > 1 and len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned


def _format_probe_msg_and_code(
    msg: str | None,
    code: str | None,
    *,
    status: int | None = None,
) -> str | None:
    clean_msg = msg.strip() if isinstance(msg, str) and msg.strip() else None
    clean_code = code.strip() if isinstance(code, str) and code.strip() else None
    if clean_code is not None and (
        clean_code.casefold() in {"error", "err", "failed", "failure"}
        or (status is not None and clean_code == str(status))
    ):
        clean_code = None
    if clean_msg and clean_code:
        norm_code = _PROBE_ALNUM_RE.sub("", clean_code.casefold())
        norm_msg = _PROBE_ALNUM_RE.sub("", clean_msg.casefold())
        if norm_code and norm_code in norm_msg:
            return clean_msg
        return f"{clean_msg} ({clean_code})"
    return clean_msg or clean_code


def _extract_probe_json_error(
    doc: Any,
    *,
    status: int | None = None,
    _depth: int = 0,
) -> str | None:
    if _depth > 4:
        return None
    if isinstance(doc, str):
        return doc.strip() or None
    if isinstance(doc, list):
        for item in doc[:4]:
            extracted = _extract_probe_json_error(item, status=status, _depth=_depth + 1)
            if extracted:
                return extracted
        return None
    if not isinstance(doc, Mapping):
        return None

    err = doc.get("error")
    if isinstance(err, Mapping):
        msg = next(
            (
                v.strip()
                for key in ("message", "msg", "detail", "error_description", "reason", "title")
                if isinstance((v := err.get(key)), str) and v.strip()
            ),
            None,
        )
        if msg is None:
            for key in ("detail", "error"):
                if isinstance(err.get(key), (Mapping, list, str)):
                    msg = _extract_probe_json_error(err[key], status=status, _depth=_depth + 1)
                    if msg:
                        break
        raw_code = err.get("code")
        code = raw_code.strip() if isinstance(raw_code, str) and raw_code.strip() else None
        if code is None:
            raw_type = err.get("type") if isinstance(err.get("type"), str) else err.get("status")
            if isinstance(raw_type, str) and raw_type.strip():
                cand = raw_type.strip()
                if msg is None or cand.casefold() not in {"error", "invalid_request_error"}:
                    code = cand
        formatted = _format_probe_msg_and_code(msg, code, status=status)
        if formatted:
            return formatted
    elif isinstance(err, str) and err.strip():
        desc = next(
            (
                v.strip()
                for key in ("error_description", "message", "msg", "detail")
                if isinstance((v := doc.get(key)), str) and v.strip()
            ),
            None,
        )
        return _format_probe_msg_and_code(desc, err, status=status) if desc else err.strip()
    elif isinstance(err, list):
        nested = _extract_probe_json_error(err, status=status, _depth=_depth + 1)
        if nested:
            return nested

    for key in ("detail", "errors"):
        if key in doc and doc[key] is not None:
            nested = _extract_probe_json_error(doc[key], status=status, _depth=_depth + 1)
            if nested:
                return nested

    msg = next(
        (
            v.strip()
            for key in ("message", "msg", "error_description", "reason", "title")
            if isinstance((v := doc.get(key)), str) and v.strip()
        ),
        None,
    )
    raw_code = doc.get("code")
    code = raw_code.strip() if isinstance(raw_code, str) and raw_code.strip() else None
    if code is None and msg is None:
        raw_type = doc.get("type") if isinstance(doc.get("type"), str) else doc.get("status")
        if isinstance(raw_type, str) and raw_type.strip():
            code = raw_type.strip()
    return _format_probe_msg_and_code(msg, code, status=status)


def _extract_probe_error_body(
    raw: bytes,
    headers: Mapping[str, str] | None,
    *,
    status: int,
) -> str | None:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    ctype = ""
    if headers is not None:
        for key, value in headers.items():
            if str(key).casefold() == "content-type":
                ctype = str(value or "").casefold()
                break
    if "json" in ctype or text[0] in "{[":
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
        if doc is not None:
            extracted = _extract_probe_json_error(doc, status=status)
            if extracted:
                return extracted
            if isinstance(doc, (dict, list)) and doc:
                return json.dumps(doc, ensure_ascii=False, separators=(", ", ": "))
            return None
    head = text[:64].lstrip().casefold()
    if "html" in ctype or head.startswith(("<!doctype html", "<html", "<head", "<body")):
        for pattern in (_PROBE_HTML_TITLE_RE, _PROBE_HTML_H1_RE):
            match = pattern.search(text)
            if match:
                candidate = html.unescape(_PROBE_HTML_TAG_RE.sub(" ", match.group(1)))
                candidate = re.sub(r"\s+", " ", candidate).strip()
                if candidate:
                    return candidate
        return None
    return text


def _format_probe_http_error(
    status: int,
    raw: bytes,
    headers: Mapping[str, str] | None = None,
    *,
    api_key: str | None = None,
) -> str:
    extracted = _extract_probe_error_body(raw, headers, status=status)
    if extracted:
        cleaned = _sanitize_probe_text(extracted, api_key=api_key)
        cleaned = re.sub(
            rf"^(?:HTTP\s+)?{status}(?:\s*[:\-]\s*|\s+|$)",
            "",
            cleaned,
            count=1,
            flags=re.IGNORECASE,
        ).strip()
        if cleaned:
            return f"HTTP {status}: {cleaned}"
    try:
        phrase = HTTPStatus(status).phrase
    except ValueError:
        phrase = ""
    return f"HTTP {status} {phrase}" if phrase else f"HTTP {status}"


def _probe_provider_endpoint(*, base_url: str, api_type: str, api_key: str | None) -> dict[str, Any]:
    """Explicit user-initiated connectivity & /models probe. Never called on save."""
    endpoint = str(base_url or "").strip().rstrip("/")
    try:
        parsed = urlsplit(endpoint)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(t("Provider URL must be HTTP(S) without credentials, query or fragment")) from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(ch.isspace() for ch in endpoint)
    ):
        raise ValueError(t("Provider URL must be HTTP(S) without credentials, query or fragment"))
    url = endpoint + "/models"
    headers = {"User-Agent": "ModPort-Desktop", "Accept": "application/json"}
    if api_key:
        if api_type == "anthropic":
            headers["x-api-key"] = api_key
            headers["anthropic-version"] = "2023-06-01"
        else:
            headers["Authorization"] = f"Bearer {api_key}"
    started = time.monotonic()
    try:
        raw, status, resp_headers, _ = fetch_bounded_bytes(
            url,
            max_bytes=4 * 1024 * 1024,
            headers=headers,
            timeout=8.0,
            max_redirects=0,
            raise_for_status=False,
            overflow_message=t("模型列表响应超出读取上限"),
        )
    except httpx.TooManyRedirects:
        return {"ok": False, "status": 302, "latency_ms": int((time.monotonic() - started) * 1000), "models": [], "detail": t("不允许重定向到其他地址")}
    except (OSError, httpx.HTTPError, ValueError) as exc:
        err_text = _sanitize_probe_text(str(exc) or type(exc).__name__, api_key=api_key)
        return {"ok": False, "status": 0, "latency_ms": int((time.monotonic() - started) * 1000), "models": [], "detail": err_text}
    latency_ms = int((time.monotonic() - started) * 1000)
    models: list[str] = []
    if 200 <= status < 300:
        try:
            doc = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            doc = None
        if isinstance(doc, dict) and doc.get("error") and not doc.get("data") and not doc.get("models"):
            return {
                "ok": False,
                "status": status,
                "latency_ms": latency_ms,
                "models": [],
                "detail": _format_probe_http_error(status, raw, resp_headers, api_key=api_key),
            }
        items = (
            doc.get("data")
            if isinstance(doc, dict) and isinstance(doc.get("data"), list)
            else (
                doc.get("models")
                if isinstance(doc, dict) and isinstance(doc.get("models"), list)
                else (doc if isinstance(doc, list) else [])
            )
        )
        if isinstance(items, list):
            for item in items[:4096]:
                if isinstance(item, dict):
                    raw_id = item.get("id")
                    mid = raw_id if isinstance(raw_id, str) else item.get("name")
                elif isinstance(item, str):
                    mid = item
                else:
                    mid = None
                if isinstance(mid, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", mid.strip()):
                    models.append(mid.strip())
        return {"ok": True, "status": status, "latency_ms": latency_ms, "models": sorted(set(models))[:2000], "detail": t("连接成功")}
    return {
        "ok": False,
        "status": status,
        "latency_ms": latency_ms,
        "models": [],
        "detail": _format_probe_http_error(status, raw, resp_headers, api_key=api_key),
    }


class RemoteMonitorController:
    """Optional embedded modport.web server sharing the desktop instances directory.

    Physically isolates model credentials and run creation behind WebServer's
    authenticated view + rework routes.
    """

    def __init__(self, instances_root: Path) -> None:
        self._instances_root = instances_root
        self._lock = threading.Lock()
        self._server = None
        self._thread: threading.Thread | None = None
        self._host = "127.0.0.1"
        self._port = 8740
        self._token: str | None = None

    def set_instances_root(self, instances_root: Path) -> None:
        with self._lock:
            self._instances_root = instances_root
            if self._server is not None:
                store = getattr(self._server, "store", None)
                if store is not None and hasattr(store, "root"):
                    store.root = instances_root

    def status(self) -> dict[str, Any]:
        with self._lock:
            enabled = self._server is not None
            port = self._server.server_port if enabled else self._port
            return {
                "enabled": enabled,
                "host": self._host,
                "port": port,
                "url": f"http://{self._host}:{port}" if enabled else None,
                "token": self._token,
            }

    def start(self, *, host: str = "127.0.0.1", port: int = 8740, regenerate_token: bool = False) -> dict[str, Any]:
        from .web import WebServer
        from .web_data import ProgressStore

        clean_host = str(host or "127.0.0.1").strip()
        if not re.fullmatch(r"[A-Za-z0-9.:_-]{1,128}", clean_host):
            raise ValueError(t("监听地址格式不正确。"))
        if type(port) is not int or not (0 <= port <= 65535):
            raise ValueError(t("端口须为 0–65535 的整数。"))
        with self._lock:
            if self._server is not None:
                if not regenerate_token and self._host == clean_host and (port == 0 or self._server.server_port == port):
                    return {
                        "enabled": True,
                        "host": self._host,
                        "port": self._server.server_port,
                        "url": f"http://{self._host}:{self._server.server_port}",
                        "token": self._token,
                    }
                self._stop_locked()
            self._instances_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            token = _generate_temporary_password() if (regenerate_token or not self._token) else self._token
            server = WebServer((clean_host, port), ProgressStore(self._instances_root), token)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.25}, name="desktop-remote-monitor", daemon=True)
            thread.start()
            self._server = server
            self._thread = thread
            self._host = clean_host
            self._port = server.server_port
            self._token = token
            return {
                "enabled": True,
                "host": self._host,
                "port": self._port,
                "url": f"http://{self._host}:{self._port}",
                "token": self._token,
            }

    def regenerate_token(self) -> dict[str, Any]:
        with self._lock:
            running = self._server is not None
            host, port = self._host, self._port
            if not running:
                self._token = _generate_temporary_password()
                return {"enabled": False, "host": host, "port": port, "url": None, "token": self._token}
        return self.start(host=host, port=port, regenerate_token=True)

    def _stop_locked(self) -> None:
        if self._server is not None:
            srv, th = self._server, self._thread
            self._server = None
            self._thread = None
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
            if th is not None:
                th.join(timeout=2.0)

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_locked()
            return {"enabled": False, "host": self._host, "port": self._port, "url": None, "token": self._token}


class JavaInstallController:
    """Thread-safe background controller for cancellable, progress-reporting JDK 21 installation."""

    def __init__(self, data_root: Path) -> None:
        self._data_root = Path(data_root)
        self._lock = threading.Lock()
        self._generation = 0
        self._thread: threading.Thread | None = None
        self._cancel_event: threading.Event | None = None
        self._active_stream_closer: Any = None
        self._state: dict[str, Any] = self._idle_state()

    @staticmethod
    def _idle_state() -> dict[str, Any]:
        return {
            "active": False,
            "state": "idle",
            "stage": "idle",
            "scope": None,
            "mirror_preference": "auto",
            "mirror_id": None,
            "source_host": None,
            "fallback_used": False,
            "attempt": 0,
            "total_attempts": 0,
            "downloaded_bytes": 0,
            "total_bytes": None,
            "percent": None,
            "speed_bps": None,
            "eta_seconds": None,
            "elapsed_seconds": 0.0,
            "extracted_entries": 0,
            "total_entries": None,
            "stalled": False,
            "message": None,
            "error": None,
            "error_stage": None,
            "started_at": None,
            "updated_at": None,
            "finished_at": None,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._state)
        started_at = snap.get("started_at")
        finished_at = snap.get("finished_at")
        if started_at is not None:
            end_ts = finished_at if finished_at is not None else time.time()
            snap["elapsed_seconds"] = round(max(0.0, float(end_ts) - float(started_at)), 1)
        return snap

    def _set_active_stream_closer(self, gen: int, closer: Any) -> None:
        with self._lock:
            if self._generation == gen:
                self._active_stream_closer = closer

    def _close_active_stream(self, closer: Any) -> None:
        if callable(closer):
            try:
                closer()
            except Exception:
                pass

    def cancel(self) -> dict[str, Any]:
        closer = None
        with self._lock:
            if not self._state.get("active"):
                return self.status()
            if self._cancel_event is not None:
                self._cancel_event.set()
            closer = self._active_stream_closer
            if self._state.get("state") == "running":
                self._state["state"] = "cancelling"
                self._state["updated_at"] = time.time()
        self._close_active_stream(closer)
        return self.status()

    def shutdown(self, timeout: float = 2.5) -> None:
        closer = None
        worker: threading.Thread | None = None
        with self._lock:
            if self._cancel_event is not None:
                self._cancel_event.set()
            closer = self._active_stream_closer
            worker = self._thread
        self._close_active_stream(closer)
        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)

    def reset_for_manual_selection(self) -> None:
        closer = None
        with self._lock:
            if self._cancel_event is not None:
                self._cancel_event.set()
            closer = self._active_stream_closer
            self._generation += 1
            self._active_stream_closer = None
            self._state = {**self._idle_state(), "updated_at": time.time()}
        self._close_active_stream(closer)

    def start(
        self,
        *,
        scope: str,
        mirror: str = "auto",
        locale: str = "zh-CN",
        replace_active: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        if scope not in ("modport", "global"):
            raise ValueError(t("不支持的 Java 安装参数。"))
        if mirror not in ("auto", "tuna", "adoptium"):
            raise ValueError(t("不支持的 Java 安装参数。"))

        prev_thread: threading.Thread | None = None
        prev_closer = None
        with self._lock:
            if self._state.get("active"):
                if not replace_active:
                    return False, self._snapshot_locked()
                if self._cancel_event is not None:
                    self._cancel_event.set()
                prev_closer = self._active_stream_closer
                prev_thread = self._thread

        if prev_closer is not None:
            self._close_active_stream(prev_closer)
        if prev_thread is not None and prev_thread.is_alive():
            prev_thread.join(timeout=3.0)

        now = time.time()
        cancel_event = threading.Event()
        with self._lock:
            if self._state.get("active") and not replace_active:
                return False, self._snapshot_locked()
            self._generation += 1
            gen = self._generation
            self._cancel_event = cancel_event
            self._active_stream_closer = None
            self._state = {
                **self._idle_state(),
                "active": True,
                "state": "running",
                "stage": "checking",
                "scope": scope,
                "mirror_preference": mirror,
                "started_at": now,
                "updated_at": now,
            }
            worker = threading.Thread(
                target=self._run_worker,
                args=(gen, scope, mirror, locale, cancel_event),
                name=f"modport-java-install-{gen}",
                daemon=True,
            )
            self._thread = worker
            snapshot = self._snapshot_locked()
        worker.start()
        return True, snapshot

    def _snapshot_locked(self) -> dict[str, Any]:
        snap = dict(self._state)
        started_at = snap.get("started_at")
        finished_at = snap.get("finished_at")
        if started_at is not None:
            end_ts = finished_at if finished_at is not None else time.time()
            snap["elapsed_seconds"] = round(max(0.0, float(end_ts) - float(started_at)), 1)
        return snap

    def _run_worker(
        self,
        gen: int,
        scope: str,
        mirror: str,
        locale: str,
        cancel_event: threading.Event,
    ) -> None:
        from .java_installer import JavaInstallCancelled, JavaInstallProgress, install_java_runtime

        last_stage = "checking"

        def _on_progress(prog: JavaInstallProgress) -> None:
            nonlocal last_stage
            last_stage = prog.stage
            percent: float | None = None
            if prog.stage == "downloading" and prog.total_bytes and prog.total_bytes > 0:
                percent = round(min(100.0, max(0.0, prog.downloaded_bytes * 100.0 / prog.total_bytes)), 1)
            elif prog.stage == "extracting" and prog.total_entries and prog.total_entries > 0:
                percent = round(min(100.0, max(0.0, prog.extracted_entries * 100.0 / prog.total_entries)), 1)
            now_ts = time.time()
            with self._lock:
                if self._generation != gen:
                    return
                self._state.update(
                    {
                        "stage": prog.stage,
                        "mirror_id": prog.mirror_id,
                        "source_host": prog.source_host,
                        "fallback_used": bool(prog.fallback_used),
                        "attempt": int(prog.attempt),
                        "total_attempts": int(prog.total_attempts),
                        "downloaded_bytes": int(prog.downloaded_bytes),
                        "total_bytes": prog.total_bytes,
                        "percent": percent,
                        "speed_bps": round(float(prog.speed_bps), 1) if prog.speed_bps is not None else None,
                        "eta_seconds": round(float(prog.eta_seconds), 1) if prog.eta_seconds is not None else None,
                        "extracted_entries": int(prog.extracted_entries),
                        "total_entries": prog.total_entries,
                        "stalled": bool(prog.stalled),
                        "updated_at": now_ts,
                    }
                )

        with language_scope(locale):
            try:
                outcome = install_java_runtime(
                    self._data_root,
                    scope=scope,  # type: ignore[arg-type]
                    mirror=mirror,  # type: ignore[arg-type]
                    locale=locale,
                    which_fn=shutil.which,
                    progress_cb=_on_progress,
                    cancel_event=cancel_event,
                    lock_blocking=False,
                    active_stream_hook=lambda closer: self._set_active_stream_closer(gen, closer),
                )
                detail = outcome.runtime.display_detail(custom_tag=t("自定义"))
                if outcome.reused_existing:
                    msg = t("检测到本机已安装 Java，已直接复用：{detail}", detail=detail)
                elif scope == "modport":
                    msg = t("Java 21 已安装到 ModPort 目录：{detail}", detail=detail)
                else:
                    msg = t("Java 21 已安装到当前用户全局目录：{detail}", detail=detail)
                done_ts = time.time()
                with self._lock:
                    if self._generation != gen:
                        return
                    self._active_stream_closer = None
                    self._state.update(
                        {
                            "active": False,
                            "state": "succeeded",
                            "stage": "succeeded",
                            "percent": 100.0,
                            "stalled": False,
                            "mirror_id": outcome.mirror_id or self._state.get("mirror_id"),
                            "fallback_used": bool(outcome.fallback_used or self._state.get("fallback_used")),
                            "message": msg,
                            "error": None,
                            "error_stage": None,
                            "updated_at": done_ts,
                            "finished_at": done_ts,
                        }
                    )
            except JavaInstallCancelled:
                done_ts = time.time()
                with self._lock:
                    if self._generation != gen:
                        return
                    self._active_stream_closer = None
                    self._state.update(
                        {
                            "active": False,
                            "state": "cancelled",
                            "stage": "cancelled",
                            "stalled": False,
                            "message": t("已取消 JDK 21 安装，临时文件已清理。"),
                            "error": None,
                            "error_stage": None,
                            "updated_at": done_ts,
                            "finished_at": done_ts,
                        }
                    )
            except BlockingIOError:
                done_ts = time.time()
                with self._lock:
                    if self._generation != gen:
                        return
                    self._active_stream_closer = None
                    self._state.update(
                        {
                            "active": False,
                            "state": "failed",
                            "stage": "failed",
                            "stalled": False,
                            "error": t("已有另一个安装进程正在运行，请等待其完成后重试。"),
                            "error_stage": last_stage,
                            "updated_at": done_ts,
                            "finished_at": done_ts,
                        }
                    )
            except Exception as exc:
                done_ts = time.time()
                err_text = str(exc).strip() or type(exc).__name__
                with self._lock:
                    if self._generation != gen:
                        return
                    self._active_stream_closer = None
                    if cancel_event.is_set():
                        self._state.update(
                            {
                                "active": False,
                                "state": "cancelled",
                                "stage": "cancelled",
                                "stalled": False,
                                "message": t("已取消 JDK 21 安装，临时文件已清理。"),
                                "error": None,
                                "error_stage": None,
                                "updated_at": done_ts,
                                "finished_at": done_ts,
                            }
                        )
                    else:
                        self._state.update(
                            {
                                "active": False,
                                "state": "failed",
                                "stage": "failed",
                                "stalled": False,
                                "error": err_text,
                                "error_stage": last_stage,
                                "updated_at": done_ts,
                                "finished_at": done_ts,
                            }
                        )


class GitInstallController:
    """Thread-safe background controller for cancellable, progress-reporting portable Git installation."""

    def __init__(self, data_root: Path) -> None:
        self._data_root = Path(data_root)
        self._lock = threading.Lock()
        self._generation = 0
        self._thread: threading.Thread | None = None
        self._cancel_event: threading.Event | None = None
        self._active_stream_closer: Any = None
        self._state: dict[str, Any] = self._idle_state()

    @staticmethod
    def _idle_state() -> dict[str, Any]:
        return {
            "active": False,
            "state": "idle",
            "stage": "idle",
            "scope": None,
            "mirror_preference": "auto",
            "mirror_id": None,
            "source_host": None,
            "fallback_used": False,
            "attempt": 0,
            "total_attempts": 0,
            "downloaded_bytes": 0,
            "total_bytes": None,
            "percent": None,
            "speed_bps": None,
            "eta_seconds": None,
            "elapsed_seconds": 0.0,
            "extracted_entries": 0,
            "total_entries": None,
            "stalled": False,
            "message": None,
            "error": None,
            "error_stage": None,
            "started_at": None,
            "updated_at": None,
            "finished_at": None,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._state)
        started_at = snap.get("started_at")
        finished_at = snap.get("finished_at")
        if started_at is not None:
            end_ts = finished_at if finished_at is not None else time.time()
            snap["elapsed_seconds"] = round(max(0.0, float(end_ts) - float(started_at)), 1)
        return snap

    def _set_active_stream_closer(self, gen: int, closer: Any) -> None:
        with self._lock:
            if self._generation == gen:
                self._active_stream_closer = closer

    def _close_active_stream(self, closer: Any) -> None:
        if callable(closer):
            try:
                closer()
            except Exception:
                pass

    def cancel(self) -> dict[str, Any]:
        closer = None
        with self._lock:
            if not self._state.get("active"):
                return self.status()
            if self._cancel_event is not None:
                self._cancel_event.set()
            closer = self._active_stream_closer
            if self._state.get("state") == "running":
                self._state["state"] = "cancelling"
                self._state["updated_at"] = time.time()
        self._close_active_stream(closer)
        return self.status()

    def shutdown(self, timeout: float = 2.5) -> None:
        closer = None
        worker: threading.Thread | None = None
        with self._lock:
            if self._cancel_event is not None:
                self._cancel_event.set()
            closer = self._active_stream_closer
            worker = self._thread
        self._close_active_stream(closer)
        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)

    def reset_for_manual_selection(self) -> None:
        closer = None
        with self._lock:
            if self._cancel_event is not None:
                self._cancel_event.set()
            closer = self._active_stream_closer
            self._generation += 1
            self._active_stream_closer = None
            self._state = {**self._idle_state(), "updated_at": time.time()}
        self._close_active_stream(closer)

    def start(
        self,
        *,
        scope: str,
        mirror: str = "auto",
        locale: str = "zh-CN",
        replace_active: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        if scope not in ("modport", "global"):
            raise ValueError(t("不支持的 Git 安装参数。"))
        if mirror not in ("auto", "npmmirror", "huaweicloud", "github"):
            raise ValueError(t("不支持的 Git 安装参数。"))

        prev_thread: threading.Thread | None = None
        prev_closer = None
        with self._lock:
            if self._state.get("active"):
                if not replace_active:
                    return False, self._snapshot_locked()
                if self._cancel_event is not None:
                    self._cancel_event.set()
                prev_closer = self._active_stream_closer
                prev_thread = self._thread

        if prev_closer is not None:
            self._close_active_stream(prev_closer)
        if prev_thread is not None and prev_thread.is_alive():
            prev_thread.join(timeout=3.0)

        now = time.time()
        cancel_event = threading.Event()
        with self._lock:
            if self._state.get("active") and not replace_active:
                return False, self._snapshot_locked()
            self._generation += 1
            gen = self._generation
            self._cancel_event = cancel_event
            self._active_stream_closer = None
            self._state = {
                **self._idle_state(),
                "active": True,
                "state": "running",
                "stage": "checking",
                "scope": scope,
                "mirror_preference": mirror,
                "started_at": now,
                "updated_at": now,
            }
            worker = threading.Thread(
                target=self._run_worker,
                args=(gen, scope, mirror, locale, cancel_event),
                name=f"modport-git-install-{gen}",
                daemon=True,
            )
            self._thread = worker
            snapshot = self._snapshot_locked()
        worker.start()
        return True, snapshot

    def _snapshot_locked(self) -> dict[str, Any]:
        snap = dict(self._state)
        started_at = snap.get("started_at")
        finished_at = snap.get("finished_at")
        if started_at is not None:
            end_ts = finished_at if finished_at is not None else time.time()
            snap["elapsed_seconds"] = round(max(0.0, float(end_ts) - float(started_at)), 1)
        return snap

    def _run_worker(
        self,
        gen: int,
        scope: str,
        mirror: str,
        locale: str,
        cancel_event: threading.Event,
    ) -> None:
        from .git_installer import GitInstallCancelled, GitInstallProgress, install_git_runtime

        last_stage = "checking"

        def _on_progress(prog: GitInstallProgress) -> None:
            nonlocal last_stage
            last_stage = prog.stage
            percent: float | None = None
            if prog.stage == "downloading" and prog.total_bytes and prog.total_bytes > 0:
                percent = round(min(100.0, max(0.0, prog.downloaded_bytes * 100.0 / prog.total_bytes)), 1)
            elif prog.stage == "extracting" and prog.total_entries and prog.total_entries > 0:
                percent = round(min(100.0, max(0.0, prog.extracted_entries * 100.0 / prog.total_entries)), 1)
            now_ts = time.time()
            with self._lock:
                if self._generation != gen:
                    return
                self._state.update(
                    {
                        "stage": prog.stage,
                        "mirror_id": prog.mirror_id,
                        "source_host": prog.source_host,
                        "fallback_used": bool(prog.fallback_used),
                        "attempt": int(prog.attempt),
                        "total_attempts": int(prog.total_attempts),
                        "downloaded_bytes": int(prog.downloaded_bytes),
                        "total_bytes": prog.total_bytes,
                        "percent": percent,
                        "speed_bps": round(float(prog.speed_bps), 1) if prog.speed_bps is not None else None,
                        "eta_seconds": round(float(prog.eta_seconds), 1) if prog.eta_seconds is not None else None,
                        "extracted_entries": int(prog.extracted_entries),
                        "total_entries": prog.total_entries,
                        "stalled": bool(prog.stalled),
                        "updated_at": now_ts,
                    }
                )

        with language_scope(locale):
            try:
                outcome = install_git_runtime(
                    self._data_root,
                    scope=scope,  # type: ignore[arg-type]
                    mirror=mirror,  # type: ignore[arg-type]
                    locale=locale,
                    which_fn=shutil.which,
                    progress_cb=_on_progress,
                    cancel_event=cancel_event,
                    lock_blocking=False,
                    active_stream_hook=lambda closer: self._set_active_stream_closer(gen, closer),
                )
                detail = outcome.runtime.display_detail(custom_tag=t("自定义"))
                if outcome.reused_existing:
                    msg = t("检测到本机已安装 Git，已直接复用：{detail}", detail=detail)
                elif scope == "modport":
                    msg = t("Git 已安装到 ModPort 目录：{detail}", detail=detail)
                else:
                    msg = t("Git 已安装到当前用户全局目录：{detail}", detail=detail)
                done_ts = time.time()
                with self._lock:
                    if self._generation != gen:
                        return
                    self._active_stream_closer = None
                    self._state.update(
                        {
                            "active": False,
                            "state": "succeeded",
                            "stage": "succeeded",
                            "percent": 100.0,
                            "stalled": False,
                            "mirror_id": outcome.mirror_id or self._state.get("mirror_id"),
                            "fallback_used": bool(outcome.fallback_used or self._state.get("fallback_used")),
                            "message": msg,
                            "error": None,
                            "error_stage": None,
                            "updated_at": done_ts,
                            "finished_at": done_ts,
                        }
                    )
            except GitInstallCancelled:
                done_ts = time.time()
                with self._lock:
                    if self._generation != gen:
                        return
                    self._active_stream_closer = None
                    self._state.update(
                        {
                            "active": False,
                            "state": "cancelled",
                            "stage": "cancelled",
                            "stalled": False,
                            "message": t("已取消 Git 安装，临时文件已清理。"),
                            "error": None,
                            "error_stage": None,
                            "updated_at": done_ts,
                            "finished_at": done_ts,
                        }
                    )
            except BlockingIOError:
                done_ts = time.time()
                with self._lock:
                    if self._generation != gen:
                        return
                    self._active_stream_closer = None
                    self._state.update(
                        {
                            "active": False,
                            "state": "failed",
                            "stage": "failed",
                            "stalled": False,
                            "error": t("已有另一个安装进程正在运行，请等待其完成后重试。"),
                            "error_stage": last_stage,
                            "updated_at": done_ts,
                            "finished_at": done_ts,
                        }
                    )
            except Exception as exc:
                done_ts = time.time()
                err_text = str(exc).strip() or type(exc).__name__
                with self._lock:
                    if self._generation != gen:
                        return
                    self._active_stream_closer = None
                    if cancel_event.is_set():
                        self._state.update(
                            {
                                "active": False,
                                "state": "cancelled",
                                "stage": "cancelled",
                                "stalled": False,
                                "message": t("已取消 Git 安装，临时文件已清理。"),
                                "error": None,
                                "error_stage": None,
                                "updated_at": done_ts,
                                "finished_at": done_ts,
                            }
                        )
                    else:
                        self._state.update(
                            {
                                "active": False,
                                "state": "failed",
                                "stage": "failed",
                                "stalled": False,
                                "error": err_text,
                                "error_stage": last_stage,
                                "updated_at": done_ts,
                                "finished_at": done_ts,
                            }
                        )


_STDLIB_WHICH = shutil.which


class DesktopApplication:
    def __init__(self, data_root, *, operations=None, supervisor=None):
        self.state = DesktopState(data_root)
        self.model_settings = ModelSettingsStore(self.state.root)
        self.operations = operations
        self.supervisor = supervisor or PersistentSupervisor(self.state)
        self._settings_lock = threading.Lock()
        self._repository_cache = {}
        self._repository_lock = threading.Lock()
        self._local_sources = {}
        self._creation_threads_lock = threading.Lock()
        self._active_creation_threads: dict[str, threading.Thread] = {}
        self._chat_threads_lock = threading.Lock()
        self._active_chat_threads: dict[str, threading.Thread] = {}
        self.remote_monitor = RemoteMonitorController(self.state.instances)
        self.java_installer = JavaInstallController(self.state.root)
        self.git_installer = GitInstallController(self.state.root)
        if shutil.which is _STDLIB_WHICH:
            from .git_installer import ensure_git_on_path
            ensure_git_on_path(self.state.root, which_fn=shutil.which)
        from .wiki_contributions import ContributionStore, GitHubContributor
        from .wiki_distill import WikiDistillManager
        self.wiki_contributions = ContributionStore(self.state.root)
        self.wiki_distill = WikiDistillManager(self.state.root, self.wiki_contributions)
        self.github = GitHubContributor(self.state.root)

    def _spawn_ondemand_chat(self, instance_id: str, message_id: str) -> None:
        from .desktop_supervisor import process_ondemand_desktop_chat

        def _worker() -> None:
            try:
                process_ondemand_desktop_chat(
                    self.state,
                    instance_id,
                    message_id=message_id,
                    model_settings=self.model_settings,
                )
            finally:
                with self._chat_threads_lock:
                    if self._active_chat_threads.get(message_id) is threading.current_thread():
                        self._active_chat_threads.pop(message_id, None)

        thread = threading.Thread(
            target=_worker,
            name=f"modport-chat-{message_id[:12]}",
            daemon=True,
        )
        with self._chat_threads_lock:
            self._active_chat_threads[message_id] = thread
        thread.start()

    def _cache_summary(self) -> dict[str, Any]:
        cache_dir = self.state.root / "cache"
        total_bytes = 0
        file_count = 0
        if cache_dir.is_dir() and not cache_dir.is_symlink():
            for current, dirs, filenames in os.walk(cache_dir, followlinks=False):
                dirs[:] = [d for d in dirs if not Path(current, d).is_symlink()]
                for fname in filenames:
                    fpath = Path(current, fname)
                    if fpath.is_symlink():
                        continue
                    try:
                        total_bytes += fpath.stat().st_size
                        file_count += 1
                    except OSError:
                        pass
                    if file_count >= 5000:
                        break
                if file_count >= 5000:
                    break
        probe_versions: list[str] = []
        probe_cache_dir = self.state.root / "cache" / "probes"
        if probe_cache_dir.is_dir() and not probe_cache_dir.is_symlink():
            for child in sorted(probe_cache_dir.iterdir())[:16]:
                if not child.is_symlink():
                    probe_versions.append(child.name)
        return {"cache_bytes": total_bytes, "file_count": file_count, "probe_cache_versions": probe_versions}

    def prune_cache(self) -> dict[str, Any]:
        cache_dir = self.state.root / "cache"
        removed = 0
        freed_bytes = 0
        cutoff = time.time() - 7 * 86400
        if cache_dir.is_dir() and not cache_dir.is_symlink():
            for current, dirs, filenames in os.walk(cache_dir, topdown=False, followlinks=False):
                for fname in filenames:
                    fpath = Path(current, fname)
                    if fpath.is_symlink():
                        continue
                    try:
                        st = fpath.stat()
                        if st.st_mtime < cutoff:
                            fpath.unlink()
                            removed += 1
                            freed_bytes += st.st_size
                    except OSError:
                        pass
        return {"removed_files": removed, "freed_bytes": freed_bytes, "cache_summary": self._cache_summary()}

    def environment(self):
        checks = [{'id': 'python', 'label': 'Python 3.10+', 'ready': sys.version_info >= (3, 10), 'detail': sys.version.split()[0]}]
        from .git_installer import discover_git_runtime, ensure_git_on_path
        git_rt = discover_git_runtime(self.state.root, which_fn=shutil.which)
        if git_rt is not None:
            if shutil.which is _STDLIB_WHICH:
                ensure_git_on_path(self.state.root, which_fn=shutil.which)
            checks.append({
                'id': 'git',
                'label': 'Git',
                'ready': True,
                'detail': git_rt.display_detail(custom_tag=t('自定义')),
                'source': git_rt.source,
            })
        else:
            checks.append({
                'id': 'git',
                'label': 'Git',
                'ready': False,
                'detail': t('安装 Git 并加入 PATH；仓库识别只读取代码声明。'),
                'action': 'install_git_modport',
                'action_label': t('安装到 ModPort 目录（推荐）'),
                'secondary_action': 'install_git_global',
                'secondary_action_label': t('安装到全局'),
            })
        from .java_installer import discover_java_runtime
        java_rt = discover_java_runtime(self.state.root, which_fn=shutil.which)
        if java_rt is not None and java_rt.has_javac and java_rt.major is not None:
            checks.append({
                'id': 'java',
                'label': 'Java',
                'ready': True,
                'detail': java_rt.display_detail(custom_tag=t('自定义')),
                'source': java_rt.source,
            })
        else:
            checks.append({
                'id': 'java',
                'label': 'Java',
                'ready': False,
                'optional': True,
                'detail': t('环境准备会按项目需要自动下载 JDK 到 ModPort 目录，也可以手动安装。'),
                'action': 'install_java_modport',
                'action_label': t('安装到 ModPort 目录（推荐）'),
                'secondary_action': 'install_java_global',
                'secondary_action_label': t('安装到全局'),
            })
        if platform.system() == 'Linux':
            sandbox = shutil.which('bwrap')
            checks.append({'id': 'sandbox', 'label': t('项目代码隔离执行'), 'ready': bool(sandbox), 'detail': sandbox or t('需要 bubblewrap；项目代码只能在无凭据沙箱中执行。')})
            xvfb = shutil.which('xvfb-run') or shutil.which('Xvfb')
            checks.append({'id': 'xvfb', 'label': t('客户端无头显示'), 'ready': bool(xvfb), 'optional': True, 'detail': xvfb or t('未检测到 Xvfb（完整客户端冒烟探针需要；仅编译校验可不安装）。')})
        elif platform.system() == 'Windows':
            checks.append({'id': 'sandbox', 'label': t('Windows AppContainer 沙箱'), 'ready': sys.getwindowsversion().major >= 10, 'detail': t('执行前会验证原生隔离和清理能力；Windows 真实主机验收尚未完成。')})
        elif platform.system() == 'Darwin':
            sandbox = shutil.which('sandbox-exec') or ('/usr/bin/sandbox-exec' if Path('/usr/bin/sandbox-exec').is_file() else None)
            checks.append({
                'id': 'sandbox',
                'label': t('macOS Seatbelt 沙箱'),
                'ready': bool(sandbox),
                'detail': (
                    t('{path} · 执行前会验证原生隔离和清理能力；macOS 真实主机验收尚未完成。', path=sandbox)
                    if sandbox
                    else t('需要 macOS sandbox-exec；项目代码只能在无凭据沙箱中执行。')
                ),
            })
        ready, detail = self.supervisor.check()
        checks.append({'id': 'supervisor', 'label': t('持久执行监督器'), 'ready': ready, 'detail': owned_display(detail)})
        ws_custom = self.state.instances_source == 'custom'
        ws_detail = f"{self.state.instances} ({t('自定义')})" if ws_custom else str(self.state.instances)
        checks.append({
            'id': 'workspace',
            'label': t('独立实例目录'),
            'ready': True,
            'detail': ws_detail,
            'source': self.state.instances_source,
            'action': 'prepare_workspace',
            'action_label': t('准备工作目录'),
        })
        return {
            'ready': all(check['ready'] for check in checks if not check.get('optional')),
            'checks': checks,
            'java_install': self.java_installer.status(),
            'git_install': self.git_installer.status(),
        }

    def bootstrap(self):
        settings = self.model_settings.read()
        config = settings['model_config']
        unlimited = bool(settings.get('unlimited_budget', False) or unlimited_budget_from_env())
        billing = settings.get('billing') or {}
        preferences = settings.get('preferences') or {}
        roles = [{'id': 'default', 'label': t('默认任务'), 'group': 'author', 'target': 'default', 'selection': config['default']}]
        names = {'planner': t('规划'), 'coder': t('代码编写'), 'supervisor': t('监督'), 'contract_review': t('需求审查'), 'summary': t('上下文整理'), 'subagent': t('子任务')}
        for identifier in ROLE_STAGES:
            roles.append({'id': identifier, 'label': names.get(identifier, stage_label(identifier)), 'group': 'review' if identifier in {'supervisor', 'contract_review'} else 'author', 'target': 'role', 'selection': resolve_role_selection(config, identifier)})
        owned = set().union(*ROLE_STAGES.values())
        for stage in sorted(AGENT_STAGES - owned):
            roles.append({'id': 'stage:' + stage, 'stage': stage, 'label': stage_label(stage), 'group': 'review' if stage in REVIEW_STAGES else 'author', 'target': 'stage', 'selection': resolve_model_selection(config, stage)})
        default_max_seconds = int(round(float(billing.get('default_max_hours', 4.0)) * 3600)) if billing.get('default_max_hours') else Budget().max_seconds
        default_max_tokens = int(billing.get('default_max_tokens', 5000000)) if billing.get('default_max_tokens') else 2000000
        from .ui_server.projection import DESKTOP_CAPABILITIES
        return {
            'mode': 'desktop',
            'auth_state': 'authenticated',
            'capabilities': dict(DESKTOP_CAPABILITIES),
            'app_version': '2.0.0',
            'workflow_version': WORKFLOW_VERSION,
            'platform': platform.system(),
            'data_root': str(self.state.root),
            'defaults': {
                'max_seconds': default_max_seconds,
                'max_tokens': default_max_tokens,
                'unlimited_budget': unlimited,
                'source_loader': 'forge',
                'target_loader': 'neoforge',
                'max_parallel_coders': preferences.get('max_parallel_coders', 3),
                'default_workspace_mode': preferences.get('default_workspace_mode', 'git_worktree'),
                'validation_scope': 'full',
            },
            'model_config': config,
            'billing': billing,
            'preferences': preferences,
            'remote_monitor': self.remote_monitor.status(),
            'cache_summary': self._cache_summary(),
            'roles': roles,
            'environment': self.environment(),
            'recent_runs': self.state.recent(),
        }

    def _resolve_create_unlimited(self, body):
        if 'unlimited_budget' in body:
            if type(body['unlimited_budget']) is not bool:
                raise ValueError(t('无限预算开关必须是布尔值。'))
            return body['unlimited_budget']
        if body.get('max_seconds') is None and body.get('max_tokens') is None and ('max_seconds' in body or 'max_tokens' in body):
            return True
        if 'max_seconds' not in body and 'max_tokens' not in body and (
            bool(self.model_settings.read().get('unlimited_budget', False)) or unlimited_budget_from_env()
        ):
            return True
        return False

    def create_run(self, body):
        allowed = {'operation_id', 'project_name', 'source_mode', 'local_source_token', 'source_repository', 'source_revision', 'source_minecraft', 'target_minecraft', 'source_loader', 'target_loader', 'source_loader_version', 'target_loader_version', 'max_seconds', 'max_tokens', 'unlimited_budget', 'model_config', 'max_parallel_coders', 'local_workspace_mode', 'local_branch_name', 'direct_workspace_confirmed', 'validation_scope', 'workflow_mode', 'start_stage', 'async_submit'}
        if set(body) - allowed:
            raise ValueError(t('不支持的项目参数：{fields}', fields=', '.join(sorted(set(body) - allowed))))
        async_submit = body.get('async_submit', False)
        if type(async_submit) is not bool:
            raise ValueError(t('async_submit 须为布尔值。'))
        name = body.get('project_name')
        if not isinstance(name, str) or not name.strip() or len(name) > 120 or any(ord(c) < 32 for c in name):
            raise ValueError(t('项目名称须包含 1–120 个字符。'))
        op_id = body.get('operation_id')
        if not isinstance(op_id, str) or not re.fullmatch(r'(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})', op_id):
            raise ValueError(t('必须提供有效的 operation_id（小写 UUID 或 32 位十六进制标识）。'))
        if body.get('source_mode', 'remote') == 'remote' and any(
            key in body for key in ('local_source_token', 'local_workspace_mode', 'local_branch_name', 'direct_workspace_confirmed')
        ):
            raise ValueError(t('远程模式不接受本地目录参数。'))
        unlimited = self._resolve_create_unlimited(body)
        preferences = (self.model_settings.read().get('preferences') or {})
        default_parallel = preferences.get('max_parallel_coders', 3)
        validation_scope = body.get('validation_scope', 'full')
        if validation_scope not in {'full', 'compile_package'}:
            raise ValueError(t('验证范围须为 full 或 compile_package。'))
        start_stage = body.get('start_stage')
        workflow_mode = body.get('workflow_mode') or ('artifact_verification' if start_stage in {'delivery', 'artifact_verification'} else 'migration')
        if workflow_mode not in {'migration', 'artifact_verification'}:
            raise ValueError(t('工作流模式须为 migration 或 artifact_verification。'))
        if workflow_mode == 'artifact_verification':
            validation_scope = 'full'
        params = {**body, 'project_name': name.strip(), 'source_mode': body.get('source_mode', 'remote'),
                  'source_loader': body.get('source_loader', 'forge'), 'target_loader': body.get('target_loader', 'neoforge'),
                  'max_parallel_coders': body.get('max_parallel_coders', default_parallel),
                  'validation_scope': validation_scope, 'workflow_mode': workflow_mode,
                  'model_config': validate_model_config(body.get('model_config'))}
        if unlimited:
            params['unlimited_budget'] = True
            params['max_seconds'] = None
            params['max_tokens'] = None
        params.pop('operation_id', None)
        params.pop('async_submit', None)
        if params['source_mode'] == 'remote':
            host, owner, repository = repository_address(body.get('source_repository'))
            params.update(source_repository=f'https://{host}/{owner}/{repository}.git',
                          source_revision=revision_name(body.get('source_revision')))
        for key in ('target_loader_version', 'source_loader_version'):
            params[key] = params.get(key) or None
        encoded = json.dumps(params, sort_keys=True, ensure_ascii=False, allow_nan=False)
        if async_submit:
            op = self.state.creation(op_id, encoded)
            if op is None:
                with FileLock(self.state.root / f'create-{op_id}.lock'):
                    op = self.state.creation(op_id, encoded)
                    if op is None:
                        op = self._prepare_creation(body, op_id, encoded, unlimited=unlimited)
            instance = op['instance']
            record = self.state.get(instance)
            if record['phase'] in {'preparing', 'preparing_workspace', 'submitting', 'launching'}:
                self._spawn_async_creation(op_id, encoded)
            status = self.state.status(instance)
            return {key: status[key] for key in ('id', 'project_name', 'status')}
        # This lock has one owner per logical action, including after a service restart.
        with FileLock(self.state.root / f'create-{op_id}.lock'):
            op = self.state.creation(op_id, encoded)
            if op is None:
                op = self._prepare_creation(body, op_id, encoded, unlimited=unlimited)
            return self._finish_creation(op)

    def _spawn_async_creation(self, op_id: str, encoded: str) -> None:
        with self._creation_threads_lock:
            existing = self._active_creation_threads.get(op_id)
            if existing is not None and existing.is_alive():
                return

            def _worker() -> None:
                try:
                    with FileLock(self.state.root / f'create-{op_id}.lock'):
                        op = self.state.creation(op_id, encoded)
                        if op is not None:
                            self._finish_creation(op)
                except Exception:
                    # _finish_creation persists launch_error & bootstrap failure details.
                    pass
                finally:
                    with self._creation_threads_lock:
                        if self._active_creation_threads.get(op_id) is threading.current_thread():
                            self._active_creation_threads.pop(op_id, None)

            worker = threading.Thread(
                target=_worker,
                name=f'modport-create-{op_id[:12]}',
                daemon=True,
            )
            self._active_creation_threads[op_id] = worker
            worker.start()

    def reconcile_incomplete_creations(self) -> dict[str, list[str]]:
        """Heal orphaned `preparing`/`submitting`/`launching` instances left behind by a prior service exit."""
        from .atomic_resource import hold_flock

        abandoned: list[str] = []
        resumed: list[str] = []
        with self.state.transaction() as db:
            rows = db.execute(
                "SELECT i.id, i.phase, i.desired_state, c.operation_id, c.request_json, c.plan_json "
                "FROM instances i "
                "LEFT JOIN create_operations c ON c.instance = i.id "
                "WHERE i.phase IN ('preparing', 'preparing_workspace', 'submitting', 'launching')"
            ).fetchall()

        for row in rows:
            instance = str(row['id'])
            op_id = str(row['operation_id']) if row['operation_id'] else None
            root = self.state.run_dir(instance)
            if op_id:
                with hold_flock(self.state.root / f'create-{op_id}.lock', blocking=False) as creator_idle:
                    if not creator_idle:
                        continue
                    has_run_json = (root / 'run.json').is_file()
                    if not has_run_json:
                        if self.state.abandon_preparation(instance):
                            msg = '上次运行期间项目初始化未完成（服务已重启），请重新创建项目。'
                            self.state.record_bootstrap_event(
                                instance,
                                'git_store' if row['phase'] == 'submitting' else 'workspace',
                                msg,
                                state='failed',
                                level='error',
                                phase='abandoned',
                                error=msg,
                                active=False,
                                persist=True,
                                launch_error=msg,
                            )
                            abandoned.append(instance)
                    elif row['desired_state'] != 'stopped' and row['request_json'] and row['plan_json']:
                        try:
                            self._finish_creation(
                                {
                                    'operation_id': op_id,
                                    'request_json': row['request_json'],
                                    'instance': instance,
                                    'plan_json': row['plan_json'],
                                }
                            )
                            resumed.append(instance)
                        except Exception:
                            pass
            else:
                if not (root / 'run.json').is_file() and self.state.abandon_preparation(instance):
                    abandoned.append(instance)

        # Clean up stale .modport-submit-* temporary directories when no creation lock is active.
        if self.state.instances.is_dir() and not self.state.instances.is_symlink():
            with self._creation_threads_lock:
                any_live_thread = any(th.is_alive() for th in self._active_creation_threads.values())
            if not any_live_thread:
                cutoff = time.time() - 300
                for child in list(self.state.instances.glob('.modport-submit-*')):
                    if child.is_symlink():
                        continue
                    try:
                        if child.stat().st_mtime < cutoff:
                            shutil.rmtree(child, ignore_errors=True)
                    except OSError:
                        pass
        return {'abandoned': abandoned, 'resumed': resumed}

    def _prepare_creation(self, body, op_id, encoded, *, unlimited=False):
        name = body['project_name'].strip()
        source_mode = body.get('source_mode', 'remote')
        if source_mode not in ('remote', 'local'):
            raise ValueError(t('请选择远程仓库或本地代码库。'))
        local = None
        if source_mode == 'local':
            if body.get('source_repository') or body.get('source_revision'):
                raise ValueError(t('本地模式使用所选目录的当前文件，不接受远程地址或分支。'))
            token = body.get('local_source_token')
            with self._repository_lock:
                local = self._local_sources.get(token) if isinstance(token, str) else None
            if local is None:
                raise ValueError(t('请通过“选择文件夹”重新选择本地代码库。'))
            inspected = inspect_local_source(local['path'], application_root=self.state.root)
            workspace_mode = body.get('local_workspace_mode') or ('git_worktree' if inspected['git']['can_branch'] else 'copy')
            if workspace_mode not in {'git_worktree', 'copy', 'direct'}:
                raise ValueError(t('请选择新分支、复制工作区或直接开发。'))
            branch = body.get('local_branch_name')
            if workspace_mode != 'git_worktree' and branch:
                raise ValueError(t('只有新建 Git 分支模式接受分支名称。'))
            if workspace_mode == 'direct' and body.get('direct_workspace_confirmed') is not True:
                raise ValueError(t('请确认直接修改所选目录，不新建分支、不复制备份。'))
            if workspace_mode != 'direct' and body.get('direct_workspace_confirmed'):
                raise ValueError(t('直接开发确认只能用于直接开发模式。'))
            detected = detect_versions(inspected['documents'])
            repository = inspected['name']
            source_repository, revision = Path(inspected['path']).as_uri(), None
        else:
            host, owner, repository = repository_address(body.get('source_repository'))
            source_repository = f'https://{host}/{owner}/{repository}.git'
            revision = revision_name(body.get('source_revision'))
            with self._repository_lock:
                cached = self._repository_cache.get((host, owner, repository, revision))
            detected = cached['detected'] if cached and time.time() - cached['observed_at'] < 3600 else {}
        if unlimited:
            budget = Budget(max_seconds=None, max_tokens=None, max_agent_assignments=None)
        else:
            for field in ('max_seconds', 'max_tokens'):
                if type(body.get(field)) is not int or not 0 < body[field] <= 2 ** 53 - 1:
                    raise ValueError(t('{field} 必须是正整数。', field=field))
            budget = Budget(max_seconds=body['max_seconds'], max_tokens=body['max_tokens'])
        selected = validate_model_config(body.get('model_config'))
        parallel = body.get('max_parallel_coders', 3)
        if type(parallel) is not int or not 1 <= parallel <= 16:
            raise ValueError(t('并行代码任务数须为 1–16。'))
        mod_id = detected.get('mod_id') or re.sub(r'[^a-z0-9_]', '_', repository.lower()).strip('_') or 'modport_project'
        identity_notice = None if detected.get('mod_id') else '未识别到源码中的 mod_id 字面量。本次暂用规范化仓库名称 ' + mod_id + '；项目显示名称独立保存，实际源码身份仍由迁移源码读取确认。'
        validation_scope = body.get('validation_scope', 'full')
        start_stage = body.get('start_stage')
        workflow_mode = body.get('workflow_mode') or ('artifact_verification' if start_stage in {'delivery', 'artifact_verification'} else 'migration')
        if workflow_mode == 'artifact_verification':
            validation_scope = 'full'
        request = MigrationRequest(mod_id=mod_id, source_repository=source_repository, source_revision=revision,
                                   source_minecraft=body.get('source_minecraft'), target_minecraft=body.get('target_minecraft'),
                                   source_loader=body.get('source_loader', 'forge'), target_loader=body.get('target_loader', 'neoforge'),
                                   source_loader_version=body.get('source_loader_version') or None, target_loader_version=body.get('target_loader_version') or None,
                                   skill_store=str(configured_path(os.environ.get('MODPORT_SKILL_STORE') or self.state.root / 'migration-skills')),
                                   budget=budget, max_parallel_coders=parallel,
                                   validation_scope=validation_scope, workflow_mode=workflow_mode)
        request.validate()
        if request.source_loader not in {'forge', 'neoforge', 'fabric'} or request.target_loader not in {'forge', 'neoforge', 'fabric'}:
            raise ValueError(t('加载器须为 Forge、NeoForge 或 Fabric。'))
        if local and workspace_mode == 'git_worktree':
            if not inspected['git']['can_branch']:
                raise ValueError(inspected['git']['reason'])
            validate_new_workspace_branch(local['path'], branch)
        if not self.environment()['ready']:
            raise ValueError(t('运行环境尚未就绪，请先查看运行环境。'))
        instance = 'desktop-' + uuid.uuid4().hex
        plan = {'request': request.to_dict(), 'selected': selected, 'notice': identity_notice, 'name': name,
                'path': local['path'] if local else None, 'workspace_mode': workspace_mode if local else None,
                'branch': branch if local else None}
        plan['destination'] = str(workspace_destination(plan['path'], instance, workspace_mode)) if local else None
        self.state.begin_creation(op_id, encoded, instance, name, plan, plan['destination'])
        return self.state.creation(op_id, encoded)

    def _finish_creation(self, op):
        import inspect
        from .operations import MigrationOperations

        instance = op['instance']
        record = self.state.get(instance)
        plan = json.loads(op['plan_json'])
        root = self.state.run_dir(instance)
        phase = record['phase']
        if phase == 'preparing_workspace':
            # This operation lock proves the preparer exited. No SDK Run has been submitted yet.
            self.state.abandon_preparation(instance)
            self.state.record_bootstrap_event(
                instance,
                'workspace',
                '工作区准备已中断；请使用新的创建操作。',
                state='failed',
                level='error',
                phase='abandoned',
                error='工作区准备已中断；请使用新的创建操作。',
                active=False,
                persist=True,
                launch_error='工作区准备已中断；请使用新的创建操作。',
            )
            phase = 'abandoned'
        if phase == 'abandoned':
            raise RuntimeError(t('工作区准备已中断；请使用新的创建操作。'))
        if phase == 'preparing':
            details = None
            if plan['path']:
                self.state.set_phase(instance, 'preparing_workspace')
                mode_label = plan.get('workspace_mode') or 'copy'
                if mode_label == 'git_worktree':
                    ws_start_msg = f"正在基于本地仓库创建独立 Git 工作树与分支 ({plan.get('branch') or 'auto'})…"
                elif mode_label == 'copy':
                    ws_start_msg = '正在复制本地源码快照至独立隔离目录…'
                else:
                    ws_start_msg = '正在校验并锁定本地直接开发目录…'
                self.state.record_bootstrap_event(
                    instance, 'workspace', ws_start_msg, state='running', level='info', phase='preparing_workspace'
                )
                try:
                    details = prepare_local_workspace(plan['path'], application_root=self.state.root,
                        snapshot_id=instance, mode=plan['workspace_mode'], branch=plan['branch'],
                        **({'destination': plan['destination']} if plan['workspace_mode'] != 'direct' else {}))
                    self.state.reserve_workspace(instance, details['workspace']['path'])
                except Exception as error:
                    err_str = str(error)
                    self.state.abandon_preparation(instance)
                    self.state.record_bootstrap_event(
                        instance,
                        'workspace',
                        f'准备本地工作区失败：{err_str}',
                        state='failed',
                        level='error',
                        phase='abandoned',
                        error=err_str,
                        active=False,
                        persist=True,
                        launch_error=err_str,
                    )
                    raise RuntimeError(err_str) from error
                self.state.record_bootstrap_event(
                    instance,
                    'workspace',
                    f"本地源码工作区就绪：包含 {details['file_count']} 个文件，已排除 {details['excluded_count']} 项",
                    state='completed',
                    level='success',
                    phase='submitting',
                )
            else:
                req_dict = plan.get('request') or {}
                rev_label = req_dict.get('source_revision') or '默认分支'
                self.state.record_bootstrap_event(
                    instance,
                    'workspace',
                    f"已确认远程 Git 仓库源：{req_dict.get('source_repository')}（版本：{rev_label}）",
                    state='completed',
                    level='success',
                    phase='submitting',
                )
            marker = json.loads(self.state.get(instance)['marker_json'] or '{}')
            if details:
                notices = [plan['notice'], f"本地源码快照包含 {details['file_count']} 个文件，已排除 {details['excluded_count']} 项。", *details['warnings']]
                marker.update(source_identity_notice='\n'.join(n for n in notices if n), source_details=details)
            with self.state.transaction() as db:
                db.execute("UPDATE instances SET phase='submitting', marker_json=? WHERE id=?", (json.dumps(marker), instance))
            phase = 'submitting'
        record = self.state.get(instance)
        marker = json.loads(record['marker_json'] or '{}')
        if phase == 'submitting':
            if not (root / 'run.json').is_file():
                if self.state.get(instance)['desired_state'] == 'stopped':
                    self.state.abandon_preparation(instance)
                    self.state.record_bootstrap_event(
                        instance,
                        'artifacts',
                        '用户已取消项目初始化。',
                        state='failed',
                        level='warning',
                        phase='abandoned',
                        error='工作区准备已中断；请使用新的创建操作。',
                        active=False,
                        persist=True,
                        launch_error='工作区准备已中断；请使用新的创建操作。',
                    )
                    raise RuntimeError(t('工作区准备已中断；请使用新的创建操作。'))
                request = MigrationRequest.from_mapping(plan['request'])
                details = marker.get('source_details')
                if details:
                    request = replace(request, source_repository=details['source_repository'],
                                      source_revision=details['source_revision'], source_snapshot=details['source_snapshot'],
                                      local_workspace=details['workspace'])
                operations = self.operations or MigrationOperations()

                def _on_submit_progress(step_id: str, msg_text: str, st: str = 'running') -> None:
                    self.state.record_bootstrap_event(
                        instance,
                        step_id,
                        msg_text,
                        state=st,
                        level='success' if st == 'completed' else 'info',
                        phase='submitting',
                    )

                submit_kwargs: dict[str, Any] = {
                    'run_dir': root,
                    'run_id': instance,
                    'model_policy': plan['selected'],
                }
                try:
                    sig_params = inspect.signature(operations.submit).parameters
                    if 'progress_callback' in sig_params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
                    ):
                        submit_kwargs['progress_callback'] = _on_submit_progress
                    else:
                        _on_submit_progress('artifacts', '正在封装初始迁移清单与规则载荷…', 'completed')
                        _on_submit_progress('git_store', '正在初始化内部 GitStore 与工作流状态库…', 'running')
                except (TypeError, ValueError):
                    pass

                try:
                    run = operations.submit(request, **submit_kwargs)
                    if 'progress_callback' not in submit_kwargs:
                        _on_submit_progress('git_store', '内部 GitStore 与实例目录已就绪', 'completed')
                except Exception as error:
                    err_str = str(error)
                    if not (root / 'run.json').is_file():
                        self.state.abandon_preparation(instance)
                    self.state.record_bootstrap_event(
                        instance,
                        'git_store',
                        f'初始化内部 Git 仓库与提交工作流失败：{err_str}',
                        state='failed',
                        level='error',
                        phase='abandoned' if not (root / 'run.json').is_file() else 'submitting',
                        error=err_str,
                        active=False,
                        persist=True,
                        launch_error=err_str,
                    )
                    raise
            else:
                from .native_projection import read_run_snapshot_readonly
                run = None
            self.state.register(instance, plan['name'], source_identity_notice=marker.get('source_identity_notice'),
                                source_details=marker.get('source_details'))
            header = read_json(root / 'run.json')
            snapshot = run.snapshot if run else read_run_snapshot_readonly(root, instance)
            publish_snapshot_safely(header, snapshot, force=True)
            self.state.set_phase(instance, 'launching')
            self.state.record_bootstrap_event(
                instance,
                'driver',
                '正在启动后台持久工作流驱动进程 (PersistentSupervisor)…',
                state='running',
                level='info',
                phase='launching',
                persist=True,
            )
            phase = 'launching'
        if phase == 'launching':
            with FileLock(self.state.root / f'control-{instance}.lock'):
                record = self.state.get(instance)
                if record['desired_state'] == 'stopped':
                    operations = self.operations or MigrationOperations()
                    if self.state._authoritative_sdk_status(instance) not in {'succeeded', 'cancelled'}:
                        operations.cancel(root, instance)
                    self.state.set_phase(instance, 'ready')
                elif json.loads(record['supervisor'] or '{}').get('supervision_ready'):
                    self.state.set_phase(instance, 'ready')
                else:
                    try:
                        environment = {**self.model_settings.runtime_environment(), 'MODPORT_DATA_ROOT': str(self.state.root)}
                        self.supervisor.launch(instance, environment=environment)
                    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                        err_msg = '持久监督器启动失败：' + str(error)
                        self.state.update_launch(instance, error=err_msg)
                        self.state.record_bootstrap_event(
                            instance,
                            'driver',
                            err_msg,
                            state='failed',
                            level='error',
                            phase='launching',
                            error=err_msg,
                            active=False,
                            persist=True,
                        )
                        raise RuntimeError(t('实例 {instance_id} 已保存，但持久驱动未能启动：{detail}', instance_id=instance, detail=error)) from error
                    with self.state.transaction() as db:
                        db.execute("UPDATE instances SET phase='ready',launch_error=NULL WHERE id=? AND control_rev=?",
                                   (instance, record['control_rev']))
                    self.state.record_bootstrap_event(
                        instance,
                        'driver',
                        '持久工作流驱动已就绪，正在装载阶段 1（环境准备）首个任务节点…',
                        state='completed',
                        level='success',
                        phase='ready',
                        persist=True,
                    )
        status = self.state.status(instance)
        return {key: status[key] for key in ('id', 'project_name', 'status')}

    def setup(self, body):
        allowed_actions = {
            'prepare_workspace',
            'check_environment',
            'install_java_modport',
            'install_java_global',
            'install_git_modport',
            'install_git_global',
        }
        if not isinstance(body, dict) or 'action' not in body or (set(body) - {'action', 'mirror'}) or body['action'] not in allowed_actions:
            raise ValueError(t('不支持此环境准备操作。'))
        action = body['action']
        mirror = body.get('mirror', 'auto')
        if action in {'install_java_modport', 'install_java_global'}:
            if mirror not in {'auto', 'tuna', 'adoptium'}:
                raise ValueError(t('不支持的 Java 安装参数。'))
        elif action in {'install_git_modport', 'install_git_global'}:
            if mirror not in {'auto', 'npmmirror', 'huaweicloud', 'github'}:
                raise ValueError(t('不支持的 Git 安装参数。'))
        elif mirror not in {'auto', 'tuna', 'adoptium', 'npmmirror', 'huaweicloud', 'github'}:
            raise ValueError(t('不支持的 Java 安装参数。'))
        if action == 'prepare_workspace':
            for path in (self.state.instances, self.state.root / 'instances', self.state.root / 'supervision', self.state.root / 'cache'):
                if path.is_symlink():
                    raise ValueError(t('工作目录不能是符号链接。'))
                path.mkdir(parents=True, exist_ok=True, mode=0o700)
            return {'message': t('工作目录已准备。'), 'environment': self.environment()}
        if action in {'install_java_modport', 'install_java_global'}:
            from .java_installer import install_java_runtime

            scope = 'modport' if action == 'install_java_modport' else 'global'
            try:
                outcome = install_java_runtime(
                    self.state.root,
                    scope=scope,
                    mirror=mirror,
                    locale=current_language(),
                    which_fn=shutil.which,
                    lock_blocking=False,
                )
            except BlockingIOError as error:
                raise RuntimeError(t('已有另一个安装进程正在运行，请等待其完成后重试。')) from error
            except (
                OSError,
                ValueError,
                RuntimeError,
                subprocess.SubprocessError,
                zipfile.BadZipFile,
                tarfile.TarError,
                http.client.HTTPException,
            ) as error:
                raise RuntimeError(t('自动安装 JDK 失败：{detail}', detail=error)) from error
            detail = outcome.runtime.display_detail(custom_tag=t('自定义'))
            if outcome.reused_existing:
                msg = t('检测到本机已安装 Java，已直接复用：{detail}', detail=detail)
            elif scope == 'modport':
                msg = t('Java 21 已安装到 ModPort 目录：{detail}', detail=detail)
            else:
                msg = t('Java 21 已安装到当前用户全局目录：{detail}', detail=detail)
            return {'message': msg, 'environment': self.environment()}
        if action in {'install_git_modport', 'install_git_global'}:
            from .git_installer import install_git_runtime

            scope = 'modport' if action == 'install_git_modport' else 'global'
            try:
                outcome = install_git_runtime(
                    self.state.root,
                    scope=scope,
                    mirror=mirror,
                    locale=current_language(),
                    which_fn=shutil.which,
                    lock_blocking=False,
                )
            except BlockingIOError as error:
                raise RuntimeError(t('已有另一个安装进程正在运行，请等待其完成后重试。')) from error
            except (
                OSError,
                ValueError,
                RuntimeError,
                subprocess.SubprocessError,
                zipfile.BadZipFile,
                tarfile.TarError,
                http.client.HTTPException,
            ) as error:
                raise RuntimeError(t('自动安装 Git 失败：{detail}', detail=error)) from error
            detail = outcome.runtime.display_detail(custom_tag=t('自定义'))
            if outcome.reused_existing:
                msg = t('检测到本机已安装 Git，已直接复用：{detail}', detail=detail)
            elif scope == 'modport':
                msg = t('Git 已安装到 ModPort 目录：{detail}', detail=detail)
            else:
                msg = t('Git 已安装到当前用户全局目录：{detail}', detail=detail)
            return {'message': msg, 'environment': self.environment()}
        return {'message': t('环境检查已完成。'), 'environment': self.environment()}

    def configure_local_git(self, body):
        if not isinstance(body, dict) or set(body) != {'path'} or not isinstance(body.get('path'), str):
            raise ValueError(t('不支持的本地 Git 目录参数。'))
        from .git_installer import configure_local_git_home, ensure_git_on_path

        try:
            runtime = configure_local_git_home(self.state.root, body['path'])
        except ValueError as error:
            raw = str(error)
            if 'does not exist' in raw:
                raise ValueError(t('所选目录不存在或不是有效目录。')) from error
            if 'does not contain a valid Git executable' in raw:
                raise ValueError(t('所选目录中未找到有效的 Git 可执行文件（需要 cmd/git.exe 或 bin/git）。')) from error
            raise ValueError(raw) from error
        self.git_installer.reset_for_manual_selection()
        if shutil.which is _STDLIB_WHICH:
            ensure_git_on_path(self.state.root, which_fn=shutil.which)
        detail = runtime.display_detail(custom_tag=t('自定义'))
        return {
            'cancelled': False,
            'git_home': str(runtime.git_home),
            'git_executable': str(runtime.git_executable),
            'version': runtime.version,
            'detail': detail,
            'message': t('已绑定本地 Git：{detail}', detail=detail),
            'environment': self.environment(),
        }

    def configure_local_java(self, body):
        if not isinstance(body, dict) or set(body) != {'path'} or not isinstance(body.get('path'), str):
            raise ValueError(t('不支持的本地 JDK 目录参数。'))
        from .java_installer import configure_local_java_home

        try:
            runtime = configure_local_java_home(self.state.root, body['path'])
        except ValueError as error:
            raw = str(error)
            if 'does not exist' in raw:
                raise ValueError(t('所选目录不存在或不是有效目录。')) from error
            if 'JRE without javac' in raw:
                raise ValueError(t('所选目录仅包含 JRE（缺少 javac），请选择完整的 JDK 目录。')) from error
            if 'does not contain bin/java' in raw:
                raise ValueError(t('所选目录中未找到有效的 JDK（需要 bin/java 与 bin/javac）。')) from error
            raise ValueError(raw) from error
        self.java_installer.reset_for_manual_selection()
        detail = runtime.display_detail(custom_tag=t('自定义'))
        return {
            'cancelled': False,
            'java_home': str(runtime.java_home),
            'major': runtime.major,
            'detail': detail,
            'message': t('已绑定本地 JDK：{detail}', detail=detail),
            'environment': self.environment(),
        }

    def configure_local_instances(self, body):
        if not isinstance(body, dict) or set(body) != {'path'} or not isinstance(body.get('path'), str):
            raise ValueError(t('不支持的独立实例目录参数。'))
        from .desktop_state import configure_local_instances_dir, validate_instances_directory

        try:
            candidate = validate_instances_directory(body['path'], application_root=self.state.root)
        except ValueError as error:
            raw = str(error)
            if 'system folder' in raw or 'drive root' in raw:
                raise ValueError(t('不能将系统目录、磁盘根目录或用户主目录直接设为独立实例目录，请在其下新建独立文件夹（如 D:\\ModPort）。')) from error
            if 'symbolic links' in raw or 'reparse' in raw.lower():
                raise ValueError(t('独立实例目录不能包含符号链接或目录联接。')) from error
            if 'not a directory' in raw:
                raise ValueError(t('所选目录不存在或不是有效目录。')) from error
            raise ValueError(raw) from error

        with self.state.transaction() as db:
            for row in db.execute('SELECT path FROM workspace_reservations'):
                ws = Path(row['path']).resolve()
                if candidate == ws or candidate in ws.parents or ws in candidate.parents:
                    raise ValueError(t('所选独立实例目录与现有迁移开发区重叠，请选择独立空目录。'))

        resolved, source = configure_local_instances_dir(self.state.root, candidate)
        self.state.refresh_instances_dir()
        self.remote_monitor.set_instances_root(self.state.instances)
        detail = f"{resolved} ({t('自定义')})" if source == 'custom' else str(resolved)
        msg = (
            t('已切换独立实例目录（新建迁移项目将保存在此目录）：{detail}', detail=str(resolved))
            if source == 'custom'
            else t('已恢复默认独立实例目录：{detail}', detail=str(resolved))
        )
        return {
            'cancelled': False,
            'instances_dir': str(resolved),
            'source': source,
            'detail': detail,
            'message': msg,
            'environment': self.environment(),
        }

    def request(self, method, path, body=None):
        if method not in {'GET', 'POST'} or not isinstance(path, str) or '?' in path or '#' in path or '%' in path:
            raise ValueError(t('Unsupported application request'))
        if path.startswith('/api/github/'):
            if path == '/api/github/status' and method == 'GET':
                return self.github.status()
            if path == '/api/github/login':
                if method == 'GET':
                    return self.github.login_status()
                if body not in (None, {}):
                    raise ValueError('GitHub login does not accept credentials')
                return self.github.start_login()
            if path == '/api/github/login/cancel' and method == 'POST':
                if body not in (None, {}):
                    raise ValueError('GitHub login cancellation does not accept parameters')
                return self.github.cancel_login()
            raise KeyError(path)
        if path == '/api/wiki/distill' and method == 'GET':
            return self.wiki_distill.latest_session()
        if path == '/api/wiki/distill' and method == 'POST':
            if not isinstance(body, dict) or not ({'instance_id'} <= set(body)) or (set(body) - {'instance_id', 'force_restart'}):
                raise ValueError('Wiki distillation requires an instance ID')
            instance_id = body['instance_id']
            self.state.status(instance_id)
            return self.wiki_distill.start_session(
                instance_id,
                self.state.run_dir(instance_id),
                force_restart=bool(body.get('force_restart', False)),
            )
        distill_match = re.fullmatch(r'/api/wiki/distill/([a-f0-9-]{8,64})', path)
        if distill_match and method == 'GET':
            return self.wiki_distill.get_session(distill_match.group(1))
        if path == '/api/wiki/contributions' and method == 'GET':
            # List previews rather than duplicating every research body and file
            # payload; the renderer loads the selected draft through its ID route.
            keys = ('id', 'title', 'kind', 'source', 'target', 'status', 'pr_url', 'schema_version', 'receipt_id', 'submission_mode')
            return {'drafts': [{key: draft[key] for key in keys if key in draft}
                              for draft in self.wiki_contributions.list_drafts()]}
        if path == '/api/wiki/export' and method == 'POST':
            if not isinstance(body, dict) or set(body) != {'instance_id'}:
                raise ValueError('Contribution export requires an instance ID')
            instance_id = body['instance_id']
            self.state.status(instance_id)
            from .wiki_knowledge import export_run_findings
            return export_run_findings(self.state.run_dir(instance_id), store_root=self.state.root)
        if path == '/api/wiki/update' and method == 'POST':
            if not isinstance(body, dict) or set(body) - {'revision'}:
                raise ValueError('Wiki update accepts only a knowledge revision')
            from .wiki_knowledge import refresh_cache
            return refresh_cache(revision=body.get('revision'), cache_root=self.state.root / 'wiki-cache')
        contribution = re.fullmatch(r'/api/wiki/contributions/([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})(/submit|/submit-json)?', path)
        if contribution:
            draft_id, action = contribution.groups()
            if action == '/submit' and method == 'POST':
                if not isinstance(body, dict) or set(body) != {'expected_login'}:
                    raise ValueError('Contribution submission requires the displayed GitHub account')
                return self.github.submit(draft_id, expected_login=body['expected_login'])
            if action == '/submit-json' and method == 'POST':
                if body not in (None, {}) and (not isinstance(body, dict) or (set(body) - {'worker_url'})):
                    raise ValueError('Pure JSON contribution submission accepts only an optional worker_url')
                return self.wiki_contributions.submit_pure_json(
                    draft_id,
                    worker_url=(body or {}).get('worker_url') if isinstance(body, dict) else None,
                )
            if not action and method == 'GET':
                return self.wiki_contributions.read(draft_id)
            if not action and method == 'POST':
                return self.wiki_contributions.update(draft_id, body)
            raise KeyError(path)
        if method == 'GET' and path == '/api/bootstrap':
            return self.bootstrap()
        if method == 'GET' and path == '/api/runs':
            return {'runs': self.state.recent()}
        if method == 'GET' and path == '/api/model-settings':
            return self.model_settings.read()
        if method == 'GET' and path == '/api/budget-settings':
            return {'unlimited_budget': bool(self.model_settings.read().get('unlimited_budget', False) or unlimited_budget_from_env())}
        if method == 'GET' and path == '/api/usage-summary':
            return self.state.usage_summary(days=7)
        if method == 'GET' and path == '/api/remote-monitor':
            return self.remote_monitor.status()
        if method == 'GET' and path == '/api/setup/java':
            return self.java_installer.status()
        if method == 'GET' and path == '/api/setup/git':
            return self.git_installer.status()
        if method == 'POST':
            if not isinstance(body, dict):
                raise ValueError(t('请求必须是 JSON 对象。'))
            if path == '/api/model-settings':
                with self._settings_lock:
                    return self.model_settings.save(body)
            if path == '/api/model-settings/probe':
                allowed_probe = {'provider_id', 'base_url', 'api_type', 'api_key'}
                if set(body) - allowed_probe:
                    raise ValueError(t('不支持的连接测试参数。'))
                provider_id = body.get('provider_id')
                supplied_key = body.get('api_key')
                eff_key = supplied_key.strip() if isinstance(supplied_key, str) and supplied_key.strip() else (
                    self.model_settings.resolve_provider_key(provider_id) if isinstance(provider_id, str) and provider_id else None
                )
                return _probe_provider_endpoint(
                    base_url=str(body.get('base_url') or ''),
                    api_type=str(body.get('api_type') or 'openai-compatible'),
                    api_key=eff_key,
                )
            if path == '/api/budget-settings':
                with self._settings_lock:
                    return self.model_settings.save_budget_settings(body)
            if path == '/api/billing-settings':
                with self._settings_lock:
                    return self.model_settings.save_billing_settings(body)
            if path == '/api/billing-settings/fetch-prices':
                allowed_fp = {'models', 'force_refresh'}
                if set(body) - allowed_fp:
                    raise ValueError(t('不支持的单价查询参数。'))
                from .model_pricing import fetch_model_prices
                raw_models = body.get('models')
                if raw_models is None:
                    saved = self.model_settings.read()
                    lookup_items = [
                        {
                            'key': f"{p['id']}/{m['id']}",
                            'provider_id': p['id'],
                            'model_id': m['id'],
                            'base_url': p.get('base_url'),
                            'off_peak_pricing': bool(m.get('off_peak_pricing', False)),
                        }
                        for p in saved.get('providers', [])
                        for m in p.get('models', [])
                    ]
                else:
                    if not isinstance(raw_models, list) or len(raw_models) > 256:
                        raise ValueError(t('单价查询模型列表格式不正确。'))
                    lookup_items = []
                    for entry in raw_models:
                        if not isinstance(entry, dict):
                            raise ValueError(t('单价查询模型列表格式不正确。'))
                        lookup_items.append({
                            'key': str(entry.get('key') or ''),
                            'provider_id': str(entry.get('provider_id') or ''),
                            'model_id': str(entry.get('model_id') or ''),
                            'base_url': str(entry.get('base_url') or '') or None,
                            'off_peak_pricing': bool(entry.get('off_peak_pricing', False)),
                        })
                return fetch_model_prices(lookup_items, force_refresh=bool(body.get('force_refresh', False)))
            if path == '/api/preferences':
                with self._settings_lock:
                    return self.model_settings.save_preferences(body)
            if path == '/api/remote-monitor':
                allowed_rm = {'action', 'host', 'port'}
                if set(body) - allowed_rm:
                    raise ValueError(t('不支持的远程监控参数。'))
                action = body.get('action')
                prefs = self.model_settings.read().get('preferences') or {}
                if action == 'start':
                    host = body.get('host') or prefs.get('remote_monitor_host', '127.0.0.1')
                    port = body.get('port') if 'port' in body else prefs.get('remote_monitor_port', 8740)
                    return self.remote_monitor.start(host=host, port=port)
                if action == 'stop':
                    return self.remote_monitor.stop()
                if action == 'regenerate_token':
                    return self.remote_monitor.regenerate_token()
                raise ValueError(t('不支持的远程监控操作。'))
            if path == '/api/cache/prune':
                if body:
                    raise ValueError(t('缓存清理不接受额外参数。'))
                return self.prune_cache()
            if path == '/api/local-source':
                # Native main process only: excluded from the renderer's API allowlist.
                if set(body) != {'path'}:
                    raise ValueError(t('不支持的本地目录参数。'))
                inspected = inspect_local_source(body['path'], application_root=self.state.root)
                token = uuid.uuid4().hex
                with self._repository_lock:
                    if len(self._local_sources) >= 32:
                        self._local_sources.pop(next(iter(self._local_sources)))
                    self._local_sources[token] = {'path': inspected['path']}
                return {'token': token, 'display_path': inspected['path'], 'name': inspected['name'],
                        'detected': detect_versions(inspected['documents']), **warning_display(inspected['warnings']),
                        'git': git_reason_display(inspected['git'])}
            if path == '/api/local-java':
                # Native main process only: excluded from the renderer's API allowlist.
                return self.configure_local_java(body)
            if path == '/api/local-git':
                # Native main process only: excluded from the renderer's API allowlist.
                return self.configure_local_git(body)
            if path == '/api/local-instances':
                # Native main process only: excluded from the renderer's API allowlist.
                return self.configure_local_instances(body)
            if path == '/api/setup/instances/clear-custom':
                if body:
                    raise ValueError(t('不支持的独立实例目录参数。'))
                from .desktop_state import clear_configured_instances_dir

                clear_configured_instances_dir(self.state.root)
                self.state.refresh_instances_dir()
                self.remote_monitor.set_instances_root(self.state.instances)
                return {
                    'message': t('已恢复默认独立实例目录：{detail}', detail=str(self.state.instances)),
                    'environment': self.environment(),
                }
            if path == '/api/setup/java/start':
                allowed_java = {'scope', 'mirror', 'replace_active'}
                if set(body) - allowed_java or 'scope' not in body:
                    raise ValueError(t('不支持的 Java 安装参数。'))
                replace_active = body.get('replace_active', False)
                if type(replace_active) is not bool:
                    raise ValueError(t('不支持的 Java 安装参数。'))
                started, status = self.java_installer.start(
                    scope=body['scope'],
                    mirror=body.get('mirror', 'auto'),
                    locale=current_language(),
                    replace_active=replace_active,
                )
                msg = t('已开始在后台安装 JDK 21。') if started else t('JDK 21 安装已在后台进行中。')
                return {
                    'started': started,
                    'message': msg,
                    'java_install': status,
                    'environment': self.environment(),
                }
            if path == '/api/setup/java/cancel':
                if body:
                    raise ValueError(t('不支持的 Java 安装参数。'))
                return self.java_installer.cancel()
            if path == '/api/setup/java/clear-custom':
                if body:
                    raise ValueError(t('不支持的 Java 安装参数。'))
                from .java_installer import clear_configured_java_home

                clear_configured_java_home(self.state.root)
                return {
                    'message': t('已清除自定义 JDK 配置，恢复自动检测。'),
                    'environment': self.environment(),
                }
            if path == '/api/setup/git/start':
                allowed_git = {'scope', 'mirror', 'replace_active'}
                if set(body) - allowed_git or 'scope' not in body:
                    raise ValueError(t('不支持的 Git 安装参数。'))
                replace_active = body.get('replace_active', False)
                if type(replace_active) is not bool:
                    raise ValueError(t('不支持的 Git 安装参数。'))
                started, status = self.git_installer.start(
                    scope=body['scope'],
                    mirror=body.get('mirror', 'auto'),
                    locale=current_language(),
                    replace_active=replace_active,
                )
                msg = t('已开始在后台安装便携 Git。') if started else t('便携 Git 安装已在后台进行中。')
                return {
                    'started': started,
                    'message': msg,
                    'git_install': status,
                    'environment': self.environment(),
                }
            if path == '/api/setup/git/cancel':
                if body:
                    raise ValueError(t('不支持的 Git 安装参数。'))
                return self.git_installer.cancel()
            if path == '/api/setup/git/clear-custom':
                if body:
                    raise ValueError(t('不支持的 Git 安装参数。'))
                from .git_installer import clear_configured_git_home, ensure_git_on_path

                clear_configured_git_home(self.state.root)
                if shutil.which is _STDLIB_WHICH:
                    ensure_git_on_path(self.state.root, which_fn=shutil.which)
                return {
                    'message': t('已清除自定义 Git 配置，恢复自动检测。'),
                    'environment': self.environment(),
                }
            if path == '/api/repository':
                if set(body) - {'repository', 'revision'}:
                    raise ValueError(t('Unsupported repository parameters'))
                repository = body.get('repository')
                result = inspect_repository(repository, body.get('revision'), cwd=self.state.root)
                host, owner, name = repository_address(repository)
                selected = revision_name(body.get('revision')) or result.get('default_revision')
                with self._repository_lock:
                    if len(self._repository_cache) >= 32:
                        self._repository_cache.pop(next(iter(self._repository_cache)))
                    self._repository_cache[(host, owner, name, selected)] = {'detected': dict(result['detected']), 'observed_at': time.time()}
                return {**result, **warning_display(result.get('warnings', []))}
            if path == '/api/runs':
                return self.create_run(body)
            if path == '/api/setup':
                return self.setup(body)
        invocation_match = re.fullmatch(r'/api/runs/(desktop-[a-f0-9]{32})/invocations/([A-Za-z0-9_.-]{1,200})', path)
        if invocation_match and method == 'GET':
            return self.state.read_invocation_detail(*invocation_match.groups())
        artifact_match = re.fullmatch(r'/api/runs/(desktop-[a-f0-9]{32})/artifact/([A-Za-z0-9_.-]{1,120})', path)
        if artifact_match and method == 'GET':
            return self.state.read_run_artifact(artifact_match.group(1), artifact_match.group(2))
        attachment_match = re.fullmatch(r'/api/runs/(desktop-[a-f0-9]{32})/chat-attachments/([a-f0-9]{32})', path)
        if attachment_match and method == 'GET':
            return self.state.read_chat_attachment(attachment_match.group(1), attachment_match.group(2))
        match = re.fullmatch(r'/api/runs/(desktop-[a-f0-9]{32})(?:/(chat|cancel|rework))?', path)
        if not match:
            raise KeyError(t('Unknown application endpoint'))
        instance_id, action = match.groups()
        self.state.get(instance_id)
        if method == 'GET' and action is None:
            return localize_run_display(self.state.status(instance_id))
        if method == 'POST' and action == 'chat':
            allowed_chat = {'message', 'images', 'thread_id', 'model_override'}
            if not set(body) <= allowed_chat or not (set(body) & {'message', 'images'}):
                raise ValueError(t('Unsupported lifecycle request'))
            raw_message = body.get('message', '')
            if raw_message is None:
                raw_message = ''
            result = self.state.enqueue_message(
                instance_id,
                raw_message,
                images=body.get('images'),
                thread_id=body.get('thread_id'),
                model_override=body.get('model_override'),
            )
            queued_row = self.state.get_message(result['id'])
            if queued_row and queued_row.get('dispatch_mode') == 'on_demand':
                self._spawn_ondemand_chat(instance_id, result['id'])
            return result
        if method == 'POST' and action == 'rework':
            allowed = {
                'target_ticket_ids',
                'instructions',
                'resume_only',
                'operation_id',
                'additional_seconds',
                'additional_tokens',
                'additional_agent_assignments',
                'unlimited_budget',
            }
            if set(body) - allowed:
                raise ValueError(t('Unsupported lifecycle request'))
            root = self.state.run_dir(instance_id)
            if not (root / 'run.json').is_file():
                raise ValueError(t('实例尚未准备好执行返工或恢复操作。'))
            from .lifecycle import ensure_run_driver_active, submit_rework_or_unblock
            from .native_projection import read_run_snapshot_readonly
            with self._settings_lock:
                has_saved_settings = self.model_settings.path.is_file() and not self.model_settings.path.is_symlink()
                live_model_config = self.model_settings.read().get('model_config') if has_saved_settings else None
                runtime_env = self.model_settings.runtime_environment()
            with FileLock(self.state.root / f'control-{instance_id}.lock'):
                header = read_json(root / 'run.json')
                submit_rework_or_unblock(
                    root,
                    header['run_id'],
                    target_ticket_ids=body.get('target_ticket_ids'),
                    instructions=body.get('instructions'),
                    resume_only=body.get('resume_only', False),
                    reason='desktop operator rework',
                    model_config=live_model_config,
                    operation_id=body.get('operation_id'),
                    additional_seconds=body.get('additional_seconds'),
                    additional_tokens=body.get('additional_tokens'),
                    additional_agent_assignments=body.get('additional_agent_assignments'),
                    unlimited_budget=body.get('unlimited_budget'),
                )
                environment = {**runtime_env, 'MODPORT_DATA_ROOT': str(self.state.root)}
                ensure_run_driver_active(root, header['run_id'], supervisor=self.supervisor, environment=environment)
                header = read_json(root / 'run.json')
                snap = read_run_snapshot_readonly(root, header['run_id'])
                publish_snapshot_safely(header, snap, force=True)
                return localize_run_display(self.state.status(instance_id))
        if method == 'POST' and action == 'cancel' and set(body) == {'confirmed'} and body['confirmed'] is True:
            from .atomic_resource import hold_flock
            from .native_projection import read_run_snapshot_readonly
            from .operations import MigrationOperations
            operations = self.operations or MigrationOperations()
            with FileLock(self.state.root / f'control-{instance_id}.lock'):
                self.state.request_stop(instance_id)
                root = self.state.run_dir(instance_id)
                if not (root / 'run.json').is_file():
                    op_id = self.state.creation_operation_id(instance_id)
                    if op_id:
                        with hold_flock(self.state.root / f'create-{op_id}.lock', blocking=False) as creator_idle:
                            if not creator_idle:
                                return {"id": instance_id, "status": "cancelling"}
                            if not (root / 'run.json').is_file():
                                self.state.abandon_preparation(instance_id)
                                return localize_run_display(self.state.status(instance_id))
                    else:
                        self.state.abandon_preparation(instance_id)
                        return localize_run_display(self.state.status(instance_id))
                header = read_json(root / 'run.json')
                cur_obs = read_run_snapshot_readonly(root, header['run_id'])
                if cur_obs.get('state') != 'succeeded':
                    self.supervisor.suppress_watchdog(instance_id, reason='user_cancelled')
                run = operations.cancel(root, header['run_id'])
                snap_state = (run.snapshot or {}).get('state') if isinstance(run.snapshot, dict) else None
                if snap_state != 'succeeded':
                    self.supervisor.suppress_watchdog(instance_id, reason='user_cancelled')
                    if callable(getattr(self.supervisor, 'stop_driver', None)):
                        try:
                            self.supervisor.stop_driver(instance_id)
                        except Exception:
                            pass
                publish_snapshot_safely(header, run.snapshot, force=True)
                return localize_run_display(self.state.status(instance_id))
        raise ValueError(t('Unsupported lifecycle request'))


class DesktopServer:
    """Compatibility loopback server delegating to the unified FastAPI + Uvicorn ui_server."""

    def __init__(self, address, application, token):
        if address[0] != '127.0.0.1' or not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{64}', token):
            raise ValueError('desktop service requires IPv4 loopback and a random 32-byte token')
        from .ui_server.app import UvicornServerHandle, create_app

        self.application = application
        self.token = token
        app = create_app(mode='desktop', application=application, token=token)

        def _cleanup():
            java_installer = getattr(application, 'java_installer', None)
            if java_installer is not None:
                java_installer.shutdown()
            git_installer = getattr(application, 'git_installer', None)
            if git_installer is not None:
                git_installer.shutdown()
            remote_monitor = getattr(application, 'remote_monitor', None)
            if remote_monitor is not None:
                remote_monitor.stop()
            github = getattr(application, 'github', None)
            if github is not None:
                github.close()

        self._handle = UvicornServerHandle(
            app,
            address[0],
            address[1],
            allow_reuse_address=False,
            install_signals=False,
            on_close=_cleanup,
        )
        self.server_address = self._handle.server_address
        self.server_port = self._handle.server_port

    def _cleanup_application(self):
        application = getattr(self, 'application', None)
        java_installer = getattr(application, 'java_installer', None)
        if java_installer is not None:
            java_installer.shutdown()
        git_installer = getattr(application, 'git_installer', None)
        if git_installer is not None:
            git_installer.shutdown()
        remote_monitor = getattr(application, 'remote_monitor', None)
        if remote_monitor is not None:
            remote_monitor.stop()
        github = getattr(application, 'github', None)
        if github is not None:
            github.close()

    def serve_forever(self, poll_interval=0.25):
        return self._handle.serve_forever(poll_interval=poll_interval)

    def shutdown(self):
        handle = getattr(self, '_handle', None)
        if handle is not None:
            return handle.shutdown()
        return None

    def server_close(self):
        handle = getattr(self, '_handle', None)
        if handle is not None:
            return handle.server_close()
        self._cleanup_application()
        return None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.server_close()


@click.command(
    context_settings={'help_option_names': ['-h', '--help']},
    help='Authenticated ModPort desktop application service',
)
@click.option('--data-root', required=True)
@click.option('--token-stdin', is_flag=True, required=True)
def _cli(data_root: str, token_stdin: bool) -> int:
    from .ui_server.__main__ import main as ui_server_main

    args = ['--mode', 'desktop', '--data-root', data_root]
    if token_stdin:
        args.append('--token-stdin')
    return ui_server_main(args)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        result = _cli.main(args=args, prog_name='modport-desktop-service', standalone_mode=False)
    except click.exceptions.Exit as exc:
        return int(exc.exit_code)
    except click.ClickException as exc:
        exc.show()
        return int(exc.exit_code)
    return 0 if result is None else int(result)


if __name__ == '__main__':
    raise SystemExit(main())
