"""Independent model settings, resolved at submission and frozen with each Run."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError, field_validator, model_validator

DEFAULT_MODEL_CONFIG_PATH = "modport-models.json"
CONTEXT_POLICY_ENV = "MODPORT_CONTEXT_POLICY"
DEFAULT_CONTEXT_POLICY = {
    "max_tokens": 272000,
    "max_output_tokens": 32000,
    "compaction": {"mode": "native", "reserved_tokens": 20000},
}
ROLE_STAGES = {
    "planner": frozenset({"architect", "skill_diff", "environment_repair"}),
    "coder": frozenset({"coder", "probe_adapter"}),
    "supervisor": frozenset({"supervisor"}),
    "contract_review": frozenset({"code_review", "skill_review"}),
    "summary": frozenset({"prompt_summary"}),
    "subagent": frozenset(),
}
ROLE_PARENTS = {
    "subagent": "coder",
    "contract_review": "planner",
    "supervisor": "planner",
}


def _clean_text(value: str, label: str) -> str:
    if not value.strip() or any(ord(ch) < 32 for ch in value):
        raise ValueError(f"invalid model selection {label}")
    return value.strip()


class _FallbackSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    model: StrictStr
    reasoning_effort: StrictStr

    @field_validator("model", "reasoning_effort")
    @classmethod
    def _validate_text(cls, v: str, info: Any) -> str:
        return _clean_text(v, info.field_name)

    @field_validator("model")
    @classmethod
    def _require_provider_prefix(cls, v: str) -> str:
        provider, sep, model_id = v.partition("/")
        if not sep or not provider or not model_id:
            raise ValueError("fallback model requires an explicit provider/model ID")
        return v


class _ModelSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    model: StrictStr
    reasoning_effort: StrictStr
    fallback: _FallbackSelection | None = None

    @field_validator("model", "reasoning_effort")
    @classmethod
    def _validate_text(cls, v: str, info: Any) -> str:
        return _clean_text(v, info.field_name)

    @model_validator(mode="after")
    def _distinct_fallback(self) -> "_ModelSelection":
        if self.fallback is not None and (
            self.fallback.model == self.model and self.fallback.reasoning_effort == self.reasoning_effort
        ):
            raise ValueError("fallback must select a different model or reasoning effort")
        return self


class _CompactionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["native"] = "native"
    reserved_tokens: StrictInt = Field(default=20000, ge=0)


class _ContextPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    max_tokens: StrictInt = Field(default=272000, ge=1, le=100_000_000)
    max_output_tokens: StrictInt = Field(default=32000, ge=1, le=100_000_000)
    compaction: _CompactionPolicy = Field(default_factory=_CompactionPolicy)

    @model_validator(mode="after")
    def _check_room(self) -> "_ContextPolicy":
        if self.max_output_tokens >= self.max_tokens:
            raise ValueError("context output limit must leave room for input")
        if self.compaction.reserved_tokens >= self.max_tokens - self.max_output_tokens:
            raise ValueError("compaction reserve must leave room for input")
        return self


class _ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    default: _ModelSelection
    roles: dict[StrictStr, _ModelSelection] = Field(default_factory=dict)
    stages: dict[StrictStr, _ModelSelection] = Field(default_factory=dict)
    context: _ContextPolicy | None = None

    @field_validator("roles")
    @classmethod
    def _known_roles(cls, v: dict[str, _ModelSelection]) -> dict[str, _ModelSelection]:
        if set(v) - set(ROLE_STAGES):
            raise ValueError("unknown model configuration role")
        return v

    @field_validator("stages")
    @classmethod
    def _valid_stages(cls, v: dict[str, _ModelSelection]) -> dict[str, _ModelSelection]:
        if any(not k.strip() for k in v):
            raise ValueError("invalid model configuration stage")
        return v


def validate_context_policy(value: Any = None) -> dict[str, Any]:
    """Normalize the economical context policy independently of model choice."""
    if value is None:
        value = {}
    if not isinstance(value, Mapping):
        raise ValueError("invalid context policy fields")
    try:
        return _ContextPolicy.model_validate(dict(value)).model_dump()
    except ValidationError as exc:
        raise ValueError(exc.errors()[0].get("msg", "invalid context policy")) from exc


def resolve_context_policy(config: Any) -> dict[str, Any]:
    if config is None:
        return validate_context_policy()
    return validate_context_policy(validate_model_config(config)["context"])


def context_model_references(config: Any) -> tuple[str, ...]:
    """Models that may serve a frozen policy, including fallback and subagents."""
    policy = validate_model_config(config)
    selections = [policy["default"], *policy["roles"].values(), *policy["stages"].values()]
    return tuple(sorted({
        item["model"]
        for selection in selections
        for item in (selection, selection.get("fallback"))
        if item is not None
    }))


def effective_context_policy(context: Any = None, native_limits: Any = None) -> dict[str, Any]:
    """Constrain requested limits by a model's smaller declared capabilities."""
    policy = validate_context_policy(context)
    limits = native_limits or {}
    if not isinstance(limits, Mapping):
        raise ValueError("native model limits must be a mapping")

    def cap(key: str, requested: int) -> int:
        native = limits.get(key)
        if native is None:
            return requested
        if type(native) is not int or native < 0:
            raise ValueError("native model limits must be nonnegative integers")
        return requested if native == 0 else min(requested, native)

    total = cap("context", policy["max_tokens"])
    if total < 2:
        raise ValueError("native model context must leave room for input and output")
    output = min(cap("output", policy["max_output_tokens"]), total - 1)
    input_tokens = cap("input", total - output)
    reserved = min(policy["compaction"]["reserved_tokens"], input_tokens - 1)
    return {
        "max_tokens": total,
        "max_input_tokens": input_tokens,
        "max_output_tokens": output,
        "compaction": {"mode": "native", "reserved_tokens": reserved},
    }


