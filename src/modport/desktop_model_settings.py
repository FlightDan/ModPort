"""Private desktop provider settings and future-launch environment overlays."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, ValidationError, field_validator, model_validator

from .execution_budget import unlimited_budget_from_env
from .model_policy import (
    CONTEXT_POLICY_ENV,
    context_model_references,
    context_policy_environment,
    load_model_config,
    validate_model_config,
)
from .platform_files import (
    FileLock,
    assert_host_owned,
    atomic_write,
    make_private_directory,
    safe_open,
)

PROVIDER_CONFIG_ENV = "MODPORT_DESKTOP_PROVIDER_CONFIG"
PROVIDER_KEY_PREFIX = "MODPORT_PROVIDER_KEY_"
MAX_SETTINGS_BYTES = 131072
_PROVIDER_ID = re.compile(r"[a-z][a-z0-9_-]{0,47}\Z")
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}\Z")
_PRICE_KEY = re.compile(r"[a-z][a-z0-9_-]{0,47}/[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}\Z")
_HOST_RE = re.compile(r"[A-Za-z0-9.:_-]{1,128}\Z")
_UTC_HM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$|^24:00$")
REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"})
_REASONING_EFFORT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,31}\Z")
_KEY_ENV = re.compile(PROVIDER_KEY_PREFIX + r"(?:[0-9A-F]{2}){1,48}\Z")


def _normalize_utc_hm(value: str) -> str:
    cleaned = value.strip()
    if not _UTC_HM_RE.fullmatch(cleaned):
        raise ValueError("Invalid UTC time window (expected HH:MM)")
    return "00:00" if cleaned == "24:00" else cleaned


class _UtcTimeWindowSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_utc: StrictStr
    end_utc: StrictStr
    weekdays: list[StrictInt] = Field(
        default_factory=lambda: [1, 2, 3, 4, 5, 6, 7],
        min_length=1,
        max_length=7,
    )

    @field_validator("start_utc", "end_utc")
    @classmethod
    def _check_hm(cls, v: str) -> str:
        return _normalize_utc_hm(v)

    @field_validator("weekdays")
    @classmethod
    def _check_weekdays(cls, v: list[int]) -> list[int]:
        if any(day < 1 or day > 7 for day in v):
            raise ValueError("Invalid UTC off-peak weekday (expected 1..7)")
        return sorted(set(v))


class _ModelOffPeakPriceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    windows: list[_UtcTimeWindowSpec] = Field(min_length=1, max_length=16)
    input: float = Field(default=0.0, ge=0.0, le=100_000.0)
    cache_read: float = Field(default=0.0, ge=0.0, le=100_000.0)
    cache_write: float = Field(default=0.0, ge=0.0, le=100_000.0)
    output: float = Field(default=0.0, ge=0.0, le=100_000.0)


class _ModelPriceTierSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_context_tokens: StrictInt = Field(ge=1, le=100_000_000)
    input: float = Field(default=0.0, ge=0.0, le=100_000.0)
    cache_read: float = Field(default=0.0, ge=0.0, le=100_000.0)
    cache_write: float = Field(default=0.0, ge=0.0, le=100_000.0)
    output: float = Field(default=0.0, ge=0.0, le=100_000.0)


class _ModelPriceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input: float = Field(default=0.0, ge=0.0, le=100_000.0)
    cache_read: float = Field(default=0.0, ge=0.0, le=100_000.0)
    cache_write: float = Field(default=0.0, ge=0.0, le=100_000.0)
    output: float = Field(default=0.0, ge=0.0, le=100_000.0)
    tiers: list[_ModelPriceTierSpec] = Field(default_factory=list, max_length=16)
    off_peak: _ModelOffPeakPriceSpec | None = None

    @field_validator("tiers")
    @classmethod
    def _normalize_tiers(cls, v: list[_ModelPriceTierSpec]) -> list[_ModelPriceTierSpec]:
        seen: set[int] = set()
        for item in v:
            if item.min_context_tokens in seen:
                raise ValueError("Duplicate context pricing tier threshold")
            seen.add(item.min_context_tokens)
        return sorted(v, key=lambda item: item.min_context_tokens)


class _BillingSettingsSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: Literal["USD", "CNY"] = "USD"
    soft_alert_usd: float | None = Field(default=15.0, ge=0.0, le=1_000_000.0)
    default_max_hours: float = Field(default=4.0, gt=0.0, le=720.0)
    default_max_tokens: StrictInt = Field(default=5_000_000, ge=1, le=2**53 - 1)
    prices: dict[StrictStr, _ModelPriceSpec] = Field(default_factory=dict, max_length=256)

    @field_validator("prices")
    @classmethod
    def _check_price_keys(cls, v: dict[str, _ModelPriceSpec]) -> dict[str, _ModelPriceSpec]:
        for key in v:
            if not _PRICE_KEY.fullmatch(key):
                raise ValueError("Invalid pricing model identifier")
        return v


class _PreferencesSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    max_parallel_coders: StrictInt = Field(default=3, ge=1, le=16)
    default_workspace_mode: Literal["git_worktree", "copy", "direct"] = "git_worktree"
    watchdog_enabled: StrictBool = True
    remote_monitor_host: StrictStr = "127.0.0.1"
    remote_monitor_port: StrictInt = Field(default=8740, ge=1024, le=65535)

    @field_validator("remote_monitor_host")
    @classmethod
    def _check_host(cls, v: str) -> str:
        cleaned = v.strip()
        if not _HOST_RE.fullmatch(cleaned):
            raise ValueError("Invalid remote monitor host")
        return cleaned


def default_billing() -> dict[str, Any]:
    return _BillingSettingsSpec().model_dump()


def default_preferences() -> dict[str, Any]:
    return _PreferencesSpec().model_dump()


def validate_billing(value: Any) -> dict[str, Any]:
    if value is None:
        return default_billing()
    if not isinstance(value, dict):
        raise ValueError("Invalid billing settings fields")
    try:
        return _BillingSettingsSpec.model_validate(value).model_dump()
    except ValidationError as exc:
        raise ValueError(exc.errors()[0].get("msg", "Invalid billing settings fields")) from exc


def validate_preferences(value: Any) -> dict[str, Any]:
    if value is None:
        return default_preferences()
    if not isinstance(value, dict):
        raise ValueError("Invalid preferences fields")
    try:
        return _PreferencesSpec.model_validate(value).model_dump()
    except ValidationError as exc:
        raise ValueError(exc.errors()[0].get("msg", "Invalid preferences fields")) from exc


def provider_key_environment(provider_id: str) -> str:
    if not isinstance(provider_id, str) or not _PROVIDER_ID.fullmatch(provider_id):
        raise ValueError("Invalid provider ID")
    return {
        "openai": "OPENAI_API_KEY",
        "bailian": "BAILIAN_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
    }.get(
        provider_id, PROVIDER_KEY_PREFIX + provider_id.encode("ascii").hex().upper()
    )


def provider_environment_key(key: str) -> bool:
    return key in {PROVIDER_CONFIG_ENV, CONTEXT_POLICY_ENV} or bool(_KEY_ENV.fullmatch(key))


def _literal(value: Any, label: str, maximum: int) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > maximum
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or "{" in value
        or "}" in value
    ):
        raise ValueError("Invalid " + label)
    return value.strip()


class _ProviderModelSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: StrictStr
    context_window: StrictInt = Field(ge=1, le=100_000_000)
    max_output_tokens: StrictInt = Field(ge=1)
    reasoning_efforts: list[StrictStr] = Field(max_length=16)
    off_peak_pricing: StrictBool = False

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        cleaned = _literal(v, "model ID", 128)
        if not _MODEL_ID.fullmatch(cleaned):
            raise ValueError("Model IDs must be unique literal identifiers within a provider")
        return cleaned

    @field_validator("reasoning_efforts")
    @classmethod
    def _check_efforts(cls, v: list[str]) -> list[str]:
        cleaned: list[str] = []
        for effort in v:
            token = effort.strip()
            if not _REASONING_EFFORT.fullmatch(token):
                raise ValueError("Invalid model reasoning efforts")
            cleaned.append(token)
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("Invalid model reasoning efforts")
        return cleaned

    @model_validator(mode="after")
    def _check_limits(self) -> "_ProviderModelSpec":
        if self.max_output_tokens > self.context_window:
            raise ValueError("Model token limits must be positive integers with output at most context")
        return self


class _ProviderSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: StrictStr
    name: StrictStr
    api_type: Literal["openai", "openai-compatible", "anthropic"]
    base_url: StrictStr
    models: list[_ProviderModelSpec] = Field(min_length=1, max_length=64)

    @field_validator("id")
    @classmethod
    def _check_provider_id(cls, v: str) -> str:
        cleaned = _literal(v, "provider ID", 48)
        if not _PROVIDER_ID.fullmatch(cleaned):
            raise ValueError("Provider IDs must be unique lowercase identifiers")
        return cleaned

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        return _literal(v, "provider name", 120)

    @field_validator("base_url")
    @classmethod
    def _check_url(cls, v: str) -> str:
        endpoint = _literal(v, "provider URL", 2000)
        try:
            parsed = urlsplit(endpoint)
            _ = parsed.port
        except ValueError as error:
            raise ValueError("Invalid provider URL") from error
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or any(char.isspace() for char in endpoint)
        ):
            raise ValueError("Provider URL must be HTTP(S) without credentials, query or fragment")
        return endpoint.rstrip("/")

    @model_validator(mode="after")
    def _unique_models(self) -> "_ProviderSpec":
        ids = [m.id for m in self.models]
        if len(ids) != len(set(ids)):
            raise ValueError("Model IDs must be unique literal identifiers within a provider")
        return self


class _ProviderWithKeySpec(_ProviderSpec):
    api_key: StrictStr | None = None

    @field_validator("api_key")
    @classmethod
    def _check_key(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if len(v) > 4096 or any(ord(ch) < 32 or ord(ch) == 127 for ch in v) or "{" in v or "}" in v:
            raise ValueError("Invalid provider API key")
        return v.strip() or None


def validate_providers(value: Any, *, allow_keys: bool = False) -> list[dict[str, Any]]:
    """Validate literals before OpenCode can interpret configuration templates."""
    if not isinstance(value, list) or not 1 <= len(value) <= 16:
        raise ValueError("Configure between 1 and 16 providers")
    spec_cls = _ProviderWithKeySpec if allow_keys else _ProviderSpec
    providers: list[dict[str, Any]] = []
    identities: set[str] = set()
    for item in value:
        if not isinstance(item, dict) or (allow_keys and "api_key" in item and not isinstance(item["api_key"], str)):
            raise ValueError("Invalid provider API key" if isinstance(item, dict) and "api_key" in item else "Invalid provider settings fields")
        try:
            parsed = spec_cls.model_validate(item)
        except ValidationError as exc:
            raise ValueError(exc.errors()[0].get("msg", "Invalid provider settings fields")) from exc
        if parsed.id in identities:
            raise ValueError("Provider IDs must be unique lowercase identifiers")
        identities.add(parsed.id)
        providers.append(parsed.model_dump(exclude_none=True))
    return providers


def _validate_policy(value: Any) -> dict[str, Any]:
    policy = validate_model_config(value)
    selections = [policy["default"], *policy["roles"].values(), *policy["stages"].values()]
    for selection in selections:
        for item in (selection, selection.get("fallback")):
            if item is None:
                continue
            model = _literal(item["model"], "selected model", 177)
            if not _MODEL_ID.fullmatch(model) and not (
                "/" in model
                and _PROVIDER_ID.fullmatch(model.split("/", 1)[0])
                and _MODEL_ID.fullmatch(model.split("/", 1)[1])
            ):
                raise ValueError("Invalid selected model")
            if not _REASONING_EFFORT.fullmatch(item["reasoning_effort"]):
                raise ValueError("Invalid selected reasoning effort")
    if len(policy["stages"]) > 128:
        raise ValueError("Too many stage model overrides")
    if any(not re.fullmatch(r"[a-z][a-z0-9_]{0,95}", stage) for stage in policy["stages"]):
        raise ValueError("Invalid stage model override identifier")
    return policy


def _validate_selections(policy: dict[str, Any], providers: list[dict[str, Any]]) -> None:
    from .opencode_provider import resolve_model_id

    catalog = {
        provider["id"]: {
            model["id"]: set(model["reasoning_efforts"] or ["none"])
            for model in provider["models"]
        }
        for provider in providers
    }
    entries: list[tuple[str, dict[str, Any]]] = [("default", policy["default"])]
    entries.extend((f"roles.{role}", selection) for role, selection in policy["roles"].items())
    entries.extend((f"stages.{stage}", selection) for stage, selection in policy["stages"].items())
    for label, selection in entries:
        for suffix, item in (("", selection), (".fallback", selection.get("fallback"))):
            if item is None:
                continue
            target = f"{label}{suffix}"
            provider, _, model = resolve_model_id(item["model"]).partition("/")
            efforts = catalog.get(provider, {}).get(model)
            if efforts is None:
                raise ValueError(
                    f"「{target}」选择的模型 {provider}/{model} 不在已配置的模型列表中，请添加该模型或修改角色选择。"
                )
            if item["reasoning_effort"] not in efforts:
                supported = "、".join(sorted(efforts))
                raise ValueError(
                    f"「{target}」选择的模型 {provider}/{model} 不支持推理强度 {item['reasoning_effort']}，可选值为：{supported}。"
                )


def _defaults() -> dict[str, Any]:
    from .opencode_provider import _PROXY_MODELS, managed_provider_config, resolve_model_id

    policy = _validate_policy(load_model_config())
    catalog = managed_provider_config()
    referenced_providers = {
        resolve_model_id(model_ref).partition("/")[0]
        for model_ref in context_model_references(policy)
    }
    if "openai" in referenced_providers and "openai" not in catalog:
        catalog["openai"] = {
            "name": "OpenAI",
            "options": {"baseURL": "https://api.openai.com/v1"},
            "models": _PROXY_MODELS,
        }
    providers = []
    for identifier, settings in catalog.items():
        models = [
            {
                "id": model_id,
                "context_window": model["limit"]["context"],
                "max_output_tokens": model["limit"]["output"],
                "reasoning_efforts": list(model.get("variants", {})),
            }
            for model_id, model in settings.get("models", {}).items()
        ]
        row: dict[str, Any] = {
            "id": identifier,
            "name": settings.get("name", identifier.title()),
            "api_type": (
                "anthropic"
                if settings.get("npm") == "@ai-sdk/anthropic"
                else ("openai-compatible" if settings.get("npm") == "@ai-sdk/openai-compatible" else "openai")
            ),
            "base_url": settings["options"]["baseURL"],
            "models": models,
        }
        api_key = settings["options"].get("apiKey")
        if isinstance(api_key, str) and api_key.strip() and not (api_key.startswith("{env:") and api_key.endswith("}")):
            row["api_key"] = api_key.strip()
        providers.append(row)
    return {
        "providers": validate_providers(providers, allow_keys=True),
        "model_config": policy,
        "unlimited_budget": unlimited_budget_from_env(),
        "billing": default_billing(),
        "preferences": default_preferences(),
    }


class ModelSettingsStore:
    def __init__(self, root: str | Path) -> None:
        self.directory = make_private_directory(Path(root).expanduser().absolute() / "model-settings")
        if os.name != "nt" and self.directory.stat().st_mode & 0o077:
            raise ValueError("Model settings directory must be private to its owner")
        self.path = self.directory / "settings.json"
        self._lock = threading.RLock()

    def _load(self) -> dict[str, Any]:
        assert_host_owned(self.directory)
        try:
            descriptor = safe_open(self.directory, self.path.name)
        except FileNotFoundError:
            return _defaults()
        with os.fdopen(descriptor, "rb") as stream:
            assert_host_owned(self.path)
            raw = stream.read(MAX_SETTINGS_BYTES + 1)
        if len(raw) > MAX_SETTINGS_BYTES:
            raise ValueError("Model settings exceed their size limit")
        try:
            value = json.loads(raw)
        except ValueError as error:
            raise ValueError("Invalid saved model settings") from error
        allowed_keys = {"providers", "model_config", "unlimited_budget", "billing", "preferences"}
        if not isinstance(value, dict) or not {"providers", "model_config"} <= set(value) <= allowed_keys:
            raise ValueError("Invalid saved model settings fields")
        if "unlimited_budget" in value and type(value["unlimited_budget"]) is not bool:
            raise ValueError("Invalid saved model settings fields")
        return {
            "providers": validate_providers(value["providers"], allow_keys=True),
            "model_config": _validate_policy(value["model_config"]),
            "unlimited_budget": value.get("unlimited_budget", unlimited_budget_from_env()),
            "billing": validate_billing(value.get("billing")),
            "preferences": validate_preferences(value.get("preferences")),
        }

    @staticmethod
    def _public(value: dict[str, Any]) -> dict[str, Any]:
        providers = []
        for provider in value["providers"]:
            row = {key: item for key, item in provider.items() if key != "api_key"}
            row["api_key_configured"] = bool(provider.get("api_key") or os.environ.get(provider_key_environment(provider["id"])))
            providers.append(row)
        return {
            "providers": providers,
            "model_config": value["model_config"],
            "unlimited_budget": bool(value.get("unlimited_budget", False)),
            "billing": validate_billing(value.get("billing")),
            "preferences": validate_preferences(value.get("preferences")),
        }

    def read(self) -> dict[str, Any]:
        with self._lock:
            return self._public(self._load())

    def resolve_provider_key(self, provider_id: str) -> str | None:
        """Internal host-only credential lookup for explicit user connectivity probes."""
        with self._lock:
            settings = self._load()
            for item in settings["providers"]:
                if item["id"] == provider_id and item.get("api_key"):
                    return str(item["api_key"])
            if _PROVIDER_ID.fullmatch(provider_id):
                env_val = os.environ.get(provider_key_environment(provider_id))
                if env_val:
                    return env_val
            return None

    def _write_settings(self, value: dict[str, Any]) -> None:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > MAX_SETTINGS_BYTES:
            raise ValueError("Model settings exceed their size limit")
        atomic_write(self.path, encoded, mode=0o600)
        assert_host_owned(self.path)

    def save(self, body: Any) -> dict[str, Any]:
        allowed_keys = {"providers", "model_config", "unlimited_budget", "billing", "preferences"}
        if not isinstance(body, dict) or not {"providers", "model_config"} <= set(body) <= allowed_keys:
            raise ValueError("Invalid model settings fields")
        if "unlimited_budget" in body and type(body["unlimited_budget"]) is not bool:
            raise ValueError("Invalid budget settings fields")
        providers = validate_providers(body["providers"], allow_keys=True)
        policy = _validate_policy(body["model_config"])
        _validate_selections(policy, providers)
        with self._lock, FileLock(self.directory / "settings.lock"):
            current = self._load()
            previous = {item["id"]: item for item in current["providers"]}
            for item in providers:
                if "api_key" not in item and previous.get(item["id"], {}).get("api_key"):
                    item["api_key"] = previous[item["id"]]["api_key"]
            unlimited = body["unlimited_budget"] if "unlimited_budget" in body else current["unlimited_budget"]
            billing = validate_billing(body["billing"]) if "billing" in body else current["billing"]
            preferences = validate_preferences(body["preferences"]) if "preferences" in body else current["preferences"]
            value = {
                "providers": providers,
                "model_config": policy,
                "unlimited_budget": unlimited,
                "billing": billing,
                "preferences": preferences,
            }
            self._write_settings(value)
            return self._public(value)

    def save_budget_settings(self, body: Any) -> dict[str, bool]:
        if not isinstance(body, dict) or set(body) != {"unlimited_budget"} or type(body["unlimited_budget"]) is not bool:
            raise ValueError("Invalid budget settings fields")
        with self._lock, FileLock(self.directory / "settings.lock"):
            current = self._load()
            value = {**current, "unlimited_budget": body["unlimited_budget"]}
            self._write_settings(value)
            return {"unlimited_budget": value["unlimited_budget"]}

    def save_billing_settings(self, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict) or not set(body) <= {"unlimited_budget", "billing"}:
            raise ValueError("Invalid billing settings fields")
        if "unlimited_budget" in body and type(body["unlimited_budget"]) is not bool:
            raise ValueError("Invalid budget settings fields")
        with self._lock, FileLock(self.directory / "settings.lock"):
            current = self._load()
            unlimited = body["unlimited_budget"] if "unlimited_budget" in body else current["unlimited_budget"]
            billing = validate_billing(body["billing"]) if "billing" in body else current["billing"]
            value = {**current, "unlimited_budget": unlimited, "billing": billing}
            self._write_settings(value)
            return {"unlimited_budget": value["unlimited_budget"], "billing": value["billing"]}

    def save_preferences(self, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ValueError("Invalid preferences fields")
        preferences = validate_preferences(body)
        with self._lock, FileLock(self.directory / "settings.lock"):
            current = self._load()
            value = {**current, "preferences": preferences}
            self._write_settings(value)
            return {"preferences": value["preferences"]}

    def runtime_environment(self) -> dict[str, str]:
        """An isolated overlay; never mutate global or active-Run environments."""
        with self._lock:
            if not self.path.exists() and not self.path.is_symlink():
                return {}
            settings = self._load()
            providers, environment = [], {}
            for item in settings["providers"]:
                providers.append({key: value for key, value in item.items() if key != "api_key"})
                if item.get("api_key"):
                    environment[provider_key_environment(item["id"])] = item["api_key"]
            environment[PROVIDER_CONFIG_ENV] = json.dumps(providers, ensure_ascii=False, allow_nan=False)
            environment.update(context_policy_environment(settings["model_config"]))
            return environment
