"""O(1) host storage admission for ModPort entry points."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any, Mapping


MIB = 1024 * 1024
GIB = 1024 * MIB
DEFAULT_SDK_LIMIT_BYTES = 512 * MIB
DEFAULT_SDK_SAFETY_BYTES = 64 * MIB
DEFAULT_RUN_SOFT_LIMIT_BYTES = 20 * GIB
DEFAULT_MIN_FREE_BYTES = 2 * GIB

_SDK_FILES = (
    ".modport/sdk/state.sqlite3",
    ".modport/sdk/state.sqlite3-wal",
    ".modport/sdk/state.sqlite3-shm",
    ".modport/sdk/state.sqlite3-journal",
)


class StorageBudgetError(RuntimeError):
    """A writer cannot start without violating a host storage policy."""

    def __init__(self, message: str, report: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.report = None if report is None else dict(report)


@dataclass(frozen=True, slots=True)
class StoragePolicy:
    """Finite host limits kept outside frozen Run inputs."""

    sdk_limit_bytes: int = DEFAULT_SDK_LIMIT_BYTES
    sdk_safety_bytes: int = DEFAULT_SDK_SAFETY_BYTES
    run_soft_limit_bytes: int = DEFAULT_RUN_SOFT_LIMIT_BYTES
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES

    def __post_init__(self) -> None:
        fields = {
            "sdk_limit_bytes": self.sdk_limit_bytes,
            "sdk_safety_bytes": self.sdk_safety_bytes,
            "run_soft_limit_bytes": self.run_soft_limit_bytes,
            "min_free_bytes": self.min_free_bytes,
        }
        if any(type(value) is not int or value <= 0 for value in fields.values()):
            raise ValueError("storage policy sizes must be finite positive integers")
        if self.sdk_safety_bytes < DEFAULT_SDK_SAFETY_BYTES:
            raise ValueError("SDK storage safety reserve must be at least 64 MiB")
        if self.min_free_bytes < DEFAULT_MIN_FREE_BYTES:
            raise ValueError("filesystem free-space reserve must be at least 2 GiB")
        if self.sdk_safety_bytes >= self.sdk_limit_bytes:
            raise ValueError("SDK storage safety reserve must be smaller than its limit")

    @classmethod
    def from_env(cls, environment: Mapping[str, str] | None = None) -> "StoragePolicy":
        """Load positive decimal MiB settings from the host environment."""
        values = os.environ if environment is None else environment

        def mib(name: str, default: int) -> int:
            if name not in values:
                return default
            raw = values[name]
            if not isinstance(raw, str) or re.fullmatch(r"[0-9]+", raw) is None:
                raise ValueError(f"{name} must be a positive decimal MiB integer")
            parsed = int(raw)
            if parsed <= 0:
                raise ValueError(f"{name} must be positive")
            return parsed * MIB

        return cls(
            sdk_limit_bytes=mib("MODPORT_SDK_STORAGE_LIMIT_MIB", DEFAULT_SDK_LIMIT_BYTES),
            sdk_safety_bytes=mib("MODPORT_SDK_STORAGE_SAFETY_MIB", DEFAULT_SDK_SAFETY_BYTES),
            run_soft_limit_bytes=mib("MODPORT_RUN_STORAGE_LIMIT_MIB", DEFAULT_RUN_SOFT_LIMIT_BYTES),
            min_free_bytes=mib("MODPORT_STORAGE_MIN_FREE_MIB", DEFAULT_MIN_FREE_BYTES),
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "sdk_limit_bytes": self.sdk_limit_bytes,
            "sdk_safety_bytes": self.sdk_safety_bytes,
            "run_soft_limit_bytes": self.run_soft_limit_bytes,
            "min_free_bytes": self.min_free_bytes,
        }


def _regular_size(path: Path) -> int:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
    if not stat.S_ISREG(info.st_mode):
        raise StorageBudgetError(f"storage path is not a regular file: {path.name}")
    return info.st_size


def _sdk_bytes(root: Path) -> int:
    return sum(_regular_size(root / name) for name in _SDK_FILES)


def _filesystem_probe(root: Path) -> Path:
    probe = root
    while True:
        try:
            probe.lstat()
        except FileNotFoundError:
            parent = probe.parent
            if parent == probe:
                raise StorageBudgetError(f"no existing parent filesystem for {root}")
            probe = parent
            continue
        return probe


def _message(report: Mapping[str, Any]) -> str:
    details = []
    violations = report["violations"]
    if "sdk" in violations:
        details.append(
            "sdk current=%d pending=%d limit=%d safety_reserve=%d"
            % (
                report["sdk_bytes"],
                report["pending_bytes"],
                report["policy"]["sdk_limit_bytes"],
                report["policy"]["sdk_safety_bytes"],
            )
        )
    if "free_space" in violations:
        details.append(
            "filesystem free=%d pending=%d reserve=%d"
            % (report["free_bytes"], report["pending_bytes"], report["policy"]["min_free_bytes"])
        )
    return "storage budget exceeded during phase=%s purpose=%s: %s; source storage was preserved" % (
        report["phase"],
        report["purpose"],
        "; ".join(details),
    )


def check_storage_budget(
    root: str | Path,
    *,
    policy: StoragePolicy | None = None,
    phase: str = "observation",
    pending_bytes: int = 0,
    record: bool = False,
    settlement: bool = False,
) -> dict[str, Any]:
    """Reject a prospective writer that would cross the SDK SQLite or free-space boundary."""
    del record
    if not isinstance(phase, str) or not phase or len(phase) > 128:
        raise ValueError("phase must be a non-empty string of at most 128 characters")
    if type(pending_bytes) is not int or pending_bytes < 0:
        raise ValueError("pending_bytes must be a nonnegative integer")
    if type(settlement) is not bool:
        raise ValueError("settlement must be a boolean")
    selected = policy or StoragePolicy.from_env()
    if not isinstance(selected, StoragePolicy):
        raise TypeError("policy must be a StoragePolicy")

    root_path = Path(root).absolute()
    sdk_bytes = _sdk_bytes(root_path)
    filesystem = _filesystem_probe(root_path)
    free_bytes = shutil.disk_usage(filesystem).free

    sdk_projected_bytes = sdk_bytes + pending_bytes
    sdk_admission_limit_bytes = selected.sdk_limit_bytes - selected.sdk_safety_bytes
    sdk_remaining_bytes = max(0, selected.sdk_limit_bytes - sdk_projected_bytes)
    sdk_limit_bytes = selected.sdk_limit_bytes if settlement else sdk_admission_limit_bytes
    violations = []
    if sdk_projected_bytes > sdk_limit_bytes:
        violations.append("sdk")
    if free_bytes < pending_bytes + selected.min_free_bytes:
        violations.append("free_space")

    report: dict[str, Any] = {
        "schema_version": 1,
        "phase": phase,
        "purpose": "settlement" if settlement else "admission",
        "status": "rejected" if violations else "ok",
        "sdk_bytes": sdk_bytes,
        "sdk_projected_bytes": sdk_projected_bytes,
        "sdk_admission_limit_bytes": sdk_admission_limit_bytes,
        "sdk_remaining_bytes": sdk_remaining_bytes,
        "sdk_safety_available_bytes": min(selected.sdk_safety_bytes, sdk_remaining_bytes),
        "sdk_safety_used_bytes": min(
            selected.sdk_safety_bytes, max(0, sdk_projected_bytes - sdk_admission_limit_bytes)
        ),
        "pending_bytes": pending_bytes,
        "free_bytes": free_bytes,
        "free_after_pending_bytes": max(0, free_bytes - pending_bytes),
        "filesystem_path": str(filesystem),
        "policy": selected.to_dict(),
        "violations": violations,
    }
    if violations:
        raise StorageBudgetError(_message(report), report)
    return report


__all__ = [
    "StorageBudgetError",
    "StoragePolicy",
    "check_storage_budget",
]
