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


def target_build_requirements(manifest: Any) -> dict[str, Any]:
    return {
        "build_file": "build.gradle",
        "properties_file": "gradle.properties",
        "properties": {
            "minecraft_version": manifest.minecraft_version or manifest.request.target_minecraft,
            "neo_version": manifest.neoforge_version,
        },
        "property_aliases": {
            "minecraft_version": ["minecraft_version", "mc_version"],
            "neo_version": ["neo_version", "neoforge_version"],
        },
        "java_version": str(manifest.java_version),
    }


__all__ = ["ExecutionError", "FORMAT_VERSION", "RetryPolicy", "json_copy", "target_build_requirements"]
