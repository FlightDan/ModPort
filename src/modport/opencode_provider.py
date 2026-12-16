"""Host-selected provider endpoints for managed OpenCode, without credentials."""
from __future__ import annotations

import os
import json
from pathlib import Path
import re
from collections.abc import Iterator, Mapping, MutableMapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit

from .model_policy import effective_context_policy

EXPECTED_OPENCODE_VERSION = "1.19.6"


def format_agent_failure_detail(snapshot: Mapping[str, Any], fallback: str = "") -> str:
    """Format a structured SDK AgentApp invocation error snapshot with credential redaction."""
    from .telemetry import redact

    res = snapshot.get("result") if isinstance(snapshot, Mapping) else None
    if isinstance(res, Mapping):
        err = res.get("error")
        if isinstance(err, Mapping):
            code = str(err.get("code") or "").strip()
            details = err.get("details") if isinstance(err.get("details"), Mapping) else {}
            exc_type = str(details.get("exception_type") or "").strip()
            msg = redact(str(err.get("message") or "").strip())
            parts = [p for p in (code, exc_type, msg) if p]
            if parts:
                return ": ".join(parts)
        val = res.get("value")
        if isinstance(val, Mapping) and isinstance(val.get("failure"), Mapping):
            fcode = str(val["failure"].get("code") or val["failure"].get("message") or "").strip()
            if fcode:
                return redact(fcode)
    diags = snapshot.get("diagnostics") if isinstance(snapshot, Mapping) else None
    if isinstance(diags, list):
        for item in diags:
            if isinstance(item, Mapping) and str(item.get("message") or "").strip():
                return redact(str(item["message"]).strip())
    return redact(fallback)


class OpenCodeError(RuntimeError):
    """Base error raised for OpenCode invocation failures."""


