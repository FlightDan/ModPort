"""Run/stage deadline helpers complementing Dispatcher SDK BudgetLedger."""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
import os
import time
from typing import Any, Mapping

from .models import Budget

SDK_LEASE_SECONDS = 30.0
UNLIMITED_BUDGET_ENV = "MODPORT_UNLIMITED_BUDGET"
UNLIMITED_AGENT_SPEC_SECONDS = 315_360_000
UNLIMITED_ADAPTER_MAX_TURNS = 1_000_000
UNLIMITED_MODEL_HTTP_TIMEOUT = 1800.0


def _finite(value: Any, name: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite")
    return parsed


def _positive(value: Any, name: str) -> float:
    parsed = _finite(value, name)
    if parsed <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return parsed


@dataclass(frozen=True, slots=True)
class DeadlineBudget:
    """Absolute deadlines with one explicitly recorded settlement reserve."""

    run_deadline: float | None
    stage_deadline: float
    effective_deadline: float
    work_deadline: float
    settlement_reserve: float

    def remaining_work(self, *, now: float | None = None) -> float:
        current = time.time() if now is None else _finite(now, "current time")
        return self.work_deadline - current

    def remaining_settlement(self, *, now: float | None = None) -> float:
        current = time.time() if now is None else _finite(now, "current time")
        return self.effective_deadline - current

    def timeout(self, maximum: float, *, now: float | None = None) -> float:
        limit = _positive(maximum, "maximum workload timeout")
        remaining = self.remaining_work(now=now)
        if remaining <= 0:
            raise TimeoutError("execution has no remaining workload time before settlement")
        return min(limit, remaining)


def deadline_budget(
    *,
    run_deadline: float | None,
    stage_deadline: float,
    settlement_reserve: float,
) -> DeadlineBudget:
    stage = _finite(stage_deadline, "stage deadline")
    run = None if run_deadline is None else _finite(run_deadline, "run deadline")
    reserve = _finite(settlement_reserve, "settlement reserve")
    if reserve < 0:
        raise ValueError("settlement reserve must be nonnegative")
    effective = stage if run is None else min(run, stage)
    return DeadlineBudget(run, stage, effective, effective - reserve, reserve)


def current_sdk_context() -> Any | None:
    return None


def remaining_timeout(command: Any, maximum: float) -> float:
    """Return a workload timeout bounded by the Run and active command deadline."""
    maximum = _positive(maximum, "maximum workload timeout")
    payload = getattr(command, "payload", {})
    payload = payload if isinstance(payload, Mapping) else {}
    options = getattr(command, "options", None) or payload.get("options", {})
    run_deadline = options.get("deadline_epoch") if isinstance(options, Mapping) else None
    model_deadline = options.get("model_deadline_epoch") if isinstance(options, Mapping) else None
    if run_deadline is not None:
        remaining = _finite(run_deadline, "run deadline") - time.time()
        if remaining <= 0:
            raise TimeoutError("run wall-clock budget is exhausted")
        maximum = min(maximum, remaining)
    if model_deadline is not None:
        remaining = _finite(model_deadline, "model deadline") - time.time()
        if remaining <= 0:
            raise TimeoutError("execution has no remaining model time")
        maximum = min(maximum, remaining)
    return maximum


def parse_unlimited_budget_flag(raw: Any, *, name: str = UNLIMITED_BUDGET_ENV) -> bool:
    """Parse an explicit boolean flag or environment toggle for unlimited budgets."""
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        normalized = raw.strip().lower()
        if normalized in {"", "0", "false", "no", "off"}:
            return False
        if normalized in {"1", "true", "yes", "on"}:
            return True
        raise ValueError(f"{name} must be a boolean value (1/0, true/false, yes/no, on/off)")
    raise ValueError(f"{name} must be a boolean value")


def unlimited_budget_from_env(environment: Mapping[str, str] | None = None) -> bool:
    """Read the global unlimited-budget toggle from the host environment."""
    values = os.environ if environment is None else environment
    return parse_unlimited_budget_flag(values.get(UNLIMITED_BUDGET_ENV), name=UNLIMITED_BUDGET_ENV)


def apply_unlimited_budget(budget: Budget) -> Budget:
    """Clear time, token, and agent-assignment caps while keeping rework/attempt guards."""
    if not isinstance(budget, Budget):
        raise ValueError("budget must be a Budget")
    return replace(budget, max_seconds=None, max_tokens=None, max_agent_assignments=None)


def is_unlimited_budget(budget: Any) -> bool:
    """Return True when time, token, and agent-assignment caps are all unrestricted."""
    if isinstance(budget, Budget):
        return (
            budget.max_seconds is None
            and budget.max_tokens is None
            and budget.max_agent_assignments is None
        )
    if isinstance(budget, Mapping):
        return (
            "max_seconds" in budget
            and budget.get("max_seconds") is None
            and budget.get("max_tokens") is None
            and budget.get("max_agent_assignments") is None
        )
    return False


__all__ = [
    "DeadlineBudget",
    "SDK_LEASE_SECONDS",
    "UNLIMITED_ADAPTER_MAX_TURNS",
    "UNLIMITED_AGENT_SPEC_SECONDS",
    "UNLIMITED_BUDGET_ENV",
    "UNLIMITED_MODEL_HTTP_TIMEOUT",
    "apply_unlimited_budget",
    "current_sdk_context",
    "deadline_budget",
    "is_unlimited_budget",
    "parse_unlimited_budget_flag",
    "remaining_timeout",
    "unlimited_budget_from_env",
]
