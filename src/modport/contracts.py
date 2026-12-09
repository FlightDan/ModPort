"""ModPort 2.0.0 core value helpers and execution error primitives."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from typing import Any

FORMAT_VERSION = 2


def json_copy(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False))


class ExecutionError(RuntimeError):
    """Execution-level error surfaced by deterministic or host verification steps."""

    def __init__(
        self,
        message: str = "",
        *,
        code: str = "execution_error",
        retryable: bool = False,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = str(code)
        self.retryable = bool(retryable)
        self.details = dict(details or {})


@dataclass(frozen=True)
class RetryPolicy:
    """Retry budget attached to a stage or workflow supervision policy."""

    max_attempts: int = 1


__all__ = ["ExecutionError", "FORMAT_VERSION", "RetryPolicy", "json_copy"]