class OpenCodeResponseError(OpenCodeError):
    """Error raised when OpenCode returns an explicit structured failure."""

    def __init__(self, message: str, *, error: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.error = dict(error or {})


def resolve_model_id(model: str) -> str:
    """Normalize a bare model identifier to OpenCode's provider/model format."""
    cleaned = str(model or "").strip()
    if not cleaned:
        return ""
    if "/" in cleaned:
        return cleaned
    if cleaned in _BAILIAN_MODELS:
        return f"bailian/{cleaned}"
    return f"openai/{cleaned}"


DEFAULT_BAILIAN_BASE_URL = 'https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1'


# Alibaba publishes these limits for deepseek-v4-flash-0731 / deepseek-v4.1-flash.
# Preserve reasoning between tool calls using OpenCode's supported interleaved field.
# https://www.alibabacloud.com/help/en/model-studio/deepseek-v4-1-flash
_BAILIAN_MODELS = {
    'deepseek-v4-flash-0731': {
        'name': 'DeepSeek V4 Flash 0731',
        'limit': {'context': 1_000_000, 'input': 1_000_000, 'output': 393_216},
        'reasoning': True,
        'tool_call': True,
        'interleaved': {'field': 'reasoning_content'},
        'variants': {
            'low': {'reasoningEffort': 'low'},
            'medium': {'reasoningEffort': 'medium'},
            'high': {'reasoningEffort': 'high'},
            'xhigh': {'reasoningEffort': 'xhigh'},
            'max': {'reasoningEffort': 'max'},
        },
    },
    'deepseek-v4.1-flash': {
        'name': 'DeepSeek V4.1 Flash',
        'limit': {'context': 1_000_000, 'input': 1_000_000, 'output': 393_216},
        'reasoning': True,
        'tool_call': True,
        'interleaved': {'field': 'reasoning_content'},
        'variants': {'max': {'reasoningEffort': 'max'}},
    },
}


# The managed proxy serves these model IDs even when OpenCode's downloaded
# provider catalog has not caught up. Pin the limits used by the host prompt
# budget so the model remains discoverable in GET /provider.
_PROXY_MODELS = {
    'gpt-6-astra': {
        'name': 'GPT-6 Astra',
        'limit': {'context': 1_050_000, 'input': 922_000, 'output': 128_000},
        'reasoning': True,
        'variants': {'high': {'reasoningEffort': 'high'}},
    },
    'gpt-6-luna': {
        'name': 'GPT-6 Luna',
        'limit': {'context': 1_050_000, 'input': 922_000, 'output': 128_000},
        'reasoning': True,
        'variants': {'max': {'reasoningEffort': 'max'}},
    },
    'gpt-6-sol': {
        'name': 'GPT-6 Sol',
        'limit': {'context': 1_050_000, 'input': 922_000, 'output': 128_000},
        'reasoning': True,
        'variants': {'high': {'reasoningEffort': 'high'}},
    },
    'gpt-6.1-sol': {
        'name': 'GPT-6.1 Sol',
        'limit': {'context': 1_050_000, 'input': 922_000, 'output': 128_000},
        'reasoning': True,
        'variants': {'medium': {'reasoningEffort': 'medium'}, 'high': {'reasoningEffort': 'high'}},
    },
    'gpt-6.1-terra': {
        'name': 'GPT-6.1 Terra',
        'limit': {'context': 1_050_000, 'input': 922_000, 'output': 128_000},
        'reasoning': True,
        'variants': {
            'low': {'reasoningEffort': 'low'},
            'medium': {'reasoningEffort': 'medium'},
            'high': {'reasoningEffort': 'high'},
            'xhigh': {'reasoningEffort': 'xhigh'},
            'max': {'reasoningEffort': 'max'},
        },
    },
    'gpt-6.2-astra': {
        'name': 'GPT-6.2 Astra',
        'limit': {'context': 1_050_000, 'input': 922_000, 'output': 128_000},
        'reasoning': True,
        'variants': {
            'low': {'reasoningEffort': 'low'},
            'medium': {'reasoningEffort': 'medium'},
            'high': {'reasoningEffort': 'high'},
            'xhigh': {'reasoningEffort': 'xhigh'},
            'max': {'reasoningEffort': 'max'},
        },
    },
    'gpt-6.2-sol': {
        'name': 'GPT-6.2 Sol',
        'limit': {'context': 1_050_000, 'input': 922_000, 'output': 128_000},
        'reasoning': True,
        'variants': {
            'low': {'reasoningEffort': 'low'},
            'medium': {'reasoningEffort': 'medium'},
            'high': {'reasoningEffort': 'high'},
            'xhigh': {'reasoningEffort': 'xhigh'},
            'max': {'reasoningEffort': 'max'},
        },
    },
}


def constrain_provider_context(providers, context):
    """Return OpenCode model overrides without mutating native capabilities."""
    result = deepcopy(dict(providers))
    for provider in result.values():
        for model in provider.get('models', {}).values():
            policy = effective_context_policy(context, model.get('limit'))
            model['limit'] = {
                **model.get('limit', {}), 'context': policy['max_tokens'],
                'input': policy['max_input_tokens'],
                'output': policy['max_output_tokens'],
            }
    return result


def _native_model_limits(provider_id: str, model_id: str, providers: Mapping | None = None) -> Mapping | None:
    """Return declared native limits for ``provider_id/model_id`` if known."""
    source = managed_provider_config() if providers is None else providers
    if isinstance(source, Mapping):
        pcfg = source.get(provider_id)
        if isinstance(pcfg, Mapping):
            models = pcfg.get('models')
            if isinstance(models, Mapping):
                mcfg = models.get(model_id)
                if isinstance(mcfg, Mapping) and isinstance(mcfg.get('limit'), Mapping):
                    return mcfg['limit']
    if provider_id == 'bailian' and model_id in _BAILIAN_MODELS:
        return _BAILIAN_MODELS[model_id].get('limit')
    if provider_id == 'openai' and model_id in _PROXY_MODELS:
        return _PROXY_MODELS[model_id].get('limit')
    return None


def _endpoint(variable: str) -> str | None:
    raw = os.environ.get(variable, '').strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise ValueError(f'{variable} must be an HTTP(S) endpoint without credentials or query')
    return raw.rstrip('/')


DEFAULT_ENV_FILE = ".env"
ENV_FILE_ENV = "MODPORT_ENV_FILE"
PROVIDER_ENV_FILE_KEYS = frozenset({
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_ORG_ID",
    "OPENAI_ORGANIZATION",
    "OPENAI_PROJECT_ID",
    "OPENAI_PROJECT",
    "BAILIAN_BASE_URL",
    "BAILIAN_API_KEY",
    "DASHSCOPE_API_KEY",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_BASE_URL",
    "OPENROUTER_API_KEY",
    "GROQ_BASE_URL",
    "GROQ_API_KEY",
    "XAI_BASE_URL",
    "XAI_API_KEY",
    "MISTRAL_BASE_URL",
    "MISTRAL_API_KEY",
    "MODPORT_DESKTOP_PROVIDER_CONFIG",
})


def _is_provider_env_file_key(key: str) -> bool:
    if key in PROVIDER_ENV_FILE_KEYS:
        return True
    from .desktop_model_settings import provider_environment_key
    return provider_environment_key(key)


def parse_provider_env_file(path: str | Path) -> dict[str, str]:
    """Parse provider endpoint/credential variables from a local git-ignored `.env` file."""
    target = Path(path).expanduser()
    if target.is_symlink() or not target.is_file():
        return {}
    raw = target.read_bytes()
    if len(raw) > 65_536:
        raise ValueError("Provider env file exceeds its 64 KiB size limit")
    text = raw.decode("utf-8")
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        if "=" not in stripped:
            continue
        key, raw_val = stripped.split("=", 1)
        key = key.strip()
        if not _is_provider_env_file_key(key):
            continue
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
            raise ValueError(f"Invalid control character in provider env key {key}")
        if val:
            values[key] = val
    return values


def resolve_provider_env_file(
    path: str | Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """Locate the independent git-ignored provider credentials file (`.env` or `MODPORT_ENV_FILE`)."""
    env = os.environ if environ is None else environ
    if path is not None:
        candidate = Path(path).expanduser()
        return candidate if candidate.is_file() and not candidate.is_symlink() else None
    if ENV_FILE_ENV in env:
        configured = env.get(ENV_FILE_ENV, "").strip()
        if not configured:
            return None
        candidate = Path(configured).expanduser()
        return candidate if candidate.is_file() and not candidate.is_symlink() else None
    for candidate in (Path.cwd() / DEFAULT_ENV_FILE, Path(__file__).resolve().parents[2] / DEFAULT_ENV_FILE):
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


def load_provider_env_file(
    path: str | Path | None = None,
    *,
    environ: MutableMapping[str, str] | None = None,
    override: bool = False,
) -> dict[str, str]:
    """Load provider credentials/endpoints from a git-ignored `.env` file into ``environ``."""
    target_env = os.environ if environ is None else environ
    resolved = resolve_provider_env_file(path, environ=target_env)
    if resolved is None:
        return {}
    parsed = parse_provider_env_file(resolved)
    loaded: dict[str, str] = {}
    for key, value in parsed.items():
        if override or not str(target_env.get(key) or "").strip():
            target_env[key] = value
            loaded[key] = value
    return loaded


def openai_provider_config() -> dict:
    """Return a host-selected endpoint without embedding provider credentials."""
    endpoint = _endpoint('OPENAI_BASE_URL')
    if endpoint is None:
        return {}
    options: dict = {'baseURL': endpoint}
    if os.environ.get('OPENAI_API_KEY', '').strip():
        options['apiKey'] = '{env:OPENAI_API_KEY}'
    return {'openai': {
        'env': ['OPENAI_API_KEY'],
        'options': options,
        'models': deepcopy(_PROXY_MODELS),
    }}


def bailian_provider_config() -> dict:
    """Use the private host environment or configured default endpoint for Bailian, without embedding credentials."""
    endpoint = _endpoint('BAILIAN_BASE_URL') or DEFAULT_BAILIAN_BASE_URL
    options: dict = {'baseURL': endpoint}
    if os.environ.get('BAILIAN_API_KEY', '').strip():
        options['apiKey'] = '{env:BAILIAN_API_KEY}'
    return {'bailian': {
        'npm': '@ai-sdk/openai-compatible',
        'name': 'Alibaba Bailian',
        'env': ['BAILIAN_API_KEY'],
        'options': options,
        'models': deepcopy(_BAILIAN_MODELS),
    }}


def managed_provider_config(env: Mapping[str, str] | None = None) -> dict:
    """Expose both authorized providers to a single managed assignment."""
    from .desktop_model_settings import (MAX_SETTINGS_BYTES, PROVIDER_CONFIG_ENV,
                                         provider_key_environment, validate_providers)
    eff_env = os.environ if env is None else {**os.environ, **{str(k): str(v) for k, v in env.items()}}
    configured = eff_env.get(PROVIDER_CONFIG_ENV)
    if configured is not None:
        if len(configured.encode('utf-8')) > MAX_SETTINGS_BYTES:
            raise ValueError('Desktop provider configuration exceeds its size limit')
        try:
            providers = validate_providers(json.loads(configured))
        except (TypeError, ValueError) as error:
            raise ValueError('Invalid desktop provider configuration') from error
        result = {}
        for provider in providers:
            credential = provider_key_environment(provider['id'])
            options = {'baseURL': provider['base_url']}
            # An absent key leaves local/no-auth endpoints and existing OpenCode
            # OAuth logins available; never manufacture placeholder credentials.
            if eff_env.get(credential):
                options['apiKey'] = '{env:' + credential + '}'
            elif provider['api_type'] == 'openai' and provider['id'] != 'openai':
                # The OpenAI SDK falls back to OPENAI_API_KEY only when its
                # apiKey option is absent. A custom endpoint must never inherit
                # another provider's credential; an explicit empty key blocks
                # that fallback without inventing authentication.
                options['apiKey'] = ''
            models = {}
            for model in provider['models']:
                efforts = model['reasoning_efforts']
                row = {'name': model['id'], 'limit': {
                    'context': model['context_window'],
                    'input': max(1, model['context_window'] - model['max_output_tokens']),
                    'output': model['max_output_tokens']},
                    'reasoning': bool(efforts), 'tool_call': True,
                    'variants': {effort: {'reasoningEffort': effort}
                                 for effort in efforts} if efforts else {'none': {}}}
                known = _BAILIAN_MODELS.get(model['id'], {})
                if provider['api_type'] == 'openai-compatible' and 'interleaved' in known:
                    row['interleaved'] = deepcopy(known['interleaved'])
                models[model['id']] = row
            result[provider['id']] = {
                'npm': (
                    '@ai-sdk/anthropic'
                    if provider['api_type'] == 'anthropic'
                    else ('@ai-sdk/openai' if provider['api_type'] == 'openai' else '@ai-sdk/openai-compatible')
                ),
                'name': provider['name'], 'env': [credential],
                'options': options, 'models': models}
        return result
    return {**openai_provider_config(), **bailian_provider_config()}


def _parse_error_json_body(raw: str) -> Any:
    trimmed = raw.strip()
    if trimmed.startswith("data:"):
        trimmed = trimmed[5:].strip()
    try:
        return json.loads(trimmed)
    except ValueError:
        brace = trimmed.find("{")
        if brace >= 0:
            try:
                parsed, _ = json.JSONDecoder().raw_decode(trimmed[brace:])
                return parsed
            except ValueError:
                return None
        return None


_QUOTA_ERROR_CODES = frozenset({
    'insufficient_quota',
    'insufficientbalance',
    'insufficient_balance',
    'quota_exceeded',
    'exceeded_quota',
    'usage_not_included',
    'arrearage',
    'allocationquota',
    'billing_hard_limit_reached',
    'billing_not_active',
    'credit_balance_too_low',
    'payment_required',
    'plan_limit_exceeded',
    'monthly_limit_exceeded',
    'daily_limit_exceeded',
    'token_quota_exceeded',
})

_QUOTA_TEXT_MARKERS = (
    'insufficient_quota',
    'insufficient quota',
    'quota_exceeded',
    'quota exceeded',
    'quota has been exhausted',
    'quota exhausted',
    'quota is exhausted',
    'quota will reset at',
    'exceeded your current quota',
    'exceeded your quota',
    'exhausted your monthly',
    'exhausted your quota',
    '1-month quota',
    'monthly quota',
    'daily quota',
    'weekly quota',
    'token-plan',
    'out of quota',
    'no remaining quota',
    'remaining quota is 0',
    'quota depleted',
    'insufficientbalance',
    'insufficient_balance',
    'insufficient balance',
    'account balance is insufficient',
    'balance is not enough',
    'credit balance is too low',
    'out of credits',
    'credits exhausted',
    'billing_hard_limit',
    'billing hard limit',
    'hard limit reached',
    'arrearage',
    'account overdue',
    'in arrears',
    'allocationquota',
    'usage_not_included',
    'free tier exhausted',
    'free tier only',
    'plan limit reached',
    'usage limit reached',
    '额度已耗尽',
    '额度耗尽',
    '额度已用完',
    '额度用完',
    '额度不足',
    '配额已耗尽',
    '配额耗尽',
    '配额已用完',
    '配额用完',
    '配额不足',
    '余额不足',
    '免费额度已用完',
    '免费额度用完',
    '免费额度已耗尽',
    '套餐额度已用完',
    '套餐已耗尽',
    '套餐额度不足',
    '已欠费',
    '账户欠费',
    '账号欠费',
    '欠费',
    '超出配额',
    '超过配额',
    '超出额度',
    '超过额度',
    '用量已达上限',
    '额度已达上限',
    '配额已达上限',
)


def is_quota_exhausted_text(text: str) -> bool:
    """Return True when an error text unambiguously reports account/plan quota exhaustion."""
    if not isinstance(text, str) or not text:
        return False
    from dispatcher_sdk.agents._context import is_hard_quota_exhausted
    if is_hard_quota_exhausted(text):
        return True
    lower = text.casefold()
    return any(marker in lower for marker in _QUOTA_TEXT_MARKERS)


def is_quota_exhausted_error(error: Any) -> bool:
    """Return True when an error object, HTTP status/body, or message indicates quota exhaustion."""
    if error is None:
        return False
    if provider_failure_kind(error) == 'provider_quota':
        return True
    return is_quota_exhausted_text(str(error))


ACTIVE_CHAT_IMAGES: ContextVar[tuple[dict[str, Any], ...]] = ContextVar(
    "modport_active_chat_images", default=()
)
ACTIVE_CHAT_USE_LIVE_SETTINGS: ContextVar[bool] = ContextVar(
    "modport_active_chat_use_live_settings", default=False
)


@contextmanager
def bind_chat_multimodal_context(
    *,
    images: Sequence[Mapping[str, Any]] = (),
    use_live_settings: bool = False,
) -> Iterator[None]:
    """Bind per-invocation Supervisor chat images and live-settings lookup without mutating os.environ."""
    img_tuple = tuple(dict(item) for item in images if isinstance(item, Mapping))
    tok_imgs = ACTIVE_CHAT_IMAGES.set(img_tuple)
    tok_live = ACTIVE_CHAT_USE_LIVE_SETTINGS.set(bool(use_live_settings))
    try:
        yield
    finally:
        ACTIVE_CHAT_IMAGES.reset(tok_imgs)
        ACTIVE_CHAT_USE_LIVE_SETTINGS.reset(tok_live)


_MULTIMODAL_UNSUPPORTED_MARKERS = (
    "unknown variant `image_url`",
    "unknown variant 'image_url'",
    'unknown variant "image_url"',
    "unknown variant `image`",
    "unknown variant 'image'",
    'unknown variant "image"',
    "image_url is only supported",
    "image_url is not supported",
    "image_url not supported",
    "does not support image",
    "doesn't support image",
    "do not support image",
    "not support image",
    "does not support vision",
    "doesn't support vision",
    "vision is not supported",
    "vision not supported",
    "vision is not enabled",
    "not a vision model",
    "non-vision",
    "does not support multimodal",
    "doesn't support multimodal",
    "multimodal is not supported",
    "multimodal not supported",
    "multimodal input is not supported",
    "not a multimodal model",
    "not multimodal",
    "image input is not supported",
    "image input not supported",
    "image inputs are not supported",
    "image inputs not supported",
    "images are not supported",
    "no endpoints found that support image",
    "cannot read images",
    "cannot process images",
    "cannot accept images",
    "unable to process images",
    "unable to read images",
    "only supports text",
    "only support text",
    "text-only model",
    "text only model",
    "unsupported content type",
    "invalid content type",
    "unsupported content block",
    "unknown block type",
    "content must be a string",
    "content field must be a string",
    "expected a string",
    "expected string, received array",
    "input should be a valid string",
    "missing mmproj",
    "mmproj",
    "不支持图片",
    "不支持图像",
    "不支持多模态",
    "不支持视觉",
    "非视觉模型",
    "非多模态",
    "仅支持文本",
    "不支持传入图片",
    "不支持图像输入",
    "不支持图片输入",
    "未开启视觉",
    "模型不支持图",
)

_IMAGE_PAYLOAD_ONLY_ERROR_MARKERS = (
    "image exceeds",
    "image is too large",
    "image size exceeds",
    "maximum image size",
    "image too large",
    "invalid base64",
    "corrupt image",
    "image dimensions",
    "too many images",
)

_IMAGE_TOPIC_TERMS = (
    "image_url",
    "image",
    "vision",
    "multimodal",
    "multi-modal",
    "图片",
    "图像",
    "多模态",
    "视觉",
)

_UNSUPPORTED_CAPABILITY_TERMS = (
    "not support",
    "unsupported",
    "doesn't support",
    "does not support",
    "not allowed",
    "expected `text`",
    "expected 'text'",
    "expected text",
    "not enabled",
    "cannot ",
    "unable to",
    "不支持",
    "不允许",
    "仅支持文本",
)


def _collect_error_texts_and_codes(error: Any) -> tuple[str, set[str]]:
    parts: list[str] = []
    codes: set[str] = set()
    seen: set[int] = set()
    stack: list[Any] = [error]
    while stack:
        cur = stack.pop()
        if cur is None:
            continue
        oid = id(cur)
        if oid in seen:
            continue
        seen.add(oid)
        if isinstance(cur, str):
            if cur.strip():
                parts.append(cur)
            continue
        if isinstance(cur, Mapping):
            raw_code = cur.get("code")
            if isinstance(raw_code, str) and raw_code.strip():
                codes.add(raw_code.strip().casefold())
            try:
                parts.append(json.dumps(dict(cur), ensure_ascii=False, default=str))
            except Exception:
                parts.append(str(cur))
            continue
        raw_code = getattr(cur, "code", None)
        if isinstance(raw_code, str) and raw_code.strip():
            codes.add(raw_code.strip().casefold())
        details = getattr(cur, "details", None)
        if details is not None:
            stack.append(details)
        if isinstance(cur, BaseException):
            txt = str(cur)
            if txt.strip():
                parts.append(txt)
            if cur.__cause__ is not None:
                stack.append(cur.__cause__)
            if cur.__context__ is not None:
                stack.append(cur.__context__)
            nested_errs = getattr(cur, "errors", None)
            if isinstance(nested_errs, list):
                stack.extend(nested_errs[-4:])
        else:
            parts.append(str(cur))
    return "\n".join(parts), codes


def is_multimodal_unsupported_error(error: Any, *, has_images: bool = True) -> bool:
    """Return True when an upstream model error indicates the selected model lacks image/multimodal support."""
    if error is None:
        return False
    combined, codes = _collect_error_texts_and_codes(error)
    if "multimodal_unsupported" in codes:
        return True
    if not has_images:
        return False
    lower = combined.casefold()
    if not lower.strip():
        return False
    if is_quota_exhausted_error(error) or is_quota_exhausted_text(lower):
        return False
    failure_kind = provider_failure_kind(error)
    if failure_kind in {
        "provider_authentication",
        "provider_rate_limit",
        "provider_unavailable",
        "provider_protocol_error",
        "provider_quota",
    }:
        return False
    if any(
        tok in lower
        for tok in (
            "context_length_exceeded",
            "maximum context length",
            "prompt is too long",
            "too many tokens",
        )
    ):
        return False
    if any(marker in lower for marker in _MULTIMODAL_UNSUPPORTED_MARKERS):
        return True
    if any(marker in lower for marker in _IMAGE_PAYLOAD_ONLY_ERROR_MARKERS):
        return False
    if any(topic in lower for topic in _IMAGE_TOPIC_TERMS) and any(
        term in lower for term in _UNSUPPORTED_CAPABILITY_TERMS
    ):
        return True
    return False


def _inject_multimodal_images(
    messages: Sequence[Mapping[str, Any]],
    images: Sequence[Mapping[str, Any]],
    *,
    wire: str,
) -> list[dict[str, Any]]:
    """Attach multimodal image blocks to the initial Supervisor chat user message for the target wire protocol."""
    copied = [dict(m) for m in messages]
    if not images:
        return copied
    image_blocks: list[dict[str, Any]] = []
    for img in images:
        mime = str(img.get("mime_type") or "").strip()
        b64 = str(img.get("base64") or "").strip()
        if not mime or not b64:
            continue
        if wire == "anthropic":
            image_blocks.append({
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": mime,
                    "data": b64,
                },
            })
        else:
            image_blocks.append({
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{b64}"},
            })
    if not image_blocks:
        return copied
    target_idx: int | None = None
    for idx, msg in enumerate(copied):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str) and '"desktop_chat"' in content:
            target_idx = idx
            break
        if target_idx is None:
            target_idx = idx
    if target_idx is None:
        return copied
    msg = dict(copied[target_idx])
    content = msg.get("content")
    if isinstance(content, list):
        blocks = [dict(b) if isinstance(b, Mapping) else {"type": "text", "text": str(b)} for b in content]
    else:
        text = str(content or "").strip() or "Please inspect the attached image(s)."
        blocks = [{"type": "text", "text": text}]
    msg["content"] = [*blocks, *image_blocks]
    copied[target_idx] = msg
    return copied