def context_policy_environment(config: Any) -> dict[str, str]:
    """Bind a command's frozen policy into its private launch environment."""
    return {CONTEXT_POLICY_ENV: json.dumps(resolve_context_policy(config), separators=(",", ":"))}


def context_policy_from_environment(environment: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Read only the host-bound policy; never reload mutable model settings."""
    raw = (os.environ if environment is None else environment).get(CONTEXT_POLICY_ENV)
    return validate_context_policy(json.loads(raw) if raw is not None else None)


def validate_model_config(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("model configuration requires default with optional roles, stages and context")
    raw = dict(value)
    if "fallback" in (raw.get("default") or {}) and raw["default"].get("fallback") is None:
        raise ValueError("model selection requires model and reasoning_effort")
    try:
        parsed = _ModelConfig.model_validate(raw)
    except ValidationError as exc:
        raise ValueError(exc.errors()[0].get("msg", "invalid model configuration")) from exc
    dumped = parsed.model_dump(exclude_none=True)
    return {
        "default": dumped["default"],
        "roles": dumped.get("roles", {}),
        "stages": dumped.get("stages", {}),
        "context": validate_context_policy(value.get("context")),
    }


def load_model_config(path: str | Path | None = None) -> dict[str, Any]:
    """Read an explicit file, configured default, or packaged defaults."""
    if path is None:
        configured = os.environ.get("MODPORT_MODEL_CONFIG")
        local = Path(DEFAULT_MODEL_CONFIG_PATH)
        path = configured or (local if local.is_file() else Path(__file__).parent / "rules" / "models.json")
    return validate_model_config(json.loads(Path(path).expanduser().read_text(encoding="utf-8")))


def _resolve_role_chain(validated: dict[str, Any], role: str | None) -> dict[str, Any]:
    current = role
    seen: set[str] = set()
    while current is not None and current not in seen:
        seen.add(current)
        role_selection = validated["roles"].get(current)
        if role_selection is not None:
            return role_selection
        current = ROLE_PARENTS.get(current)
    return validated["default"]


def resolve_role_selection(config: Any, role: str) -> dict[str, Any]:
    """Select frozen settings for a role, following parent role inheritance and default."""
    validated = validate_model_config(config)
    if role == "default":
        return validated["default"]
    if role not in ROLE_STAGES:
        raise ValueError("unknown model configuration role")
    return _resolve_role_chain(validated, role)


def resolve_model_selection(config: Any, stage: str | None = None) -> dict[str, Any]:
    """Select frozen provider/model settings, including an optional fallback."""
    validated = validate_model_config(config)
    if stage is None:
        return validated["default"]
    selection = validated["stages"].get(stage)
    if selection is not None:
        return selection
    role = stage if stage in ROLE_STAGES else next((r for r, stages in ROLE_STAGES.items() if stage in stages), None)
    return _resolve_role_chain(validated, role)


def resolve_model(config: Any, stage: str | None = None) -> tuple[str, str]:
    """Select a stage override, its role, or the default from frozen settings."""
    selection = resolve_model_selection(config, stage)
    return selection["model"], selection["reasoning_effort"]


def fallback_models_for_role(config: Any, stage: str | None = None, *, primary_model: str | None = None) -> list[tuple[str, str]]:
    """Return ordered ``(model, reasoning_effort)`` fallback candidates for ``stage``."""
    selection = resolve_model_selection(config, stage)
    fb = selection.get("fallback")
    if isinstance(fb, Mapping) and fb.get("model"):
        pair = (fb["model"], fb["reasoning_effort"])
        if primary_model is None or pair[0] != primary_model:
            return [pair]
    return []


def update_model_config(config: Any, role: str, model: str, reasoning_effort: str) -> dict[str, Any]:
    validated = validate_model_config(config)
    try:
        selection = _ModelSelection(model=model, reasoning_effort=reasoning_effort).model_dump(exclude_none=True)
    except ValidationError as exc:
        raise ValueError(exc.errors()[0].get("msg", "invalid model selection")) from exc
    if role == "default":
        validated["default"] = selection
    elif role in ROLE_STAGES:
        validated["roles"][role] = selection
    else:
        raise ValueError("unknown model configuration role")
    return validated


def save_model_config(path: str | Path, config: Any) -> None:
    from .evidence import atomic_json

    atomic_json(Path(path).expanduser(), validate_model_config(config))
