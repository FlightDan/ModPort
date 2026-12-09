"""Public API for the ModPort 2.0.0 workflow operations package."""

__version__ = "2.0.0"

from .contracts import ExecutionError, RetryPolicy
from .manifest import (
    canonical_json,
    manifest_sha256,
    select_neoforge_candidate,
    select_neoforge_version,
    sha256,
    validate_manifest,
    validate_migration_request,
)
from .models import Budget, LockedManifest, MigrationRequest, NeoForgeVersionCandidate, SkillReference

_LAZY_EXPORTS = {
    "MigrationOperations": ".operations",
    "MigrationRun": ".operations",
    "WorkflowDefinition": ".workflow",
    "compile_migration_workflow": ".workflow",
}


def __getattr__(name: str):
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})


__all__ = [
    "__version__", "Budget", "ExecutionError", "LockedManifest", "MigrationOperations",
    "MigrationRequest", "MigrationRun", "NeoForgeVersionCandidate", "RetryPolicy",
    "SkillReference", "WorkflowDefinition", "canonical_json", "compile_migration_workflow",
    "manifest_sha256", "select_neoforge_candidate", "select_neoforge_version", "sha256",
    "validate_manifest", "validate_migration_request",
]