def _classify_http_status_and_body(status: Any, body: Any) -> str | None:
    raw_text = str(body or '').casefold() if isinstance(body, str) and len(body) <= 65_536 else ''
    if isinstance(body, str) and len(body) <= 65_536:
        body = _parse_error_json_body(body)
    body_error = body.get('error', body) if isinstance(body, Mapping) else None
    raw_code = body_error.get('code') if isinstance(body_error, Mapping) else None
    code = raw_code.casefold() if isinstance(raw_code, str) else ''
    raw_type = body_error.get('type') if isinstance(body_error, Mapping) else None
    err_type = raw_type.casefold() if isinstance(raw_type, str) else ''
    raw_msg = body_error.get('message') if isinstance(body_error, Mapping) else None
    msg = raw_msg.casefold() if isinstance(raw_msg, str) else ''
    if not raw_text and msg:
        raw_text = msg
    if code == 'context_length_exceeded' or err_type == 'context_length_exceeded':
        return None
    if (
        code in _QUOTA_ERROR_CODES
        or code.startswith('allocationquota.')
        or err_type in _QUOTA_ERROR_CODES
        or is_quota_exhausted_text(msg)
        or is_quota_exhausted_text(raw_text)
    ):
        return 'provider_quota'
    if code in {'invalid_api_key', 'invalidapikey', 'apikeyinvalid', 'authentication_error', 'unauthorized'} or err_type == 'authentication_error':
        return 'provider_authentication'
    if code in {'model_not_found', 'modelnotfound', 'model_not_available'}:
        return 'model_unavailable'
    if code in {'rate_limit_exceeded', 'ratelimitexceeded', 'throttling'} or code.startswith('throttling.'):
        return 'provider_rate_limit'
    if code in {'server_is_overloaded', 'server_error', 'service_unavailable', 'overloaded_error', 'internal_error'} or err_type in {'server_error', 'overloaded_error'}:
        return 'provider_unavailable'
    if code in {'invalid_prompt', 'invalid_request_error', 'content_filter', 'content_policy_violation', 'invalidparameter'} or err_type == 'invalid_request_error':
        return 'provider_invalid_request'
    if type(status) is not int:
        return None
    if status == 402:
        return 'provider_quota'
    if status in {401, 403}:
        return 'provider_authentication'
    if status == 404:
        return 'model_unavailable'
    if status == 429:
        return 'provider_rate_limit'
    if status in {408, 409, 500, 502, 503, 504}:
        return 'provider_unavailable'
    if status in {400, 422}:
        return 'provider_invalid_request'
    return None


