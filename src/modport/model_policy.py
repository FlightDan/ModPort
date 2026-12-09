"""Independent model settings, resolved at submission and frozen with each Run."""

import json
import os
from pathlib import Path
from collections.abc import Mapping


DEFAULT_MODEL_CONFIG_PATH = "modport-models.json"
CONTEXT_POLICY_ENV = "MODPORT_CONTEXT_POLICY"
DEFAULT_CONTEXT_POLICY = {
    "max_tokens": 272000,
    "max_output_tokens": 32000,
    "compaction": {"mode": "native", "reserved_tokens": 20000},
}
ROLE_STAGES = {
    "planner": frozenset({"migration_plan", "contract_repair_plan", "target_repair_plan", "coder_revival_plan", "goal_prepare", "rework_plan", "behavior_extract"}),
    "coder": frozenset({"coder", "agent_rework", "contract_draft", "artifact_test_design", "test_design", "test_recover", "code_cleanup", "final_cleanup"}),
    "supervisor": frozenset({"supervisor"}),
    "contract_review": frozenset({"contract_review", "behavior_review"}),
    "summary": frozenset({"prompt_summary"}),
    "subagent": frozenset(),
}


def _selection(value, *, allow_fallback=True):
    required = {"model", "reasoning_effort"}
    allowed = required | ({"fallback"} if allow_fallback else set())
    if (not isinstance(value, Mapping) or not required <= set(value)
            or set(value) - allowed):
        raise ValueError("model selection requires model and reasoning_effort")
    result = {}
    for key in ("model", "reasoning_effort"):
        text = value[key]
        if not isinstance(text, str) or not text.strip() or any(ord(char) < 32 for char in text):
            raise ValueError(f"invalid model selection {key}")
        result[key] = text.strip()
    if "fallback" in value:
        fallback = _selection(value["fallback"], allow_fallback=False)
        provider, separator, model = fallback["model"].partition("/")
        if not separator or not provider or not model:
            raise ValueError("fallback model requires an explicit provider/model ID")
        if (fallback["model"] == result["model"]
                and fallback["reasoning_effort"] == result["reasoning_effort"]):
            raise ValueError("fallback must select a different model or reasoning effort")
        result["fallback"] = fallback
    return result


def validate_context_policy(value=None):
    """Normalize the economical context policy independently of model choice."""
    if value is None:
        value = {}
    if not isinstance(value, Mapping) or set(value) - {
            "max_tokens", "max_output_tokens", "compaction"}:
        raise ValueError("invalid context policy fields")
    result = {key: value.get(key, DEFAULT_CONTEXT_POLICY[key])
              for key in ("max_tokens", "max_output_tokens")}
    if any(type(item) is not int or not 1 <= item <= 100_000_000
           for item in result.values()):
        raise ValueError("context limits must be positive integers")
    if result["max_output_tokens"] >= result["max_tokens"]:
        raise ValueError("context output limit must leave room for input")
    compaction = value.get("compaction", {})
    if not isinstance(compaction, Mapping) or set(compaction) - {"mode", "reserved_tokens"}:
        raise ValueError("invalid context compaction fields")
    mode = compaction.get("mode", "native")
    reserved = compaction.get("reserved_tokens", 20000)
    if mode != "native":
        raise ValueError("context compaction mode must be native")
    if (type(reserved) is not int or reserved < 0
            or reserved >= result["max_tokens"] - result["max_output_tokens"]):
        raise ValueError("compaction reserve must leave room for input")
    result["compaction"] = {"mode": mode, "reserved_tokens": reserved}
    return result


def resolve_context_policy(config):
    if config is None:
        return validate_context_policy()
    return validate_context_policy(validate_model_config(config)["context"])


def context_model_references(config):
    """Models that may serve a frozen policy, including fallback and subagents."""
    policy = validate_model_config(config)
    selections = [policy['default'], *policy['roles'].values(), *policy['stages'].values()]
    return tuple(sorted({item['model'] for selection in selections
                         for item in (selection, selection.get('fallback'))
                         if item is not None}))


