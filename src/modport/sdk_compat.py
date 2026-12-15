"""Read-only preflight and single-DB state inspection for dispatcher-sdk 0.9.0.dev2."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import sqlite3
from typing import Any
from urllib.parse import quote

import dispatcher_sdk
from dispatcher_sdk.workflows.store import WORKFLOW_SCHEMA_VERSION

SDK_VERSION = "0.9.0.dev2"
COMPATIBLE_RUN_SDK_VERSIONS = frozenset({"0.9.0.dev0", "0.9.0.dev1", "0.9.0.dev2"})
SINGLE_DB_SCHEMA_VERSION = int(WORKFLOW_SCHEMA_VERSION)
POSIX_CONTAINMENT_PROOF = "posix_containment_and_supervisor_gone"
LOCAL_PROCESS_CLEANUP_CODES = ("runtime_supervisor_reaped", POSIX_CONTAINMENT_PROOF)

_REQUIRED_SINGLE_DB_TABLES = frozenset({
    "wf_runs", "wf_tickets", "wf_snapshots", "wf_waits",
    "wf_effects", "wf_trace", "sdk_invocations", "sdk_budgets", "sdk_kv_meta",
})
_LEGACY_SPLIT_DB_NAMES = (
    "control.sqlite3", "kernel.sqlite3", "orchestrator.sqlite3",
    "agent_control.sqlite3", "settlement_journal.sqlite3", "workspace.sqlite3",
)


class SDKCompatibilityError(ValueError):
    """The imported SDK or existing storage cannot support this deployment."""


def sdk_state_dir(run_dir: str | Path) -> Path:
    """Return the canonical single-DB SDK state directory inside a Run."""
    return Path(run_dir).resolve() / ".modport" / "sdk"


def sdk_state_db_path(run_dir: str | Path) -> Path:
    """Return the single SQLite DB file maintained by dispatcher-sdk."""
    return sdk_state_dir(run_dir) / "state.sqlite3"


def open_sdk_state_readonly(path: str | Path) -> sqlite3.Connection:
    """Open an existing `state.sqlite3` strictly read-only (`?mode=ro` + `query_only=ON`)."""
    resolved = Path(path).resolve()
    uri = f"file:{quote(str(resolved))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("BEGIN")
    return conn


def _has_legacy_split_stores(root: Path) -> list[str]:
    found = [str(root / name) for name in _LEGACY_SPLIT_DB_NAMES if (root / name).exists() or (root / name).is_symlink()]
    old_ctrl = root / ".modport" / "agents" / "control.sqlite3"
    if old_ctrl.exists() or old_ctrl.is_symlink():
        found.append(str(old_ctrl))
    return found


def sdk_release() -> str:
    """Validate installed dispatcher-sdk version and required 0.9.0.dev2 cleanroom APIs."""
    version = getattr(dispatcher_sdk, "__version__", None)
    if version != SDK_VERSION:
        raise SDKCompatibilityError(
            f"ModPort requires dispatcher-sdk {SDK_VERSION}; observed {version!r}. "
            "Install matching SDK source and distribution before opening writers."
        )
    required = (
        "AgentApp", "ApplicationSpec", "DatabaseManager", "DurableAgentRuntime",
        "RecoveryRequiredError", "WorkflowEngine", "run_supervised_subprocess",
        "workflow", "step", "Role",
    )
    missing = [name for name in required if getattr(dispatcher_sdk, name, None) is None]
    if missing:
        raise SDKCompatibilityError(f"dispatcher-sdk {SDK_VERSION} is missing required cleanroom APIs: {', '.join(missing)}")
    if int(WORKFLOW_SCHEMA_VERSION) != SINGLE_DB_SCHEMA_VERSION:
        raise SDKCompatibilityError(f"Unexpected dispatcher-sdk WORKFLOW_SCHEMA_VERSION={WORKFLOW_SCHEMA_VERSION!r}")
    return SDK_VERSION


def require_agent_control() -> None:
    """Verify embedded cleanroom `AgentApp` and `DurableAgentRuntime` support."""
    sdk_release()
    from dispatcher_sdk.agents.app import AgentApp
    from dispatcher_sdk.agents.durable_runtime import DurableAgentRuntime

    if not callable(getattr(AgentApp, "invoke", None)) or not callable(getattr(AgentApp, "terminate", None)) or not callable(getattr(DurableAgentRuntime, "execute", None)):
        raise SDKCompatibilityError(f"dispatcher-sdk {SDK_VERSION} lacks embedded AgentApp/DurableAgentRuntime capabilities.")


def sdk_module_identity() -> dict[str, Any]:
    version = sdk_release()
    return {
        "module": "dispatcher_sdk", "source_version": version, "distribution_version": version,
        "workflow_schema_version": SINGLE_DB_SCHEMA_VERSION, "storage_layout": "single_db",
        "database_file": "state.sqlite3",
    }


def _inspect_single_db_file(db_path: Path) -> dict[str, Any]:
    if not db_path.exists() and not db_path.is_symlink():
        return {"name": "state", "path": str(db_path), "exists": False, "status": "missing", "tables": [], "schema_version": SINGLE_DB_SCHEMA_VERSION}
    if db_path.is_symlink() or not db_path.is_file():
        return {"name": "state", "path": str(db_path), "exists": True, "status": "unsupported", "tables": [], "reason": "state.sqlite3 must be a regular non-symlink file"}
    try:
        conn = open_sdk_state_readonly(db_path)
        try:
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
            missing_tables = sorted(_REQUIRED_SINGLE_DB_TABLES - tables)
            inv_count = int(conn.execute("SELECT COUNT(*) FROM sdk_invocations").fetchone()[0]) if "sdk_invocations" in tables else 0
            run_count = int(conn.execute("SELECT COUNT(*) FROM wf_runs").fetchone()[0]) if "wf_runs" in tables else 0
        finally:
            conn.close()
    except (sqlite3.Error, ValueError, TypeError) as exc:
        return {"name": "state", "path": str(db_path), "exists": True, "status": "unsupported", "tables": [], "reason": f"{type(exc).__name__}: {exc}"}
    if missing_tables:
        return {"name": "state", "path": str(db_path), "exists": True, "status": "unsupported", "tables": sorted(tables), "reason": f"incomplete state.sqlite3 schema; missing {', '.join(missing_tables)}"}
    return {
        "name": "state", "path": str(db_path), "exists": True, "status": "recognized",
        "tables": sorted(tables), "schema_version": SINGLE_DB_SCHEMA_VERSION,
        "runs": run_count, "invocations": inv_count,
    }


def inspect_agent_control(root: str | Path) -> dict[str, Any]:
    root_path = Path(root).resolve()
    db_path = sdk_state_db_path(root_path)
    info = _inspect_single_db_file(db_path)
    if info["status"] == "missing":
        legacy = _has_legacy_split_stores(root_path)
        if legacy:
            return {"path": legacy[0], "exists": True, "status": "unsupported", "schema_version": None, "reason": "legacy split-store database cannot be opened by 0.9.0.dev2"}
        return {"path": str(db_path), "exists": False, "status": "missing", "schema_version": None}
    return {
        "path": str(db_path), "exists": info["exists"], "status": info["status"],
        "schema_version": info.get("schema_version"), "expected_schema_version": SINGLE_DB_SCHEMA_VERSION,
        "invocations": int(info.get("invocations", 0)),
        **({"reason": info["reason"]} if "reason" in info else {}),
    }


def inspect_managed_run(root: str | Path) -> dict[str, Any]:
    root_path = Path(root).resolve()
    db_path = sdk_state_db_path(root_path)
    if not db_path.is_file() or db_path.is_symlink():
        return {"exists": False, "managed_runs": [], "runs": []}
    try:
        conn = open_sdk_state_readonly(db_path)
        try:
            runs = []
            for row in conn.execute("SELECT run_id, workflow_name, status, revision, reopen_epoch FROM wf_runs ORDER BY run_id").fetchall():
                kv = conn.execute("SELECT v FROM sdk_kv_meta WHERE namespace = 'modport_run' AND k = ?", (str(row["run_id"]),)).fetchone()
                meta = json.loads(kv[0]) if kv and kv[0] else {}
                gen = max(1, int(row["reopen_epoch"] or 0) + 1, int(meta.get("generation", 1) if isinstance(meta, Mapping) else 1))
                runs.append({
                    "run_id": str(row["run_id"]), "workflow_name": str(row["workflow_name"]),
                    "state": str(row["status"]), "generation": gen, "revision": int(row["revision"]),
                    "application_state_bytes": len(str(kv[0]).encode("utf-8")) if kv and kv[0] else 0,
                })
        finally:
            conn.close()
    except (sqlite3.Error, ValueError, TypeError) as exc:
        return {"exists": True, "error": f"{type(exc).__name__}: {exc}", "managed_runs": [], "runs": []}
    return {"exists": True, "managed_runs": list(runs), "runs": runs}


def inspect_runtime(root: str | Path, handlers: Mapping[Any, Any] | None = None) -> dict[str, Any]:
    del handlers
    root_path = Path(root).resolve()
    identity = sdk_module_identity()
    state_info = _inspect_single_db_file(sdk_state_db_path(root_path))
    legacy_paths = _has_legacy_split_stores(root_path)
    agent_control = inspect_agent_control(root_path)
    managed = inspect_managed_run(root_path)
    report: dict[str, Any] = {
        "module": identity, "complete": True, "storages": [state_info], "legacy_split_paths": legacy_paths,
    }
    if agent_control.get("exists") or managed.get("exists"):
        report["modport_stores"] = {"agent_control": agent_control, "managed_run": managed}
    return report


def inspect_storage(root: str | Path) -> dict[str, Any]:
    root_path = Path(root).resolve()
    info = _inspect_single_db_file(sdk_state_db_path(root_path))
    legacy = _has_legacy_split_stores(root_path)
    return {
        "compatible": info.get("status") == "recognized" and not legacy,
        "schema_version": SINGLE_DB_SCHEMA_VERSION, "storage": info, "legacy_split_paths": legacy,
    }


def require_compatible_storage(root: str | Path, handlers: Mapping[Any, Any] | None = None) -> dict[str, Any]:
    sdk_release()
    require_agent_control()
    report = inspect_runtime(root, handlers=handlers)
    failures: list[str] = []
    if report.get("legacy_split_paths"):
        failures.append("legacy split-store SDK databases detected: " + ", ".join(report["legacy_split_paths"]))
    for storage in report.get("storages", ()):
        if storage["status"] == "missing" and not storage["exists"]:
            continue
        if storage["status"] != "recognized":
            failures.append(f"{storage['path']}: {storage['status']}; {storage.get('reason') or 'incompatible schema'}")
    if failures:
        raise SDKCompatibilityError(
            "SDK storage preflight rejected existing storage: " + "; ".join(failures)
            + f". ModPort requires dispatcher-sdk {SDK_VERSION} single-DB storage "
            f"(.modport/sdk/state.sqlite3, schema v{SINGLE_DB_SCHEMA_VERSION})."
        )
    return report