def provider_failure_kind(error) -> str | None:
    """Classify definitive provider unavailability, never generic retryability.

    The caller owns once-only fallback, response/tool settlement, durable model
    selection and the original assignment deadline. Local HTTP failures,
    cancellation, transport disconnects and ambiguous timeouts are excluded.
    A model response's ``isRetryable`` alone is insufficient authorization.
    """
    from dispatcher_sdk.core.errors import AdapterError, AdapterUnavailableError

    if isinstance(error, str):
        matched = re.search(r'\bLLM HTTP (\d+):\s*(.*)', error, flags=re.DOTALL)
        if matched:
            return _classify_http_status_and_body(int(matched.group(1)), matched.group(2))
        stream_matched = re.search(r'\bLLM provider error:\s*(.*)', error, flags=re.DOTALL)
        if stream_matched:
            return _classify_http_status_and_body(None, stream_matched.group(1)) or 'provider_unavailable'
        if re.search(r'\b(?:llm_protocol_error|llm_incomplete_response)\b', error, flags=re.IGNORECASE):
            return 'provider_protocol_error'
        if re.search(r'\bmissing credentials for provider\b', error, flags=re.IGNORECASE):
            return 'provider_authentication'
        if is_quota_exhausted_text(error):
            return 'provider_quota'
        return None
    if isinstance(error, BaseException) and not isinstance(error, (AdapterError, AdapterUnavailableError, OpenCodeError)):
        seen: set[int] = set()
        cur: BaseException | None = error
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            errs = getattr(cur, 'errors', None)
            if isinstance(errs, list) and errs and isinstance(errs[-1], BaseException):
                nested = provider_failure_kind(errs[-1])
                if nested is not None:
                    return nested
            if isinstance(cur, (AdapterError, AdapterUnavailableError)):
                error = cur
                break
            cur = cur.__cause__ or cur.__context__
    if isinstance(error, AdapterUnavailableError) and getattr(error, 'code', None) == 'missing_credentials':
        return 'provider_authentication'
    if isinstance(error, AdapterError):
        err_code = getattr(error, 'code', None)
        if err_code in {'llm_protocol_error', 'llm_incomplete_response'}:
            return 'provider_protocol_error'
        details = getattr(error, 'details', None)
        if isinstance(details, Mapping) and details.get('error') is not None:
            raw_status = details.get('status') if details.get('status') is not None else details.get('status_code')
            detail_err = details.get('error')
            classified = _classify_http_status_and_body(
                raw_status,
                {'error': detail_err} if isinstance(detail_err, Mapping) else detail_err,
            )
            if classified is not None:
                return classified
        if err_code == 'llm_provider_error':
            stream_matched = re.search(r'\bLLM provider error:\s*(.*)', str(error), flags=re.DOTALL)
            payload = stream_matched.group(1) if stream_matched else str(error)
            return _classify_http_status_and_body(None, payload) or 'provider_unavailable'
        if err_code in {'llm_http_error', 'failed'}:
            return provider_failure_kind(str(error))
        return None
    if type(error) is OpenCodeError:
        # These are the exact discovery failures from require_model(), before
        # any model turn is dispatched. Unsupported variants are configuration
        # errors and intentionally retain their original failure.
        message = str(error)
        if re.fullmatch(r"OpenCode provider '[^']+' is not connected", message):
            return 'provider_not_connected'
        if re.fullmatch(r'OpenCode model [^\s]+ is unavailable', message):
            return 'model_unavailable'
        return None
    if isinstance(error, OpenCodeResponseError):
        error = error.error
    if isinstance(error, BaseException):
        return provider_failure_kind(str(error))
    if not isinstance(error, Mapping):
        return None
    name = error.get('name')
    data = error.get('data')
    if not isinstance(data, Mapping):
        return None
    if name == 'ProviderAuthError':
        return 'provider_authentication'
    if name != 'APIError':
        return None
    return _classify_http_status_and_body(data.get('statusCode'), data.get('responseBody'))


