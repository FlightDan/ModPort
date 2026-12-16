"""Public no-auth model pricing catalog lookup for ModPort desktop billing settings.

Queries allowlisted public pricing catalogs (models.dev, OpenRouter, LiteLLM)
over bounded HTTPS requests without ever transmitting user credentials or keys,
and falls back to built-in reference rates when offline or unmatched.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import json
import math
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from .http_transport import fetch_bounded_bytes


PRICING_SOURCES: tuple[tuple[str, str, int, float], ...] = (
    ("models.dev", "https://models.dev/api.json", 16 * 1024 * 1024, 12.0),
    ("openrouter", "https://openrouter.ai/api/v1/models", 8 * 1024 * 1024, 10.0),
    (
        "litellm",
        "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json",
        16 * 1024 * 1024,
        12.0,
    ),
)

BUILTIN_REFERENCE_PRICES: dict[str, dict[str, Any]] = {
    "openai/gpt-5.4": {
        "input": 2.5,
        "cache_read": 0.25,
        "cache_write": 2.5,
        "output": 15.0,
        "tiers": [
            {
                "min_context_tokens": 272_000,
                "input": 5.0,
                "cache_read": 0.5,
                "cache_write": 5.0,
                "output": 22.5,
            }
        ],
    },
    "openai/gpt-5.4-mini": {"input": 0.4, "cache_read": 0.1, "cache_write": 0.4, "output": 1.6},
    "openai/gpt-5": {"input": 1.25, "cache_read": 0.125, "cache_write": 1.25, "output": 10.0},
    "openai/gpt-5-mini": {"input": 0.25, "cache_read": 0.025, "cache_write": 0.25, "output": 2.0},
    "anthropic/claude-sonnet-4-6": {"input": 3.0, "cache_read": 0.3, "cache_write": 3.75, "output": 15.0},
    "anthropic/claude-opus-4-6": {"input": 15.0, "cache_read": 1.5, "cache_write": 18.75, "output": 75.0},
    "deepseek/deepseek-chat": {"input": 0.28, "cache_read": 0.028, "cache_write": 0.0, "output": 0.42},
    "deepseek/deepseek-reasoner": {"input": 0.28, "cache_read": 0.028, "cache_write": 0.0, "output": 0.42},
}

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_LOCAL_PROVIDER_IDS = frozenset({"ollama", "vllm", "lmstudio", "local"})

_CANONICAL_PROVIDERS: tuple[str, ...] = (
    "openai",
    "anthropic",
    "google",
    "deepseek",
    "alibaba-cn",
    "alibaba",
    "moonshotai-cn",
    "moonshotai",
    "zhipuai",
    "minimax-cn",
    "minimax",
    "xai",
    "mistral",
    "siliconflow-cn",
    "siliconflow",
    "volcengine",
    "openrouter",
)

_PROVIDER_ALIAS_MAP: dict[str, tuple[str, ...]] = {
    "bailian": ("alibaba-cn", "alibaba", "dashscope"),
    "dashscope": ("alibaba-cn", "alibaba", "dashscope"),
    "alibaba": ("alibaba", "alibaba-cn", "dashscope"),
    "alibaba-cn": ("alibaba-cn", "alibaba", "dashscope"),
    "qwen": ("alibaba-cn", "alibaba", "dashscope"),
    "qwencloud": ("qwencloud", "alibaba-cn", "alibaba", "dashscope"),
    "tencent": ("tencent",),
    "huawei": ("huawei_maas",),
    "huawei_maas": ("huawei_maas",),
    "openai": ("openai",),
    "anthropic": ("anthropic",),
    "claude": ("anthropic",),
    "deepseek": ("deepseek",),
    "google": ("google", "gemini"),
    "gemini": ("google", "gemini"),
    "openrouter": ("openrouter",),
    "moonshot": ("moonshotai-cn", "moonshotai"),
    "moonshotai": ("moonshotai", "moonshotai-cn"),
    "kimi": ("moonshotai-cn", "moonshotai"),
    "zhipu": ("zhipuai",),
    "zhipuai": ("zhipuai",),
    "glm": ("zhipuai",),
    "minimax": ("minimax-cn", "minimax"),
    "siliconflow": ("siliconflow-cn", "siliconflow"),
    "volcengine": ("volcengine",),
    "ark": ("volcengine",),
    "xai": ("xai",),
    "mistral": ("mistral",),
    "groq": ("groq",),
    "together": ("togetherai", "together"),
    "fireworks": ("fireworks-ai", "fireworks"),
}

_HOST_HINT_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("dashscope-intl.aliyuncs.com", ("alibaba", "alibaba-cn", "dashscope")),
    ("dashscope.aliyuncs.com", ("alibaba-cn", "alibaba", "dashscope")),
    ("api.openai.com", ("openai",)),
    ("api.anthropic.com", ("anthropic",)),
    ("api.deepseek.com", ("deepseek",)),
    ("generativelanguage.googleapis.com", ("google", "gemini")),
    ("openrouter.ai", ("openrouter",)),
    ("api.moonshot.cn", ("moonshotai-cn", "moonshotai")),
    ("api.moonshot.ai", ("moonshotai", "moonshotai-cn")),
    ("open.bigmodel.cn", ("zhipuai",)),
    ("api.z.ai", ("zhipuai",)),
    ("api.minimaxi.com", ("minimax-cn", "minimax")),
    ("api.minimax.chat", ("minimax-cn", "minimax")),
    ("api.minimax.io", ("minimax", "minimax-cn")),
    ("api.siliconflow.cn", ("siliconflow-cn", "siliconflow")),
    ("api.siliconflow.com", ("siliconflow", "siliconflow-cn")),
    ("volces.com", ("volcengine",)),
    ("api.x.ai", ("xai",)),
    ("api.mistral.ai", ("mistral",)),
    ("api.groq.com", ("groq",)),
    ("api.together.xyz", ("togetherai", "together")),
    ("api.fireworks.ai", ("fireworks-ai", "fireworks")),
)

_DATE_SUFFIX_RE = re.compile(r"(?:-\d{8}|-\d{4}-\d{2}-\d{2}|-\d{4})$")
_LITELLM_ABOVE_KEY_RE = re.compile(
    r"^(input_cost_per_token|output_cost_per_token|cache_read_input_token_cost|cache_creation_input_token_cost)"
    r"_above_(\d+)k_tokens$"
)
_UTC_RANGE_RE = re.compile(r"^\s*([01]\d|2[0-4]):([0-5]\d)\s*-\s*([01]\d|2[0-4]):([0-5]\d)\s*$")
_ALL_WEEKDAYS: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7)
_WEEKDAY_NAME_MAP: dict[str, int] = {
    "monday": 1,
    "mon": 1,
    "tuesday": 2,
    "tue": 2,
    "wednesday": 3,
    "wed": 3,
    "thursday": 4,
    "thu": 4,
    "friday": 5,
    "fri": 5,
    "saturday": 6,
    "sat": 6,
    "sunday": 7,
    "sun": 7,
}
_MAX_PRICE_PER_MILLION = 100_000.0
_MAX_CONTEXT_TOKENS = 100_000_000
_MAX_TIERS = 16
_MAX_OFF_PEAK_WINDOWS = 16
_CACHE_TTL_SECONDS = 600.0

CatalogEntry = dict[str, Any]
CatalogFetcher = Callable[[str, int, float], bytes]

_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: dict[str, tuple[float, dict[str, CatalogEntry], dict[str, CatalogEntry]]] = {}


def _copy_catalog_entry(entry: CatalogEntry, *, include_off_peak: bool = True) -> CatalogEntry:
    copied: CatalogEntry = {
        "input": float(entry.get("input", 0.0)),
        "cache_read": float(entry.get("cache_read", 0.0)),
        "cache_write": float(entry.get("cache_write", 0.0)),
        "output": float(entry.get("output", 0.0)),
    }
    raw_tiers = entry.get("tiers")
    if isinstance(raw_tiers, list) and raw_tiers:
        copied["tiers"] = [dict(t) for t in raw_tiers if isinstance(t, Mapping)]
    raw_op = entry.get("off_peak")
    if include_off_peak and isinstance(raw_op, Mapping):
        raw_windows = raw_op.get("windows")
        if isinstance(raw_windows, list) and raw_windows:
            copied["off_peak"] = {
                "windows": [
                    {
                        "start_utc": str(w["start_utc"]),
                        "end_utc": str(w["end_utc"]),
                        "weekdays": [int(d) for d in w.get("weekdays", _ALL_WEEKDAYS)],
                    }
                    for w in raw_windows
                    if isinstance(w, Mapping) and "start_utc" in w and "end_utc" in w
                ],
                "input": float(raw_op.get("input", 0.0)),
                "cache_read": float(raw_op.get("cache_read", 0.0)),
                "cache_write": float(raw_op.get("cache_write", 0.0)),
                "output": float(raw_op.get("output", 0.0)),
            }
    return copied


def _format_hm(hour: int, minute: int) -> str | None:
    if hour == 24 and minute == 0:
        return "00:00"
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return f"{hour:02d}:{minute:02d}"
    return None


def _parse_utc_range_str(raw: Any) -> tuple[str, str] | None:
    if not isinstance(raw, str):
        return None
    m = _UTC_RANGE_RE.match(raw)
    if not m:
        return None
    start = _format_hm(int(m.group(1)), int(m.group(2)))
    end = _format_hm(int(m.group(3)), int(m.group(4)))
    if start is None or end is None:
        return None
    return start, end


def _parse_openrouter_utc_int(raw: Any) -> str | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    if val < 0 or val > 2400:
        return None
    return _format_hm(val // 100, val % 100)


def _normalize_weekdays(raw: Any) -> list[int]:
    if raw is None:
        return list(_ALL_WEEKDAYS)
    if not isinstance(raw, (list, tuple)):
        return []
    out: set[int] = set()
    for item in raw:
        if isinstance(item, bool):
            continue
        if isinstance(item, int) and 1 <= item <= 7:
            out.add(item)
        elif isinstance(item, str):
            mapped = _WEEKDAY_NAME_MAP.get(item.strip().lower())
            if mapped is not None:
                out.add(mapped)
    return sorted(out)


def _dedupe_windows(windows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, tuple[int, ...]]] = set()
    result: list[dict[str, Any]] = []
    for w in windows:
        start = str(w.get("start_utc") or "")
        end = str(w.get("end_utc") or "")
        days = tuple(int(d) for d in (w.get("weekdays") or ()) if 1 <= int(d) <= 7)
        if not start or not end or not days:
            continue
        sig = (start, end, days)
        if sig in seen:
            continue
        seen.add(sig)
        result.append({"start_utc": start, "end_utc": end, "weekdays": list(days)})
        if len(result) >= _MAX_OFF_PEAK_WINDOWS:
            break
    return result


def _normalize_off_peak_spec(
    windows: Sequence[dict[str, Any]],
    input_val: Any,
    output_val: Any,
    cache_read_val: Any = None,
    cache_write_val: Any = None,
    *,
    base: Mapping[str, Any],
    scale: float = 1.0,
) -> dict[str, Any] | None:
    clean_windows = _dedupe_windows(windows)
    if not clean_windows:
        return None
    inp = _to_price(input_val, scale=scale)
    out = _to_price(output_val, scale=scale)
    if inp is None and out is None:
        return None
    cr = _to_price(cache_read_val, scale=scale)
    cw = _to_price(cache_write_val, scale=scale)
    return {
        "windows": clean_windows,
        "input": inp if inp is not None else float(base.get("input", 0.0)),
        "cache_read": cr if cr is not None else float(base.get("cache_read", 0.0)),
        "cache_write": cw if cw is not None else float(base.get("cache_write", 0.0)),
        "output": out if out is not None else float(base.get("output", 0.0)),
    }


def _to_price(raw: Any, *, scale: float = 1.0) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw) * scale
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val < 0.0 or val > _MAX_PRICE_PER_MILLION:
        return None
    return round(val, 4)


def _normalize_threshold(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0.0 or val > _MAX_CONTEXT_TOKENS:
        return None
    tokens = int(round(val))
    if tokens <= 0 or tokens > _MAX_CONTEXT_TOKENS:
        return None
    # Normalize inclusive off-by-one catalog boundaries (e.g. 200001 -> 200000, 272001 -> 272000).
    if tokens > 1000 and (tokens - 1) % 1000 == 0:
        tokens -= 1
    return tokens


def _normalize_price_spec(
    input_val: Any,
    output_val: Any,
    cache_read_val: Any = None,
    cache_write_val: Any = None,
    *,
    scale: float = 1.0,
) -> CatalogEntry | None:
    inp = _to_price(input_val, scale=scale)
    out = _to_price(output_val, scale=scale)
    if inp is None and out is None:
        return None
    cr = _to_price(cache_read_val, scale=scale)
    cw = _to_price(cache_write_val, scale=scale)
    return {
        "input": inp if inp is not None else 0.0,
        "cache_read": cr if cr is not None else 0.0,
        "cache_write": cw if cw is not None else 0.0,
        "output": out if out is not None else 0.0,
    }


def _normalize_tier_spec(
    threshold_raw: Any,
    input_val: Any,
    output_val: Any,
    cache_read_val: Any = None,
    cache_write_val: Any = None,
    *,
    base: Mapping[str, Any],
    scale: float = 1.0,
) -> dict[str, Any] | None:
    threshold = _normalize_threshold(threshold_raw)
    if threshold is None:
        return None
    inp = _to_price(input_val, scale=scale)
    out = _to_price(output_val, scale=scale)
    if inp is None and out is None:
        return None
    cr = _to_price(cache_read_val, scale=scale)
    cw = _to_price(cache_write_val, scale=scale)
    return {
        "min_context_tokens": threshold,
        "input": inp if inp is not None else float(base.get("input", 0.0)),
        "cache_read": cr if cr is not None else float(base.get("cache_read", 0.0)),
        "cache_write": cw if cw is not None else float(base.get("cache_write", 0.0)),
        "output": out if out is not None else float(base.get("output", 0.0)),
    }


def _attach_tiers(spec: CatalogEntry, raw_tiers: Sequence[dict[str, Any]]) -> CatalogEntry:
    by_threshold: dict[int, dict[str, Any]] = {}
    for item in raw_tiers:
        threshold = item.get("min_context_tokens")
        if isinstance(threshold, int) and threshold not in by_threshold:
            by_threshold[threshold] = item
    if by_threshold:
        spec["tiers"] = [by_threshold[k] for k in sorted(by_threshold)[:_MAX_TIERS]]
    return spec


def _same_host_https_redirect(source_url: str, target_url: str) -> bool:
    src = urlsplit(source_url)
    dst = urlsplit(target_url)
    return (
        dst.scheme == "https"
        and bool(dst.hostname)
        and dst.hostname == src.hostname
        and dst.username is None
        and dst.password is None
    )


def _default_fetcher(url: str, max_bytes: int, timeout: float) -> bytes:
    raw, status, _, _ = fetch_bounded_bytes(
        url,
        max_bytes=max_bytes,
        headers={"User-Agent": "ModPort-Desktop/2.0", "Accept": "application/json"},
        timeout=timeout,
        max_redirects=2,
        validate_redirect=_same_host_https_redirect,
        raise_for_status=False,
        overflow_message=f"Pricing catalog exceeded size limit ({max_bytes} bytes)",
    )
    if status != 200:
        raise ValueError(f"HTTP {status}")
    return raw


def _parse_models_dev(payload: Any) -> tuple[dict[str, CatalogEntry], dict[str, CatalogEntry]]:
    """Return (by_full_key, by_model_leaf) maps from models.dev/api.json."""
    by_full: dict[str, CatalogEntry] = {}
    by_leaf: dict[str, CatalogEntry] = {}
    leaf_priority: dict[str, int] = {}
    if not isinstance(payload, Mapping):
        return by_full, by_leaf
    canonical_rank = {p: idx for idx, p in enumerate(_CANONICAL_PROVIDERS)}
    for raw_provider, pdata in payload.items():
        if not isinstance(raw_provider, str) or not isinstance(pdata, Mapping):
            continue
        provider = raw_provider.strip().lower()
        models = pdata.get("models")
        if not isinstance(models, Mapping):
            continue
        rank = canonical_rank.get(provider, len(_CANONICAL_PROVIDERS) + 1)
        for raw_model, mdata in models.items():
            if not isinstance(raw_model, str) or not isinstance(mdata, Mapping):
                continue
            cost = mdata.get("cost")
            if not isinstance(cost, Mapping):
                continue
            spec = _normalize_price_spec(
                cost.get("input"),
                cost.get("output"),
                cost.get("cache_read"),
                cost.get("cache_write"),
                scale=1.0,
            )
            if spec is None:
                continue
            tiers: list[dict[str, Any]] = []
            raw_tiers = cost.get("tiers")
            if isinstance(raw_tiers, list):
                for item in raw_tiers:
                    if not isinstance(item, Mapping):
                        continue
                    tier_meta = item.get("tier")
                    if not isinstance(tier_meta, Mapping) or str(tier_meta.get("type") or "").strip().lower() != "context":
                        continue
                    tier_spec = _normalize_tier_spec(
                        tier_meta.get("size"),
                        item.get("input"),
                        item.get("output"),
                        item.get("cache_read"),
                        item.get("cache_write"),
                        base=spec,
                        scale=1.0,
                    )
                    if tier_spec is not None:
                        tiers.append(tier_spec)
            if not tiers:
                over_200k = cost.get("context_over_200k")
                if isinstance(over_200k, Mapping):
                    tier_spec = _normalize_tier_spec(
                        200_000,
                        over_200k.get("input"),
                        over_200k.get("output"),
                        over_200k.get("cache_read"),
                        over_200k.get("cache_write"),
                        base=spec,
                        scale=1.0,
                    )
                    if tier_spec is not None:
                        tiers.append(tier_spec)
            _attach_tiers(spec, tiers)
            model_low = raw_model.strip().lower()
            if not model_low:
                continue
            by_full[f"{provider}/{model_low}"] = spec
            leaf = model_low.rsplit("/", 1)[-1]
            if leaf and (
                leaf not in leaf_priority
                or rank < leaf_priority[leaf]
                or (rank == leaf_priority[leaf] and "tiers" in spec and "tiers" not in by_leaf[leaf])
            ):
                by_leaf[leaf] = spec
                leaf_priority[leaf] = rank
    return by_full, by_leaf


def _parse_openrouter(payload: Any) -> tuple[dict[str, CatalogEntry], dict[str, CatalogEntry]]:
    """Return (by_full_key, by_model_leaf) maps from openrouter.ai/api/v1/models."""
    by_full: dict[str, CatalogEntry] = {}
    by_leaf: dict[str, CatalogEntry] = {}
    if not isinstance(payload, Mapping):
        return by_full, by_leaf
    items = payload.get("data")
    if not isinstance(items, list):
        return by_full, by_leaf
    for item in items:
        if not isinstance(item, Mapping):
            continue
        raw_id = item.get("id")
        pricing = item.get("pricing")
        if not isinstance(raw_id, str) or not isinstance(pricing, Mapping):
            continue
        model_key = raw_id.strip().lower()
        if not model_key:
            continue
        # Skip OpenRouter virtual/auto routers that expose negative sentinel prices.
        spec = _normalize_price_spec(
            pricing.get("prompt"),
            pricing.get("completion"),
            pricing.get("input_cache_read"),
            pricing.get("input_cache_write"),
            scale=1_000_000.0,
        )
        if spec is None:
            continue
        tiers: list[dict[str, Any]] = []
        utc_overrides: list[tuple[dict[str, Any], dict[str, float]]] = []
        overrides = pricing.get("overrides")
        if isinstance(overrides, list):
            for ov in overrides:
                if not isinstance(ov, Mapping):
                    continue
                is_utc = any(k in ov for k in ("utc_days", "utc_start", "utc_end"))
                if is_utc:
                    if "min_prompt_tokens" in ov:
                        continue
                    days = _normalize_weekdays(ov.get("utc_days"))
                    if not days:
                        continue
                    if "utc_start" in ov or "utc_end" in ov:
                        start_hm = _parse_openrouter_utc_int(ov.get("utc_start"))
                        end_hm = _parse_openrouter_utc_int(ov.get("utc_end"))
                        if start_hm is None or end_hm is None:
                            continue
                    else:
                        start_hm, end_hm = "00:00", "00:00"
                    ov_rate = _normalize_off_peak_spec(
                        [{"start_utc": start_hm, "end_utc": end_hm, "weekdays": days}],
                        ov.get("prompt"),
                        ov.get("completion"),
                        ov.get("input_cache_read"),
                        ov.get("input_cache_write"),
                        base=spec,
                        scale=1_000_000.0,
                    )
                    if ov_rate is not None:
                        utc_overrides.append((
                            ov_rate["windows"][0],
                            {
                                "input": ov_rate["input"],
                                "cache_read": ov_rate["cache_read"],
                                "cache_write": ov_rate["cache_write"],
                                "output": ov_rate["output"],
                            },
                        ))
                    continue
                if "min_prompt_tokens" not in ov:
                    continue
                tier_spec = _normalize_tier_spec(
                    ov.get("min_prompt_tokens"),
                    ov.get("prompt"),
                    ov.get("completion"),
                    ov.get("input_cache_read"),
                    ov.get("input_cache_write"),
                    base=spec,
                    scale=1_000_000.0,
                )
                if tier_spec is not None:
                    tiers.append(tier_spec)
        if utc_overrides:
            # OpenRouter sometimes publishes the off-peak discount price as the top-level rate
            # while listing both peak and off-peak windows in overrides. Separate peak (base) vs off-peak.
            def _rate_rank(r: Mapping[str, float]) -> tuple[float, float, float]:
                return (round(r["input"] + r["output"], 6), r["input"], r["output"])

            base_rate = {
                "input": float(spec["input"]),
                "cache_read": float(spec["cache_read"]),
                "cache_write": float(spec["cache_write"]),
                "output": float(spec["output"]),
            }
            all_rates = [base_rate, *(r for _, r in utc_overrides)]
            peak_rate = max(all_rates, key=_rate_rank)
            low_rate = min((r for _, r in utc_overrides), key=_rate_rank)
            if _rate_rank(low_rate) < _rate_rank(peak_rate):
                spec["input"] = peak_rate["input"]
                spec["cache_read"] = peak_rate["cache_read"]
                spec["cache_write"] = peak_rate["cache_write"]
                spec["output"] = peak_rate["output"]
                low_windows = _dedupe_windows([w for w, r in utc_overrides if _rate_rank(r) == _rate_rank(low_rate)])
                if low_windows:
                    spec["off_peak"] = {
                        "windows": low_windows,
                        **low_rate,
                    }
        _attach_tiers(spec, tiers)
        by_full[model_key] = spec
        by_full[f"openrouter/{model_key}"] = spec
        if "/" in model_key:
            leaf = model_key.split("/", 1)[1]
            if leaf and ":" not in leaf and leaf not in by_leaf:
                by_leaf[leaf] = spec
    return by_full, by_leaf


def _parse_litellm(payload: Any) -> tuple[dict[str, CatalogEntry], dict[str, CatalogEntry]]:
    """Return (by_full_key, by_model_leaf) maps from LiteLLM model_prices_and_context_window.json."""
    by_full: dict[str, CatalogEntry] = {}
    by_leaf: dict[str, CatalogEntry] = {}
    if not isinstance(payload, Mapping):
        return by_full, by_leaf
    for raw_key, entry in payload.items():
        if not isinstance(raw_key, str) or raw_key == "sample_spec" or not isinstance(entry, Mapping):
            continue
        cache_read_raw = entry.get("cache_read_input_token_cost")
        if cache_read_raw is None:
            cache_read_raw = entry.get("explicit_cache_read_input_token_cost")
        spec = _normalize_price_spec(
            entry.get("input_cost_per_token"),
            entry.get("output_cost_per_token"),
            cache_read_raw,
            entry.get("cache_creation_input_token_cost"),
            scale=1_000_000.0,
        )
        tiered_raw = entry.get("tiered_pricing")
        pending_range_tiers: list[tuple[Any, Mapping[str, Any]]] = []
        if isinstance(tiered_raw, list):
            for tier_entry in tiered_raw:
                if not isinstance(tier_entry, Mapping):
                    continue
                rng = tier_entry.get("range")
                if not isinstance(rng, list) or len(rng) != 2:
                    continue
                low_raw = rng[0]
                if low_raw is None or isinstance(low_raw, bool):
                    continue
                try:
                    low_val = float(low_raw)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(low_val) or low_val < 0.0:
                    continue
                t_cr = tier_entry.get("cache_read_input_token_cost")
                if t_cr is None:
                    t_cr = tier_entry.get("explicit_cache_read_input_token_cost")
                if low_val == 0.0:
                    if spec is None:
                        spec = _normalize_price_spec(
                            tier_entry.get("input_cost_per_token"),
                            tier_entry.get("output_cost_per_token"),
                            t_cr,
                            tier_entry.get("cache_creation_input_token_cost"),
                            scale=1_000_000.0,
                        )
                else:
                    pending_range_tiers.append((low_val, tier_entry))
        if spec is None:
            continue
        tiers: list[dict[str, Any]] = []
        seen_thresholds: set[int] = set()
        for low_val, tier_entry in pending_range_tiers:
            t_cr = tier_entry.get("cache_read_input_token_cost")
            if t_cr is None:
                t_cr = tier_entry.get("explicit_cache_read_input_token_cost")
            tier_spec = _normalize_tier_spec(
                low_val,
                tier_entry.get("input_cost_per_token"),
                tier_entry.get("output_cost_per_token"),
                t_cr,
                tier_entry.get("cache_creation_input_token_cost"),
                base=spec,
                scale=1_000_000.0,
            )
            if tier_spec is not None:
                tiers.append(tier_spec)
                seen_thresholds.add(tier_spec["min_context_tokens"])

        above_buckets: dict[int, dict[str, Any]] = {}
        for field_name, field_val in entry.items():
            if not isinstance(field_name, str):
                continue
            m = _LITELLM_ABOVE_KEY_RE.match(field_name)
            if not m:
                continue
            metric = m.group(1)
            threshold = int(m.group(2)) * 1000
            if threshold in seen_thresholds:
                continue
            above_buckets.setdefault(threshold, {})[metric] = field_val
        for threshold, bucket in sorted(above_buckets.items()):
            tier_spec = _normalize_tier_spec(
                threshold,
                bucket.get("input_cost_per_token"),
                bucket.get("output_cost_per_token"),
                bucket.get("cache_read_input_token_cost"),
                bucket.get("cache_creation_input_token_cost"),
                base=spec,
                scale=1_000_000.0,
            )
            if tier_spec is not None:
                tiers.append(tier_spec)

        _attach_tiers(spec, tiers)
        raw_op = entry.get("off_peak_pricing")
        if isinstance(raw_op, Mapping):
            op_windows: list[dict[str, Any]] = []
            raw_win_list = raw_op.get("windows")
            if isinstance(raw_win_list, list):
                for win in raw_win_list:
                    if not isinstance(win, Mapping):
                        continue
                    days = _normalize_weekdays(win.get("weekdays"))
                    if not days:
                        continue
                    hours_field = win.get("hours_utc")
                    hour_items = [hours_field] if isinstance(hours_field, str) else (
                        hours_field if isinstance(hours_field, list) else []
                    )
                    for hr in hour_items:
                        parsed_rng = _parse_utc_range_str(hr)
                        if parsed_rng is not None:
                            op_windows.append({
                                "start_utc": parsed_rng[0],
                                "end_utc": parsed_rng[1],
                                "weekdays": days,
                            })
            elif "hours_utc" in raw_op:
                days = _normalize_weekdays(raw_op.get("weekdays"))
                hours_field = raw_op.get("hours_utc")
                hour_items = [hours_field] if isinstance(hours_field, str) else (
                    hours_field if isinstance(hours_field, list) else []
                )
                for hr in hour_items:
                    parsed_rng = _parse_utc_range_str(hr)
                    if parsed_rng is not None and days:
                        op_windows.append({
                            "start_utc": parsed_rng[0],
                            "end_utc": parsed_rng[1],
                            "weekdays": days,
                        })
            op_cr = raw_op.get("cache_read_input_token_cost")
            if op_cr is None:
                op_cr = raw_op.get("explicit_cache_read_input_token_cost")
            op_spec = _normalize_off_peak_spec(
                op_windows,
                raw_op.get("input_cost_per_token"),
                raw_op.get("output_cost_per_token"),
                op_cr,
                raw_op.get("cache_creation_input_token_cost"),
                base=spec,
                scale=1_000_000.0,
            )
            if op_spec is not None:
                spec["off_peak"] = op_spec
        key_low = raw_key.strip().lower()
        if not key_low:
            continue
        by_full[key_low] = spec
        leaf = key_low.rsplit("/", 1)[-1]
        if leaf and leaf not in by_leaf and "/" not in key_low:
            by_leaf[leaf] = spec
    # Fill leaf fallback from prefixed entries when no unprefixed entry existed.
    for key_low, spec in by_full.items():
        if "/" in key_low:
            leaf = key_low.rsplit("/", 1)[-1]
            if leaf and (
                leaf not in by_leaf
                or ("tiers" in spec and "tiers" not in by_leaf[leaf] and leaf not in by_full)
            ):
                by_leaf[leaf] = spec
    return by_full, by_leaf


_PARSERS: dict[str, Callable[[Any], tuple[dict[str, CatalogEntry], dict[str, CatalogEntry]]]] = {
    "models.dev": _parse_models_dev,
    "openrouter": _parse_openrouter,
    "litellm": _parse_litellm,
}


def _load_source_catalog(
    name: str,
    url: str,
    max_bytes: int,
    timeout: float,
    *,
    fetcher: CatalogFetcher,
    use_cache: bool,
    force_refresh: bool,
) -> tuple[str, dict[str, CatalogEntry] | None, dict[str, CatalogEntry] | None, str | None]:
    now = time.monotonic()
    if use_cache and not force_refresh:
        with _CACHE_LOCK:
            cached = _CATALOG_CACHE.get(name)
            if cached is not None and now - cached[0] < _CACHE_TTL_SECONDS:
                return name, cached[1], cached[2], None
    try:
        raw = fetcher(url, max_bytes, timeout)
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        by_full, by_leaf = _PARSERS[name](parsed)
        if use_cache:
            with _CACHE_LOCK:
                _CATALOG_CACHE[name] = (time.monotonic(), by_full, by_leaf)
        return name, by_full, by_leaf, None
    except (OSError, ValueError, httpx.HTTPError, TimeoutError) as exc:
        return name, None, None, f"{name}: {str(exc)[:180]}"


def clear_pricing_cache() -> None:
    with _CACHE_LOCK:
        _CATALOG_CACHE.clear()


def _is_local_provider(provider_id: str, base_url: str | None) -> bool:
    if provider_id.strip().lower() in _LOCAL_PROVIDER_IDS:
        return True
    if base_url:
        host = (urlsplit(base_url.strip()).hostname or "").lower()
        if host in _LOCAL_HOSTS or host.endswith(".local"):
            return True
    return False


def _provider_hints(provider_id: str, base_url: str | None, model_id: str) -> tuple[str, ...]:
    hints: list[str] = []

    def _add(val: str) -> None:
        v = val.strip().lower()
        if v and v not in hints:
            hints.append(v)

    pid = provider_id.strip().lower()
    if base_url:
        host = (urlsplit(base_url.strip()).hostname or "").lower()
        for suffix, mapped in _HOST_HINT_RULES:
            if host == suffix or host.endswith("." + suffix):
                for item in mapped:
                    _add(item)
    if pid in _PROVIDER_ALIAS_MAP:
        for item in _PROVIDER_ALIAS_MAP[pid]:
            _add(item)
    _add(pid)
    if "/" in model_id:
        embedded = model_id.split("/", 1)[0].strip().lower()
        if embedded in _PROVIDER_ALIAS_MAP:
            for item in _PROVIDER_ALIAS_MAP[embedded]:
                _add(item)
        _add(embedded)
    return tuple(hints)


def _model_variants(model_id: str) -> list[str]:
    """Generate ordered normalized model ID candidates (exact first, fuzzy last)."""
    low = model_id.strip().lower()
    if not low:
        return []
    candidates: list[str] = []

    def _add(val: str) -> None:
        v = val.strip().lower()
        if v and v not in candidates:
            candidates.append(v)

    _add(low)
    leaf = low.rsplit("/", 1)[-1]
    _add(leaf)

    # Swap minor-version separators like claude-sonnet-4-6 <-> claude-sonnet-4.6
    for base in list(candidates):
        _add(re.sub(r"(?<=\d)\.(?=\d)", "-", base))
        _add(re.sub(r"(?<=\d)-(?=\d)", ".", base))

    # Trailing date tag fallback (e.g., -20260219 or -0731)
    for base in list(candidates):
        stripped = _DATE_SUFFIX_RE.sub("", base)
        if stripped and stripped != base:
            _add(stripped)
    return candidates


def _lookup_across_catalogs(
    catalogs: Mapping[str, tuple[Mapping[str, CatalogEntry], Mapping[str, CatalogEntry]]],
    hints: Sequence[str],
    variants: Sequence[str],
    *,
    require_off_peak: bool = False,
    include_off_peak: bool = True,
) -> tuple[CatalogEntry, str] | None:
    ordered_sources = [
        (src_name, catalogs[src_name])
        for src_name, _, _, _ in PRICING_SOURCES
        if src_name in catalogs
    ]

    def _accept(hit: CatalogEntry | None) -> bool:
        return hit is not None and (not require_off_peak or bool(hit.get("off_peak")))

    # 1. Preferred provider + variant exact match across all sources in priority order
    for src_name, (by_full, _) in ordered_sources:
        for hint in hints:
            for var in variants:
                hit = by_full.get(f"{hint}/{var}")
                if _accept(hit):
                    return _copy_catalog_entry(hit, include_off_peak=include_off_peak), src_name
    # 2. Direct vendor-qualified full-key match (e.g. model_id already has vendor prefix like openai/gpt-5)
    for src_name, (by_full, _) in ordered_sources:
        for var in variants:
            if "/" in var:
                hit = by_full.get(var)
                if _accept(hit):
                    return _copy_catalog_entry(hit, include_off_peak=include_off_peak), src_name
    # 3. Canonical leaf fallback across all sources in priority order
    for src_name, (_, by_leaf) in ordered_sources:
        for var in variants:
            leaf = var.rsplit("/", 1)[-1]
            hit = by_leaf.get(leaf)
            if _accept(hit):
                return _copy_catalog_entry(hit, include_off_peak=include_off_peak), src_name
    return None


def _lookup_builtin(
    hints: Sequence[str],
    variants: Sequence[str],
    *,
    include_off_peak: bool = False,
) -> CatalogEntry | None:
    for hint in hints:
        for var in variants:
            hit = BUILTIN_REFERENCE_PRICES.get(f"{hint}/{var}")
            if hit is not None:
                return _copy_catalog_entry(hit, include_off_peak=include_off_peak)
    for var in variants:
        if var in BUILTIN_REFERENCE_PRICES:
            return _copy_catalog_entry(BUILTIN_REFERENCE_PRICES[var], include_off_peak=include_off_peak)
        leaf = var.rsplit("/", 1)[-1]
        for bkey, bval in BUILTIN_REFERENCE_PRICES.items():
            if bkey.endswith("/" + leaf):
                return _copy_catalog_entry(bval, include_off_peak=include_off_peak)
    return None


def fetch_model_prices(
    models: Sequence[Mapping[str, Any]],
    *,
    force_refresh: bool = False,
    fetcher: CatalogFetcher | None = None,
) -> dict[str, Any]:
    """Resolve USD/1M token pricing for configured models from public pricing APIs."""
    eff_fetcher = fetcher or _default_fetcher
    use_cache = fetcher is None

    catalogs: dict[str, tuple[dict[str, CatalogEntry], dict[str, CatalogEntry]]] = {}
    sources_ok: list[str] = []
    errors: list[str] = []

    with ThreadPoolExecutor(max_workers=len(PRICING_SOURCES)) as pool:
        futures = [
            pool.submit(
                _load_source_catalog,
                name,
                url,
                max_bytes,
                timeout,
                fetcher=eff_fetcher,
                use_cache=use_cache,
                force_refresh=force_refresh,
            )
            for name, url, max_bytes, timeout in PRICING_SOURCES
        ]
        for fut in futures:
            name, by_full, by_leaf, err = fut.result()
            if by_full is not None and by_leaf is not None:
                catalogs[name] = (by_full, by_leaf)
                sources_ok.append(name)
            elif err:
                errors.append(err)

    resolved_prices: dict[str, CatalogEntry] = {}
    matched_sources: dict[str, str] = {}
    unmatched: list[str] = []

    for item in models:
        provider_id = str(item.get("provider_id") or "").strip()
        model_id = str(item.get("model_id") or "").strip()
        key = str(item.get("key") or (f"{provider_id}/{model_id}" if provider_id and model_id else "")).strip()
        base_url = str(item.get("base_url") or "").strip() or None
        if not key or not model_id:
            continue

        if _is_local_provider(provider_id, base_url):
            resolved_prices[key] = {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0}
            matched_sources[key] = "local"
            continue

        want_off_peak = bool(item.get("off_peak_pricing", False))
        hints = _provider_hints(provider_id, base_url, model_id)
        variants = _model_variants(model_id)

        found: CatalogEntry | None = None
        found_source: str | None = None
        matched: tuple[CatalogEntry, str] | None = None
        if want_off_peak:
            matched = _lookup_across_catalogs(
                catalogs,
                hints,
                variants,
                require_off_peak=True,
                include_off_peak=True,
            )
        if matched is None:
            matched = _lookup_across_catalogs(
                catalogs,
                hints,
                variants,
                require_off_peak=False,
                include_off_peak=want_off_peak,
            )
        if matched is not None:
            found, found_source = matched

        if found is None:
            hit = _lookup_builtin(hints, variants, include_off_peak=want_off_peak)
            if hit is not None:
                found = hit
                found_source = "builtin"

        if found is not None and found_source is not None:
            resolved_prices[key] = found
            matched_sources[key] = found_source
        else:
            unmatched.append(key)

    return {
        "prices": resolved_prices,
        "matched_sources": matched_sources,
        "sources": sources_ok,
        "matched_count": len(resolved_prices),
        "unmatched_models": unmatched,
        "errors": errors,
    }
