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
    req = getattr(manifest, "request", None)
    loader = str(
        getattr(manifest, "effective_target_loader", None)
        or (getattr(req, "target_loader", None) if req is not None else None)
        or "neoforge"
    ).strip().lower()
    mc_ver = getattr(manifest, "minecraft_version", None) or (getattr(req, "target_minecraft", None) if req is not None else None)
    loader_ver = str(
        getattr(manifest, "effective_loader_version", None)
        or getattr(manifest, "neoforge_version", "")
    )
    if loader == "fabric":
        props = {"minecraft_version": mc_ver, "loader_version": loader_ver}
        aliases = {
            "minecraft_version": ["minecraft_version", "mc_version"],
            "loader_version": ["loader_version", "fabric_loader_version"],
        }
    elif loader == "forge":
        props = {"minecraft_version": mc_ver, "forge_version": loader_ver}
        aliases = {
            "minecraft_version": ["minecraft_version", "mc_version"],
            "forge_version": ["forge_version"],
        }
    else:
        props = {"minecraft_version": mc_ver, "neo_version": loader_ver}
        aliases = {
            "minecraft_version": ["minecraft_version", "mc_version"],
            "neo_version": ["neo_version", "neoforge_version"],
        }
    return {
        "target_loader": loader,
        "build_file": "build.gradle",
        "build_files": ("build.gradle", "build.gradle.kts"),
        "properties_file": "gradle.properties",
        "properties": props,
        "property_aliases": aliases,
        "java_version": str(manifest.java_version),
    }


__all__ = ["ExecutionError", "FORMAT_VERSION", "RetryPolicy", "json_copy", "target_build_requirements"]