def is_non_transient_provider_failure(kind: str | None, error: Any = None) -> bool:
    """Return True when a classified provider failure cannot be resolved by short retries."""
    if kind in {
        'provider_authentication',
        'model_unavailable',
        'provider_not_connected',
        'provider_invalid_request',
        'provider_quota',
    }:
        return True
    if error is not None and is_quota_exhausted_text(str(error)):
        return True
    return False


def _sanitize_reasoning_effort(reasoning: str | None) -> str | None:
    if not isinstance(reasoning, str) or not reasoning.strip():
        return None
    return reasoning.strip()


def _sanitize_messages_for_wire(messages) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for raw in messages or ():
        if not isinstance(raw, Mapping):
            continue
        msg = dict(raw)
        role = str(msg.get('role') or '')
        content = msg.get('content')
        if role == 'assistant':
            if (
                not msg.get('tool_calls')
                and not msg.get('thinking_blocks')
                and (content is None or (isinstance(content, str) and not content.strip()))
            ):
                rc = msg.get('reasoning_content')
                msg['content'] = rc.strip() if isinstance(rc, str) and rc.strip() else '[empty assistant turn]'
        elif role in {'system', 'user', 'tool'}:
            if content is None or (isinstance(content, str) and content == ''):
                msg['content'] = '[empty]'
            elif isinstance(content, list) and not content:
                msg['content'] = [{'type': 'text', 'text': '[empty]'}]
        sanitized.append(msg)
    return sanitized