def effective_context_policy(context=None, native_limits=None):
    """Constrain requested limits by a model's smaller declared capabilities."""
    policy = validate_context_policy(context)
    limits = native_limits or {}
    if not isinstance(limits, Mapping):
        raise ValueError("native model limits must be a mapping")
    def cap(key, requested):
        native = limits.get(key)
        if native is None:
            return requested
        if type(native) is not int or native < 0:
            raise ValueError("native model limits must be nonnegative integers")
        if native == 0:
            return requested
        return min(requested, native)
    total = cap("context", policy["max_tokens"])
    if total < 2:
        raise ValueError("native model context must leave room for input and output")
    output = min(cap("output", policy["max_output_tokens"]), total - 1)
    input_tokens = cap("input", total - output)
    reserved = min(policy["compaction"]["reserved_tokens"], input_tokens - 1)
    return {"max_tokens": total, "max_input_tokens": input_tokens,
            "max_output_tokens": output,
            "compaction": {"mode": "native", "reserved_tokens": reserved}}


def context_policy_environment(config):
    """Bind a command's frozen policy into its private launch environment."""
    return {CONTEXT_POLICY_ENV: json.dumps(resolve_context_policy(config),
                                          separators=(",", ":"))}


def context_policy_from_environment(environment=None):
    """Read only the host-bound policy; never reload mutable model settings."""
    raw = (os.environ if environment is None else environment).get(CONTEXT_POLICY_ENV)
    return validate_context_policy(json.loads(raw) if raw is not None else None)


def validate_model_config(value):
    if not isinstance(value, Mapping) or set(value) - {"default", "roles", "stages", "context"}:
        raise ValueError("model configuration requires default with optional roles, stages and context")
    default = _selection(value.get("default"))
    roles, stages = value.get("roles", {}), value.get("stages", {})
    if not isinstance(roles, Mapping) or set(roles) - set(ROLE_STAGES):
        raise ValueError("unknown model configuration role")
    if not isinstance(stages, Mapping) or any(not isinstance(key, str) or not key.strip() for key in stages):
        raise ValueError("invalid model configuration stage")
    return {"default": default,
            "roles": {key: _selection(item) for key, item in roles.items()},
            "stages": {key: _selection(item) for key, item in stages.items()},
            "context": validate_context_policy(value.get("context"))}


def load_model_config(path=None):
    """Read an explicit file, configured default, or packaged defaults."""
    if path is None:
        configured = os.environ.get("MODPORT_MODEL_CONFIG")
        local = Path(DEFAULT_MODEL_CONFIG_PATH)
        path = configured or (local if local.is_file() else Path(__file__).parent / "rules" / "models.json")
    return validate_model_config(json.loads(Path(path).expanduser().read_text(encoding="utf-8")))


def resolve_model_selection(config, stage=None):
    """Select frozen provider/model settings, including an optional fallback."""
    config = validate_model_config(config)
    if stage == "subagent":
        return config["roles"].get("subagent") or resolve_model_selection(config, "coder")
    selection = config["stages"].get(stage)
    if selection is None:
        role = next((role for role, stages in ROLE_STAGES.items() if stage in stages), None)
        selection = config["roles"].get(role, config["default"])
    return selection


def resolve_model(config, stage=None):
    """Select a stage override, its role, or the default from frozen settings."""
    selection = resolve_model_selection(config, stage)
    return selection["model"], selection["reasoning_effort"]


def fallback_models_for_role(config, stage=None, *, primary_model=None):
    """Return ordered ``(model, reasoning_effort)`` fallback candidates for ``stage``."""
    selection = resolve_model_selection(config, stage)
    fb = selection.get("fallback")
    if isinstance(fb, Mapping) and fb.get("model"):
        pair = (fb["model"], fb["reasoning_effort"])
        if primary_model is None or pair[0] != primary_model:
            return [pair]
    return []


def update_model_config(config, role, model, reasoning_effort):
    config = validate_model_config(config)
    selection = _selection({"model": model, "reasoning_effort": reasoning_effort})
    if role == "default":
        config["default"] = selection
    elif role in ROLE_STAGES:
        config["roles"][role] = selection
    else:
        raise ValueError("unknown model configuration role")
    return config


def save_model_config(path, config):
    from .evidence import atomic_json
    atomic_json(Path(path).expanduser(), validate_model_config(config))
