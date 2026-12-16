"""ModPort 2.0.0 native WorkflowEngine + AgentApp orchestration over Immutable Triad @step and Roles."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass, replace
import math
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from typing import Any
import uuid
import warnings

from dispatcher_sdk import BudgetSpec

from .agent_runtime import AgentRuntimeContext, bind_agent_runtime_context, build_agent_app
from .contracts import FORMAT_VERSION, json_copy
from .desktop_state import ensure_driver_workspace, publish_snapshot_safely, read_sdk_token_budget_readonly
from .desktop_supervisor import process_queued_desktop_chat
from .evidence import atomic_json, digest, file_digest, read_json, seal_ref, verified_path
from .execution_budget import (
    UNLIMITED_BUDGET_ENV,
    apply_unlimited_budget,
    is_unlimited_budget,
    unlimited_budget_from_env,
)
from .lifecycle import (
    breaker_open, decode_crash_tracker, restore_run_config, cancel_run, import_research as lifecycle_import_research, read_business_progress_key_readonly,
    read_driver_observation_readonly, read_run_config_readonly, recover_run as lifecycle_recover_run,
    reopen_run as lifecycle_reopen_run, watchdog_recover as lifecycle_watchdog_recover,
)
from .memory_admission import MemoryPolicy, host_memory_snapshot
from .model_policy import load_model_config, validate_model_config
from .models import MigrationRequest
from .native_projection import ASSIGNMENT_BASE, inspect_work_availability_readonly, read_run_snapshot_readonly
from .runner import DriverLease, DriverLeaseError
from .sdk_compat import COMPATIBLE_RUN_SDK_VERSIONS, SDK_VERSION, inspect_runtime, require_compatible_storage, sdk_state_db_path
from .sdk_workflows import build_supervised_workflow, modport_migration_workflow, open_modport_workflow_engine
from .storage_budget import check_storage_budget
from .triad_contracts import AGENT_ROLES
from .user_paths import skill_store
from .workflow import WORKFLOW_VERSION, _exact_scan_versions, compile_migration_workflow, validate_frozen_definition

TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
EXECUTION_TERMINAL = TERMINAL | {"timed_out", "dead"}
_CONTINUATION_MUTABLE_HEADER_KEYS = frozenset({
    "model_policy", "watchdog_policy", "registry_revision", "sdk_identity",
    "continuation", "target_runtime_selection", "header_sha256", "generation", "deadline_epoch",
})
_ACTIVE_ENGINES_LOCK = threading.Lock()
_ACTIVE_ENGINES: dict[Path, Any] = {}


class LegacyRunError(ValueError):
    """Raised when attempting to open a retired v1 / control.sqlite3 Run."""


@dataclass(frozen=True)
class MigrationRun:
    run_id: str
    run_dir: Path
    snapshot: dict[str, Any]

    @property
    def status(self) -> str:
        if self.snapshot["state"] in TERMINAL:
            return str(self.snapshot["state"])
        if self.snapshot.get("sdk_workflow_status") in {"waiting", "parked_action_required"}:
            return "waiting"
        return "waiting" if any(w.get("state") == "open" for w in (self.snapshot.get("waits") or {}).values()) else "running"


def _latest_attempt(task: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    attempts = (task.get("attempts") or ()) if isinstance(task, Mapping) else ()
    return attempts[-1] if attempts else None


def build_native_request_envelope(header: Mapping[str, Any]) -> dict[str, Any]:
    """Build a compact (<2 KiB) workflow request envelope bound to `run.json`."""
    req = header.get("request") if isinstance(header.get("request"), Mapping) else {}
    budget = req.get("budget") if isinstance(req.get("budget"), Mapping) else {}
    handoff_meta = header.get("artifact_handoff") if isinstance(header.get("artifact_handoff"), Mapping) else None
    mode = str(req.get("workflow_mode") or "migration")
    envelope = {
        "_modport_native_envelope": True, "run_id": str(header["run_id"]),
        "workflow_mode": mode,
        "validation_scope": str(req.get("validation_scope") or "full"),
        "exact_scan_versions": bool(_exact_scan_versions(req)),
        "max_rework_rounds": 4 if budget.get("max_rework_rounds") is None else int(budget["max_rework_rounds"]),
        "request_sha256": digest(dict(req)),
        "definition_sha256": digest(dict(header.get("definition") or {})),
        "header_sha256": str(header.get("header_sha256") or ""),
    }
    if mode == "skill_generation" and req.get("skill_kind") in ("platform", "java"):
        envelope["skill_kind"] = str(req["skill_kind"])
    if (
        mode == "migration"
        and handoff_meta is not None
        and handoff_meta.get("source_commit")
        and handoff_meta.get("target_commit")
        and handoff_meta.get("source_commit") != handoff_meta.get("target_commit")
    ):
        envelope["handoff_candidate"] = True
    defn_stages = (header.get("definition") or {}).get("stages") if isinstance(header.get("definition"), Mapping) else None
    if isinstance(defn_stages, list) and any(isinstance(row, Mapping) and row.get("stage_id") == "probe_prepare" for row in defn_stages):
        envelope["adaptive_probe"] = True
    return envelope


def header_matches_sdk_input(sdk_input: Any, header: Any, *, generation: int = 0) -> bool:
    """Authenticate `run.json` against frozen SDK workflow request metadata."""
    if sdk_input == header:
        return True
    if not isinstance(sdk_input, Mapping) or not isinstance(header, Mapping):
        return False
    if sdk_input.get("_modport_native_envelope"):
        req = header.get("request") if isinstance(header.get("request"), Mapping) else {}
        defn = header.get("definition") if isinstance(header.get("definition"), Mapping) else {}
        if (sdk_input.get("run_id") != header.get("run_id")
                or sdk_input.get("request_sha256") != digest(dict(req))
                or sdk_input.get("definition_sha256") != digest(dict(defn))):
            return False
        return (sdk_input.get("header_sha256") == header.get("header_sha256")
                or (int(generation or 0) >= 1 and isinstance(header.get("continuation"), Mapping)))
    if int(generation or 0) < 1 or not isinstance(header.get("continuation"), Mapping):
        return False
    return ({k: v for k, v in sdk_input.items() if k not in _CONTINUATION_MUTABLE_HEADER_KEYS}
            == {k: v for k, v in header.items() if k not in _CONTINUATION_MUTABLE_HEADER_KEYS})


def _deployment_revision() -> str:
    return digest({"schema": "modport-native-workflow.v2", "sdk": SDK_VERSION, "workflow": WORKFLOW_VERSION})


def _budget_spec_from_header(header: Mapping[str, Any], *, now: float, deadline: float | None) -> BudgetSpec:
    req = header.get("request") if isinstance(header.get("request"), Mapping) else {}
    budget = req.get("budget") if isinstance(req.get("budget"), Mapping) else {}
    max_assign, max_tok = budget.get("max_agent_assignments"), budget.get("max_tokens")
    return BudgetSpec(
        seconds=None if deadline is None else max(0.0, float(deadline - now)),
        agent_calls=None if max_assign is None else int(max_assign),
        model_turns=None,
        tokens=None if max_tok is None else int(max_tok),
    )


def _record_file_ref(refs: dict[str, Any], root: Path, key: str, target: Path, media_type: str, **extra: Any) -> None:
    refs[key] = {"path": target.relative_to(root).as_posix(), "sha256": file_digest(target), "media_type": media_type, **extra}


class MigrationOperations:
    """Native WorkflowEngine orchestration policy manager for ModPort 2.0.0."""

    def __init__(
        self, *, handlers: Any = None, agent_app: Any = None, model_client: Any = None,
        isolation_mode: str = "process", clock: Any = time.time,
        memory_probe: Any = None, memory_policy: Any = None, resumed_control: Any = None,
    ) -> None:
        del resumed_control
        self.handlers, self.agent_app, self.model_client = handlers, agent_app, model_client
        self.isolation_mode, self.clock = isolation_mode, clock
        self.memory_probe = memory_probe or host_memory_snapshot
        self.memory_policy = memory_policy or MemoryPolicy.from_env()

    def _effective_deadline(self, header: Mapping[str, Any], app: Mapping[str, Any] | None = None) -> float | None:
        limits = [v for v in ((app or {}).get("effective_deadline"), header.get("deadline_epoch")) if type(v) in (int, float)]
        if limits:
            return float(min(limits))
        max_seconds = ((header.get("request") or {}).get("budget") or {}).get("max_seconds")
        if max_seconds is None or ("deadline_epoch" in header and header.get("deadline_epoch") is None):
            return None
        started_at = float(header.get("started_at") or self.clock())
        return started_at + float(int(max_seconds))

    @staticmethod
    def _header(root: Path, run_id: str) -> dict[str, Any]:
        root = Path(root).resolve()
        if (root / "control.sqlite3").exists():
            raise LegacyRunError("legacy Run retired; start a new Run in an empty directory")
        marker = root / "run.json"
        if not marker.is_file():
            raise LegacyRunError("not a ModPort 2.0.0 Run; start a new Run in an empty directory")
        header = read_json(marker)
        if header.get("run_id") != run_id and re.fullmatch(r"[A-Za-z0-9_.:-]+", run_id):
            archived = root / "artifacts" / "continuations" / run_id / "run.json"
            if archived.is_file():
                header = read_json(verified_path(root, {"path": archived.relative_to(root).as_posix()}))
        if header.get("format_version") != FORMAT_VERSION:
            raise LegacyRunError("unsupported Run format; no legacy compatibility")
        if header.get("run_id") != run_id or Path(header["run_dir"]).resolve() != root:
            raise ValueError("Run identity or workspace does not match its frozen input")
        if not sdk_state_db_path(root).is_file():
            raise ValueError("Run storage is incomplete")
        return header

    @staticmethod
    def _prepare_submission_artifacts(
        root: Path, request: MigrationRequest, artifact_handoff: str | Path | None,
        handoff_manifest: Mapping[str, Any] | None, packet: dict[str, Any] | None, parent: MigrationRun | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        from .client_harness import client_harness_support_files

        artifacts = root / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        refs: dict[str, Any] = {}
        if request.dependency_cache is not None:
            from .dependency_cache import prepare_dependency_seed
            refs.update(prepare_dependency_seed(request.dependency_cache, root))
        handoff_metadata = None
        if handoff_manifest is not None:
            from .artifact_handoff import install_handoff
            installed = install_handoff(artifact_handoff, root)
            refs.update(installed["refs"])
            handoff_metadata = installed["metadata"]
            if request.workflow_mode == "artifact_verification":
                from .artifact_verification import install_artifact_input
                refs.update(install_artifact_input(root, handoff_manifest, refs))
        rules_root = Path(__file__).parent / "rules"
        for key, name in (("agent_rules", "AGENT_RULES.md"), ("evidence_protocol", "EVIDENCE_PROTOCOL.md")):
            source = rules_root / name if (rules_root / name).exists() else Path(__file__).resolve().parents[2] / "docs" / name
            if source.is_file():
                target = artifacts / "rules" / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read_bytes())
                _record_file_ref(refs, root, key, target, "text/markdown")
        debug_source = Path(__file__).parent / "vendor_skills"
        if debug_source.is_dir():
            for source in sorted(p for p in debug_source.rglob("*") if p.is_file()):
                rel = source.relative_to(debug_source)
                target = artifacts / "rules" / "debug-skills" / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                _record_file_ref(refs, root, "debug:" + rel.as_posix(), target, "text/plain")
        for rel_s, contents in client_harness_support_files(workflow_version=WORKFLOW_VERSION, target_minecraft=request.target_minecraft).items():
            target = artifacts / "harness-support" / rel_s
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents, encoding="utf-8")
            _record_file_ref(refs, root, "harness_support:" + rel_s, target, "text/plain")
        if packet is not None and parent is not None:
            copied = {}
            for key, ref in packet.pop("parent_refs", {}).items():
                source = verified_path(parent.run_dir, ref)
                target = artifacts / "parent-evidence" / source.relative_to(parent.run_dir)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read_bytes())
                copied[key] = {**ref, "path": target.relative_to(root).as_posix(), "sha256": file_digest(target)}
                refs[f"parent:{key}"] = copied[key]
            packet["copied_evidence"] = copied
            atomic_json(artifacts / "failure-packet.json", packet)
            _record_file_ref(refs, root, "failure_packet", artifacts / "failure-packet.json", "application/json")
        return {k: seal_ref(root, r, execution_id="submission") for k, r in refs.items()}, handoff_metadata

    def build_failure_packet(self, parent: MigrationRun) -> dict[str, Any]:
        header = self._header(parent.run_dir, parent.run_id)
        snap = parent.snapshot or read_run_snapshot_readonly(parent.run_dir, parent.run_id)
        findings = []
        for task_id, task in sorted((snap.get("tasks") or {}).items()):
            att = _latest_attempt(task)
            if att and att.get("state") != "succeeded":
                val, err = (att.get("result") or {}).get("value") or {}, att.get("error")
                detail = err.get("message") if isinstance(err, Mapping) else (val.get("detail") if isinstance(val, Mapping) else str(err or ""))
                findings.append({"task_id": task_id, "state": att.get("state"), "detail": detail})
        return {"schema_version": 1, "parent_run_id": parent.run_id, "request": json_copy(header["request"]), "findings": findings, "parent_refs": {}}

    def submit(
        self, request: MigrationRequest, *, run_dir: str | Path, run_id: str | None = None,
        parent: MigrationRun | None = None, budget_overrides: Any = None, budget_reason: str | None = None,
        dependency_cache: Any = None, artifact_handoff: str | Path | None = None,
        model_policy: Any = None, deadline_epoch: float | None = None,
        progress_callback: Any = None,
    ) -> MigrationRun:
        from .skill_runtime import validate_requested_skills

        selected_models = load_model_config() if model_policy is None else validate_model_config(model_policy)
        request.validate()
        if unlimited_budget_from_env():
            request = replace(request, budget=apply_unlimited_budget(request.budget))
            request.validate()
            if parent is not None:
                budget_overrides = {
                    **dict(budget_overrides or {}),
                    "max_seconds": None,
                    "max_tokens": None,
                    "max_agent_assignments": None,
                }
                if not budget_reason:
                    budget_reason = f"{UNLIMITED_BUDGET_ENV} enabled"
        now, seconds = float(self.clock()), request.budget.max_seconds
        if deadline_epoch is not None and (
            type(deadline_epoch) not in {int, float} or not math.isfinite(deadline_epoch)
            or deadline_epoch <= now or (seconds is not None and deadline_epoch > now + seconds)
        ):
            raise ValueError("absolute submission deadline must be finite and within request budget")
        request = replace(request, skill_store=str(skill_store(request.skill_store)))
        root = Path(run_dir).resolve()
        identifier = run_id or f"migration-{uuid.uuid4().hex}"
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", identifier):
            raise ValueError("invalid run_id")
        if root.exists() and any(root.iterdir()):
            raise ValueError("new Runs require an empty directory; existing data is never reused")

        handoff_manifest = None
        if artifact_handoff is not None:
            if parent is not None:
                raise ValueError("artifact-only handoff cannot inherit a scheduler parent")
            from .artifact_handoff import validate_handoff, validate_handoff_request
            handoff_manifest = validate_handoff(artifact_handoff)
            validate_handoff_request(handoff_manifest, request.to_dict())
        if request.workflow_mode == "artifact_verification":
            if artifact_handoff is None or parent is not None:
                raise ValueError("artifact_verification requires an artifact-only handoff without scheduler parent")
            from .artifact_verification import validate_submission
            validate_submission(handoff_manifest)

        check_storage_budget(root, phase="submit", record=False)
        validate_requested_skills(request.to_dict(), root)
        packet = self.build_failure_packet(parent) if parent is not None else None
        budget_override = None
        if packet is None and (budget_overrides is not None or budget_reason is not None or dependency_cache is not None):
            raise ValueError("retry options require a settled parent Run")
        if packet is not None:
            from .retry_policy import validate_retry_request
            budget_override = validate_retry_request(packet["request"], request, budget_overrides, budget_reason, dependency_cache=dependency_cache)
            packet["budget_override"], packet["child_request"] = budget_override, request.to_dict()
        definition = compile_migration_workflow(request).to_dict()
        if request.dependency_cache is not None:
            from .dependency_cache import validate_dependency_seed_location
            validate_dependency_seed_location(request.dependency_cache, root)

        def _notify(step_id: str, text: str, state: str = "running") -> None:
            if callable(progress_callback):
                try:
                    progress_callback(step_id, text, state)
                except Exception:
                    pass

        root.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".modport-submit-", dir=root.parent) as tmp_dir:
            tmp_root = Path(tmp_dir)
            _notify("artifacts", "正在写入迁移规则清单、证据协议与客户端探针支持载荷…", "running")
            refs, handoff_metadata = self._prepare_submission_artifacts(tmp_root, request, artifact_handoff, handoff_manifest, packet, parent)
            _notify("artifacts", f"已完成 {len(refs)} 项初始规则与探针支持载荷封存", "completed")
            effective_deadline = (
                float(deadline_epoch)
                if deadline_epoch is not None
                else (float(now + seconds) if seconds is not None else None)
            )
            header: dict[str, Any] = {
                "format_version": FORMAT_VERSION, "run_id": identifier, "run_dir": str(root),
                "request": request.to_dict(), "definition": definition, "model_policy": selected_models,
                "watchdog_policy": {"enabled": True, "inactivity_seconds": 600},
                "initial_refs": refs, "parent_run_id": None if parent is None else parent.run_id,
                "budget_override": budget_override, "prior_findings": [] if packet is None else packet["findings"],
                "adopt_operation_id": f"adopt-{identifier}", "registry_revision": _deployment_revision(),
                "sdk_identity": inspect_runtime(root)["module"], "started_at": now, "deadline_epoch": effective_deadline,
            }
            if handoff_metadata is not None:
                header["artifact_handoff"] = handoff_metadata
            header["header_sha256"] = digest(header)

            from .atomic_resource import fsync_path
            from .platform_files import FileLock
            import os

            check_storage_budget(tmp_root, phase="submit-final")
            atomic_json(tmp_root / "run.json", header)
            atomic_json(tmp_root / "workflow-definition.json", definition)
            atomic_json(tmp_root / "request.json", request.to_dict())
            _notify("git_store", "正在初始化 Dispatcher SDK 内部 Git 裸仓库 (git init --bare repo.git) 与状态库…", "running")
            engine = open_modport_workflow_engine(tmp_root, enable_dbos=False)
            try:
                with engine.store.transaction():
                    engine.store.create_or_get_run(identifier, modport_migration_workflow.name, build_native_request_envelope(header))
                    engine.store.put_effect(identifier, ASSIGNMENT_BASE, 0)
                engine.configure_run_budget(identifier, _budget_spec_from_header(header, now=now, deadline=effective_deadline), now=now)
            finally:
                engine.close()
            _notify("git_store", "已完成内部 GitStore 与工作流状态库初始化，正在落盘正式实例目录…", "running")
            with FileLock(root.parent / f".{root.name}.submit.lock"):
                if root.exists():
                    if not root.is_dir() or any(root.iterdir()):
                        raise ValueError("new Runs require an empty directory; existing data is never reused")
                    root.rmdir()
                os.rename(tmp_root, root)
                fsync_path(root.parent)
            _notify("git_store", "内部 GitStore 裸仓库与正式实例目录已原子提交", "completed")
            state = read_run_snapshot_readonly(root, identifier)
        return MigrationRun(identifier, root, state)

    def execute(self, run: MigrationRun, *, poll_interval: float = 0.1) -> MigrationRun:
        root = Path(run.run_dir).resolve()
        header = self._header(root, run.run_id)
        from contextlib import ExitStack
        from .evidence import workspace_lock

        with ExitStack() as locks:
            with workspace_lock(root / ".locks" / "continuation", blocking=False):
                driver = locks.enter_context(DriverLease(root, run.run_id))
                ensure_driver_workspace(header)
            check_storage_budget(root, phase="execute", settlement=True)
            completed = self._execute_owned(run, poll_interval=poll_interval, driver=driver)
        if isinstance(completed.snapshot, Mapping) and completed.snapshot.get("state") in TERMINAL:
            publish_snapshot_safely(header, completed.snapshot, force=True)
        return completed

    def _execute_owned(self, run: MigrationRun, *, poll_interval: float, driver: DriverLease) -> MigrationRun:
        root = Path(run.run_dir).resolve()
        restore_run_config(root, run.run_id)
        header = self._header(root, run.run_id)
        validate_frozen_definition(header)
        require_compatible_storage(root)

        initial_snap = read_run_snapshot_readonly(root, run.run_id)
        if not header_matches_sdk_input(initial_snap.get("input"), header, generation=int(initial_snap.get("generation", 0) or 0)):
            raise ValueError("authoritative SDK Run disagrees with frozen input")
        if initial_snap["state"] in TERMINAL or initial_snap.get("sdk_workflow_status") in {"parked_action_required", "waiting"}:
            publish_snapshot_safely(header, initial_snap, force=True)
            return MigrationRun(run.run_id, root, initial_snap)

        run_cfg = read_run_config_readonly(root, run.run_id)
        deadline = self._effective_deadline(header, initial_snap.get("application_state"))
        eff_models = run_cfg.get("model_policy") or header.get("model_policy")
        eff_rt_sel = run_cfg.get("target_runtime_selection") or header.get("target_runtime_selection")
        max_coders = int((header.get("request") or {}).get("max_parallel_coders", 3) or 3)
        handler_map = dict(self.handlers) if isinstance(self.handlers, Mapping) else None
        need_app = self.agent_app is not None or self.model_client is not None or handler_map is None or any(r not in handler_map for r in AGENT_ROLES)
        unlimited = is_unlimited_budget((header.get("request") or {}).get("budget"))
        owned_app = (
            build_agent_app(root, model_client=self.model_client, model_policy=eff_models,
                            deadline_epoch=deadline, runtime_selection=eff_rt_sel,
                            unlimited_budget=unlimited, start_triggers=False)
            if (self.agent_app is None and need_app) else None
        )
        eff_app = self.agent_app or owned_app
        rt_ctx = AgentRuntimeContext(run_dir=root, deadline_epoch=deadline, runtime_selection=eff_rt_sel, model_policy=eff_models)
        engine: Any = None
        stop_monitor = threading.Event()
        monitor_thread: threading.Thread | None = None
        lease_errors: list[DriverLeaseError] = []

        def _signal_driver_lease_loss(exc: DriverLeaseError) -> None:
            lease_errors.append(exc)
            stop_monitor.set()
            if engine is not None:
                with getattr(engine, "_lock", nullcontext()):
                    for ev in (getattr(engine, "_run_cancel_events", None) or {}).get(run.run_id, ()):
                        ev.set()

        def publish_live() -> None:
            try:
                driver.check_health()
            except DriverLeaseError as exc:
                _signal_driver_lease_loss(exc)
                raise
            snap = read_run_snapshot_readonly(root, run.run_id)
            publish_snapshot_safely(header, snap)
            if eff_app is not None:
                process_queued_desktop_chat(eff_app, header, snap)

        def _monitor_loop() -> None:
            interval = max(0.25, min(2.0, float(poll_interval or 1.0) if poll_interval >= 0.25 else 1.0))
            while not stop_monitor.wait(interval):
                try:
                    publish_live()
                except DriverLeaseError as exc:
                    _signal_driver_lease_loss(exc)
                    return
                except Exception:
                    pass

        try:
            engine = open_modport_workflow_engine(root, handlers=handler_map, agent_app=eff_app, max_workers=max(4, max_coders + 2), enable_dbos=False)
            with _ACTIVE_ENGINES_LOCK:
                _ACTIVE_ENGINES[root] = engine
            if not engine.has_run_budget(run.run_id):
                now = float(self.clock())
                engine.configure_run_budget(run.run_id, _budget_spec_from_header(header, now=now, deadline=deadline), now=now)
            atomic_json(root / "artifacts" / "sdk-observation-binding.json", {"schema_version": 1, "run_id": run.run_id, "updated_at": float(self.clock())})
            monitor_thread = threading.Thread(target=_monitor_loop, name=f"modport-wf-pub-{run.run_id[:20]}", daemon=True)
            monitor_thread.start()
            publish_live()
            max_attempts = max(1, int(((header.get("request") or {}).get("budget") or {}).get("execution_max_attempts", 2) or 2))
            wf_def = build_supervised_workflow(deadline=deadline, max_retries=max_attempts, every_assignments=8)
            stored_req = (engine.store.get_run(run.run_id) or {}).get("request")
            envelope = (
                dict(stored_req)
                if (isinstance(stored_req, Mapping) and stored_req.get("_modport_native_envelope")
                    and header_matches_sdk_input(stored_req, header, generation=int(initial_snap.get("generation", 0) or 0)))
                else build_native_request_envelope(header)
            )
            with bind_agent_runtime_context(rt_ctx):
                engine.run(wf_def, envelope, run_id=run.run_id, raise_on_park=False)
            if lease_errors:
                raise lease_errors[0]
            driver.check_health()
            try:
                if (engine.store.get_run(run.run_id) or {}).get("status") == "succeeded":
                    engine.blobs.gc(engine.store.live_blob_digests())
            except Exception:
                pass
        finally:
            stop_monitor.set()
            if monitor_thread is not None and monitor_thread.is_alive():
                monitor_thread.join(timeout=5.0)
            with _ACTIVE_ENGINES_LOCK:
                if _ACTIVE_ENGINES.get(root) is engine:
                    _ACTIVE_ENGINES.pop(root, None)
            if engine is not None:
                engine.close()
            if owned_app is not None and callable(getattr(owned_app, "close", None)):
                owned_app.close()

        final_state = read_run_snapshot_readonly(root, run.run_id)
        publish_snapshot_safely(header, final_state, force=True)
        return MigrationRun(run.run_id, root, final_state)

    def run(self, request: MigrationRequest, *, run_dir: str | Path, run_id: str | None = None, model_policy: Any = None) -> MigrationRun:
        return self.execute(self.submit(request, run_dir=run_dir, run_id=run_id, model_policy=model_policy))

    def resume(self, run_dir: str | Path, run_id: str) -> MigrationRun:
        return self.execute(MigrationRun(run_id, Path(run_dir).resolve(), {}))

    def watchdog_recover(self, run_dir: str | Path, run_id: str) -> dict[str, Any]:
        root = Path(run_dir).resolve()
        header = self._header(root, run_id)
        run_cfg = read_run_config_readonly(root, run_id)
        dl = run_cfg.get("deadline_epoch") if "deadline_epoch" in run_cfg else header.get("deadline_epoch")
        deadline_exhausted = isinstance(dl, (int, float)) and not isinstance(dl, bool) and float(self.clock()) >= float(dl)
        if deadline_exhausted or read_sdk_token_budget_readonly(root, run_id).get("exhausted"):
            return {"status": "terminal", "reason": "original_budget_exhausted", "run_id": run_id}
        wd_path = root / "desktop-watchdog-state.json"
        if wd_path.is_file() and not wd_path.is_symlink():
            saved = read_json(wd_path) or {}
            if saved.get("execution_run_id", run_id) == run_id:
                ct = decode_crash_tracker(saved)
                cur_biz = [list(item) for item in read_business_progress_key_readonly(root, run_id)]
                if breaker_open(ct, cur_biz):
                    return {"status": "terminal", "reason": "zero_progress_crash_circuit_breaker", "run_id": run_id}
        return lifecycle_watchdog_recover(root, run_id, reason="watchdog_recovery")

    def status(self, run_dir: str | Path, run_id: str, *, detail: bool = False, task_id: str | None = None) -> MigrationRun:
        root = Path(run_dir).resolve()
        header = self._header(root, run_id)
        sdk_id = header.get("sdk_identity")
        if not isinstance(sdk_id, Mapping) or sdk_id.get("source_version") not in COMPATIBLE_RUN_SDK_VERSIONS:
            raise ValueError("Run does not declare a supported SDK identity")
        require_compatible_storage(root)
        for ref in (header.get("initial_refs") or {}).values():
            verified_path(root, ref)
        snap = read_run_snapshot_readonly(root, run_id)
        if not header_matches_sdk_input(snap.get("input"), header, generation=int(snap.get("generation", 0) or 0)):
            raise ValueError("authoritative SDK Run disagrees with frozen input")
        if isinstance(snap.get("definition"), Mapping) and snap["definition"] != header.get("definition"):
            raise ValueError("authoritative SDK Run disagrees with frozen input")
        avail = inspect_work_availability_readonly(root, run_id, sample_limit=200)
        obs = read_driver_observation_readonly(root, run_id)
        tasks = snap.get("tasks") or {}
        overall_status = (
            snap["state"] if snap["state"] in TERMINAL
            else ("waiting" if (avail.open_waits or snap.get("sdk_workflow_status") in {"waiting", "parked_action_required"})
                  else ("execution_interrupted" if obs["execution_health"] == "interrupted" else snap["state"]))
        )
        sample = {"complete": avail.complete, "summaries_truncated": avail.summaries_truncated,
                  "active_task_count": avail.active_leases, "planned_task_count": avail.queued_ready}
        active_rows = [s.to_dict() for s in avail.summaries if s.state in {"running", "leased", "supervising"}]
        status_summary: dict[str, Any] = {
            "source": "dispatcher-sdk public summary and work-availability APIs",
            "revision": snap["revision"], "generation": snap["generation"], "task_count": len(tasks),
            "observed_at": avail.observed_at, "stale": False, "overall_status": overall_status, **sample,
            "active_tasks": active_rows,
            "availability": avail.to_dict(),
            "current_wait": {
                **sample,
                "planned_task_ids": [s.task_id for s in avail.summaries if s.state in {"planned", "queued", "pending_dispatch", "rework_queued"}],
                "active_task_ids": [r["task_id"] for r in active_rows],
                "open_waits": avail.open_waits,
                "research_imports": [w["payload"] for key, w in snap["waits"].items()
                                     if key.startswith("research_cancelled:") and w["state"] == "open"],
            },
        }
        if task_id is not None and isinstance(tasks.get(task_id), Mapping):
            from .cli import _task_summary
            req_rows = (_task_summary({"tasks": {task_id: tasks[task_id]}}).get("tasks")) or []
            if req_rows:
                status_summary["requested_task"] = req_rows[0]
        if detail:
            return MigrationRun(run_id, root, {**snap, "status_summary": status_summary})
        return MigrationRun(run_id, root, {**{k: v for k, v in snap.items() if k != "tasks"}, "status_summary": status_summary})

    def load_retry_parent(self, run_dir: str | Path, run_id: str) -> MigrationRun:
        return self.status(run_dir, run_id, detail=True)

    def retry(self, parent: MigrationRun, *, run_dir: str | Path, run_id: str | None = None,
              budget_overrides: Any = None, budget_reason: str | None = None, dependency_cache: Any = None) -> MigrationRun:
        request = MigrationRequest.from_mapping(self._header(parent.run_dir, parent.run_id)["request"])
        if budget_overrides:
            from .retry_policy import apply_budget_overrides
            request = apply_budget_overrides(request, budget_overrides, budget_reason)
        if dependency_cache is not None:
            request = replace(request, dependency_cache=str(Path(dependency_cache).absolute()))
        return self.execute(self.submit(request, run_dir=run_dir, run_id=run_id, parent=parent,
                                        budget_overrides=budget_overrides, budget_reason=budget_reason, dependency_cache=dependency_cache))

    def cancel(self, run_dir: str | Path, run_id: str) -> MigrationRun:
        root = Path(run_dir).resolve()
        header = self._header(root, run_id)
        with _ACTIVE_ENGINES_LOCK:
            active_eng = _ACTIVE_ENGINES.get(root)
        cancel_run(root, run_id, reason="user_cancelled", active_engine=active_eng)
        snap = read_run_snapshot_readonly(root, run_id)
        publish_snapshot_safely(header, snap, force=True)
        return MigrationRun(run_id, root, snap)

    def recover(self, run_dir: str | Path, run_id: str, *, cancel_interrupted_research: bool = False, resume_native_goals: bool = False) -> MigrationRun:
        root = Path(run_dir).resolve()
        self._header(root, run_id)
        check_storage_budget(root, phase="recover")
        if resume_native_goals and read_driver_observation_readonly(root, run_id)["status"] == "cancelled":
            raise ValueError("native goal recovery is forbidden after user cancellation")
        lifecycle_recover_run(root, run_id, cancel_interrupted_research=cancel_interrupted_research)
        return self.status(root, run_id)

    def reopen(self, run_dir: str | Path, run_id: str, *, stage: str | None = None, reason: str | None = None,
               additional_seconds: int | None = None, max_agent_assignments: int | None = None,
               isolate_test_runtime: bool = False, model_config: Any = None, operation_id: str | None = None) -> MigrationRun:
        root = Path(run_dir).resolve()
        self._header(root, run_id)
        check_storage_budget(root, phase="recover-reopen")
        lifecycle_reopen_run(root, run_id, reason=reason or "", start_stage=stage, operation_id=operation_id,
                             isolate_test_runtime=isolate_test_runtime, model_config=model_config,
                             budget_overrides={"max_seconds": additional_seconds, "max_agent_assignments": max_agent_assignments})
        return MigrationRun(run_id, root, read_run_snapshot_readonly(root, run_id))

    def import_research(self, run_dir: str | Path, run_id: str, submission_path: str | Path) -> MigrationRun:
        root = Path(run_dir).resolve()
        self._header(root, run_id)
        payload = read_json(Path(submission_path).resolve())
        if not isinstance(payload, Mapping):
            raise ValueError("research-import submission must be a JSON object")
        if ("rev" in payload or "wait_id" in payload or "run_id" in payload) and (
            payload.get("run_id") != run_id or not all(payload.get(k) for k in ("ticket_id", "rev", "wait_id"))
        ):
            raise ValueError("invalid research import identity")
        ticket_id = payload.get("ticket_id")
        if ticket_id is not None and (not isinstance(ticket_id, str) or not ticket_id.strip()):
            raise ValueError("invalid research ticket_id")
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {k: v for k, v in payload.items() if k not in {"run_id", "rev", "wait_id", "ticket_id", "artifacts"}}
        raw_arts = payload.get("artifacts") if isinstance(payload.get("artifacts"), Mapping) else {}
        arts = {str(k): (str(v["content"]), str(v["path"])) for k, v in raw_arts.items() if isinstance(v, Mapping) and "content" in v and "path" in v}
        lifecycle_import_research(root, run_id, ticket_id=ticket_id.strip() if ticket_id else None, data=data, artifacts=arts,
                                  rev=payload.get("rev"), wait_id=payload.get("wait_id"), submission=payload)
        return self.status(root, run_id)