def _validate_model_turn_response(resp: Any) -> str | None:
    if isinstance(resp, Mapping):
        return None
    if resp is None:
        return 'empty model turn response'
    tool_calls = getattr(resp, 'tool_calls', None) or ()
    for tc in tool_calls:
        args = tc.get('arguments') if isinstance(tc, Mapping) else getattr(tc, 'arguments', None)
        if isinstance(args, Mapping) and '_raw' in args and len(args) == 1:
            return 'truncated tool_call JSON arguments (_raw)'
    if not tool_calls:
        txt = getattr(resp, 'text', None)
        rc = getattr(resp, 'reasoning_content', None)
        tb = getattr(resp, 'thinking_blocks', None)
        stop = str(getattr(resp, 'stop_reason', '') or '')
        if (
            (txt is None or (isinstance(txt, str) and not txt.strip()))
            and (rc is None or (isinstance(rc, str) and not rc.strip()))
            and not tb
            and stop not in {'max_tokens', 'length'}
        ):
            return f'empty assistant turn without tool_calls (stop_reason={stop})'
    return None


class ModPortModelClient:
    """In-process dispatcher-sdk ModelClient backed by ModPort provider and context policy."""

    def __init__(
        self,
        *,
        model_policy: Mapping[str, Any] | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        default_timeout: float = 120.0,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._model_policy = dict(model_policy or {})
        self._base_url = base_url
        self._api_key = api_key
        self._default_timeout = float(default_timeout)
        self._env: dict[str, str] | None = (
            {str(k): str(v) for k, v in env.items()} if env is not None else None
        )

    @staticmethod
    def _resolve_option_api_key(
        options: Mapping[str, Any],
        env_names: list[str] | tuple[str, ...],
        *,
        env: Mapping[str, str] | None = None,
    ) -> str | None:
        eff_env = os.environ if env is None else {**os.environ, **dict(env)}
        if 'apiKey' in options:
            raw_key = options.get('apiKey')
            if isinstance(raw_key, str):
                env_match = re.fullmatch(r'\{env:([A-Za-z_][A-Za-z0-9_]*)\}', raw_key.strip())
                if env_match:
                    val = eff_env.get(env_match.group(1), '').strip()
                    return val if val else None
                return raw_key.strip()
            if raw_key is None:
                return None
        for var_name in env_names:
            val = eff_env.get(str(var_name), '').strip()
            if val:
                return val
        return None

    def _resolve_live_desktop_target(
        self,
        provider: str,
        model_id: str,
    ) -> tuple[str | None, str | None, str, int | None] | None:
        data_root = (
            (self._env.get("MODPORT_DATA_ROOT", "") if self._env is not None else "")
            or os.environ.get("MODPORT_DATA_ROOT", "")
        ).strip()
        if not data_root:
            return None
        settings_file = Path(data_root) / "model-settings" / "settings.json"
        if not settings_file.is_file() or settings_file.is_symlink():
            return None
        try:
            from .desktop_model_settings import ModelSettingsStore

            store = ModelSettingsStore(data_root)
            cfg = store.read()
            for item in cfg.get("providers") or ():
                if not isinstance(item, Mapping) or item.get("id") != provider:
                    continue
                base_url = str(item.get("base_url") or "").strip().rstrip("/")
                if not base_url:
                    return None
                api_type = str(item.get("api_type") or "openai-compatible")
                wire = "anthropic" if api_type == "anthropic" else "openai"
                key = (
                    self._api_key
                    if self._api_key is not None
                    else store.resolve_provider_key(provider)
                )
                max_out: int | None = None
                for m in item.get("models") or ():
                    if isinstance(m, Mapping) and m.get("id") == model_id:
                        raw_out = m.get("max_output_tokens")
                        if isinstance(raw_out, int) and raw_out > 0:
                            max_out = raw_out
                        break
                return base_url, key, f"{wire}/{model_id}", max_out
        except Exception:
            return None
        return None

    def _resolve_model_target(self, model: str) -> tuple[str | None, str | None, str, int | None]:
        from dispatcher_sdk.agents.model_client import parse_model_spec

        provider, model_id = parse_model_spec(model)
        if self._base_url is not None:
            return self._base_url.rstrip('/'), self._api_key, model, None
        if ACTIVE_CHAT_USE_LIVE_SETTINGS.get():
            live_target = self._resolve_live_desktop_target(provider, model_id)
            if live_target is not None:
                return live_target
        catalog = managed_provider_config(env=self._env)
        p_cfg = catalog.get(provider)
        if not isinstance(p_cfg, Mapping):
            return None, self._api_key, model, None
        options = p_cfg.get('options') or {}
        base_url = options.get('baseURL')
        if not isinstance(base_url, str) or not base_url.strip():
            return None, self._api_key, model, None
        key = (
            self._api_key
            if self._api_key is not None
            else self._resolve_option_api_key(options, p_cfg.get('env') or (), env=self._env)
        )
        wire = 'anthropic' if provider == 'anthropic' or p_cfg.get('npm') == '@ai-sdk/anthropic' else 'openai'
        models = p_cfg.get('models') or {}
        model_meta = models.get(model_id) or {}
        limit = model_meta.get('limit') or {}
        cfg_max_out = limit.get('output')
        max_out = int(cfg_max_out) if isinstance(cfg_max_out, int) and cfg_max_out > 0 else None
        return base_url.rstrip('/'), key, f'{wire}/{model_id}', max_out

    def _effective_context_limits(self, model: str) -> dict[str, Any]:
        normalized = resolve_model_id(model or '').split('#', 1)[0]
        provider_id, sep, model_id = normalized.partition('/')
        native_limits = _native_model_limits(provider_id, model_id) if (sep and provider_id and model_id) else None
        raw_ctx = self._model_policy.get('context') if isinstance(self._model_policy, Mapping) else None
        return effective_context_policy(raw_ctx, native_limits)

    def complete_turn(
        self,
        messages,
        tools,
        *,
        model: str,
        reasoning: str | None = None,
        timeout_seconds: float | None = None,
        max_output_tokens: int | None = None,
        cancel_check=None,
    ):
        from dispatcher_sdk.agents._context import (
            compact_messages_for_budget,
            estimate_messages_tokens,
            is_context_length_error,
            is_hard_quota_exhausted,
        )
        from dispatcher_sdk.agents.model_client import StdlibSSEClient, _RetryableStreamError, parse_model_spec
        from dispatcher_sdk.core.errors import AdapterError

        class _HardQuotaGuardedSSEClient(StdlibSSEClient):
            def _open_stream(self, full_url, headers, payload, timeout):
                try:
                    return super()._open_stream(full_url, headers, payload, timeout)
                except _RetryableStreamError as retry_exc:
                    if is_quota_exhausted_error(retry_exc.cause):
                        raise retry_exc.cause from None
                    raise

            def _stream_openai(self, *args, **kwargs):
                try:
                    return super()._stream_openai(*args, **kwargs)
                except _RetryableStreamError as retry_exc:
                    if is_quota_exhausted_error(retry_exc.cause):
                        raise retry_exc.cause from None
                    raise

            def _stream_anthropic(self, *args, **kwargs):
                try:
                    return super()._stream_anthropic(*args, **kwargs)
                except _RetryableStreamError as retry_exc:
                    if is_quota_exhausted_error(retry_exc.cause):
                        raise retry_exc.cause from None
                    raise

        base_url, api_key, wire_model, cfg_max_out = self._resolve_model_target(model)
        eff_ctx = self._effective_context_limits(model)
        policy_max_out = int(eff_ctx.get('max_output_tokens') or 32_000)
        if max_output_tokens is not None:
            eff_max_out = int(max_output_tokens)
        elif cfg_max_out is not None:
            eff_max_out = min(int(cfg_max_out), max(32_000, policy_max_out))
        else:
            eff_max_out = policy_max_out
        eff_reasoning = _sanitize_reasoning_effort(reasoning)
        max_in = int(eff_ctx['max_input_tokens'])
        reserved = int((eff_ctx.get('compaction') or {}).get('reserved_tokens', 20_000))
        if estimate_messages_tokens(messages, tools) > max_in:
            bounded_messages, _ = compact_messages_for_budget(
                messages,
                max_input_tokens=max_in,
                reserved_tokens=reserved,
                tools=tools,
            )
        else:
            bounded_messages = list(messages)
        wire_messages = _sanitize_messages_for_wire(bounded_messages)
        orig_provider, _ = parse_model_spec(model)
        wire_provider, _ = parse_model_spec(wire_model)
        active_images = ACTIVE_CHAT_IMAGES.get()
        if active_images:
            wire_messages = _inject_multimodal_images(wire_messages, active_images, wire=wire_provider)
        sse_api_key = "" if (api_key is None and orig_provider != wire_provider) else api_key
        client = _HardQuotaGuardedSSEClient(base_url=base_url, api_key=sse_api_key, default_timeout=self._default_timeout)

        def _invoke_with_protocol_guard(turn_messages):
            last_proto_err: AdapterError | None = None
            for proto_attempt in range(2):
                try:
                    resp = client.complete_turn(
                        turn_messages,
                        tools,
                        model=wire_model,
                        reasoning=eff_reasoning,
                        timeout_seconds=timeout_seconds,
                        max_output_tokens=eff_max_out,
                        cancel_check=cancel_check,
                    )
                except AdapterError as adapter_exc:
                    if active_images and is_multimodal_unsupported_error(adapter_exc, has_images=True):
                        raw_details = getattr(adapter_exc, "details", None)
                        merged_details = dict(raw_details) if isinstance(raw_details, Mapping) else {}
                        merged_details["code"] = "multimodal_unsupported"
                        merged_details["model"] = model
                        raise AdapterError(
                            str(adapter_exc),
                            code="multimodal_unsupported",
                            details=merged_details,
                        ) from adapter_exc
                    if is_quota_exhausted_error(adapter_exc):
                        msg = str(adapter_exc)
                        if not is_hard_quota_exhausted(msg):
                            raise AdapterError(
                                f"{msg} (quota has been exhausted)",
                                code=getattr(adapter_exc, "code", None) or "llm_http_error",
                                details=getattr(adapter_exc, "details", None),
                            ) from adapter_exc
                    raise
                except (json.JSONDecodeError, AttributeError, TypeError, KeyError, IndexError) as parse_exc:
                    last_proto_err = AdapterError(f'Malformed upstream LLM stream: {parse_exc}', code='llm_protocol_error')
                    if proto_attempt == 0:
                        continue
                    raise last_proto_err from parse_exc
                invalid_reason = _validate_model_turn_response(resp)
                if invalid_reason is None:
                    return resp
                last_proto_err = AdapterError(f'Incomplete upstream LLM turn: {invalid_reason}', code='llm_protocol_error')
                if proto_attempt == 0:
                    continue
                raise last_proto_err
            assert last_proto_err is not None
            raise last_proto_err

        try:
            return _invoke_with_protocol_guard(wire_messages)
        except AdapterError as exc:
            if getattr(exc, "code", None) == "multimodal_unsupported" or is_quota_exhausted_error(exc):
                raise
            est_cur = estimate_messages_tokens(bounded_messages, tools)
            if not is_context_length_error(exc, estimated_tokens=est_cur) or est_cur <= 1024:
                raise
            emergency_budget = max(4096, min(max_in // 2, est_cur // 2))
            compacted, did_compact = compact_messages_for_budget(
                bounded_messages,
                max_input_tokens=emergency_budget,
                reserved_tokens=min(reserved, emergency_budget // 4),
                tools=tools,
                keep_recent_groups=2,
            )
            if not did_compact:
                raise
            retry_messages = _sanitize_messages_for_wire(compacted)
            if active_images:
                retry_messages = _inject_multimodal_images(retry_messages, active_images, wire=wire_provider)
            return _invoke_with_protocol_guard(retry_messages)
