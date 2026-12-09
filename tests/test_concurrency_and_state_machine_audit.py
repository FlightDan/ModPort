"""Comprehensive concurrency & state-machine regression suite for ModPort 2.0.0 + dispatcher-sdk 0.9.0.dev1."""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import zipfile

import sqlalchemy as sa
from dispatcher_sdk.core._tables import sdk_invocations
from dispatcher_sdk.workflows import Decision

from modport import Budget, MigrationOperations, MigrationRequest
from modport.agent_runtime import AgentRuntimeContext, build_custom_tools
from modport.artifact_retention import ArtifactRetentionError, _store_archive, apply_retention, restore_archived_artifact
from modport.continuation import continue_from_planner
from modport.desktop_driver import PersistentSupervisor, run_instance
from modport.desktop_service import DesktopApplication, DesktopServer
from modport.desktop_state import DesktopState, publish_snapshot
from modport.development import step_development_integrate
from modport.environment_wrapper_cache import EnvironmentWrapperDistributionCache, load_wrapper_distribution
from modport.evidence import atomic_json
from modport.graph_rag import record_repair_attempt, sync_run_graph
from modport.lifecycle import read_driver_observation_readonly
from modport.memory_admission import MemoryPolicy, MemorySnapshot
from modport.memory_leases import memory_permit
from modport.model_policy import load_model_config, update_model_config
from modport.native_projection import read_run_snapshot_readonly
from modport.opencode_shell_mcp import _bounded_command, execute_workspace_tool
from modport.runner import DriverLease, DriverLeaseBusyError, DriverLeaseError, is_driver_lease_held
from modport.runtime_cow import begin_runtime_tx, hold_baseline_read_lock, settle_runtime_tx
from modport.sdk_compat import sdk_state_db_path
from modport.sdk_workflows import open_modport_workflow_engine
from modport.shared_environment import _sdk_cleanup_confirmed, shared_environment_lease, storage_root, storage_root_context
from modport.storage_maintenance import ReclamationLifecycle
from modport.target_runtime import clear_pending_runtime_tx, consume_pending_runtime_tx
from modport.watchdog_process import DesktopWatchdog
from modport.web_data import ProgressStore
from modport.wiki_contributions import UPSTREAM as _WIKI_UPSTREAM, GitHubContributor
from modport.working_goal import update_working_goal_workspace
from tests.support.builders import make_run_root, make_step_context
from tests.support.stage_fakes import registry


def _skill_request() -> MigrationRequest:
    return MigrationRequest(
        "demo_mod",
        "https://example.invalid/demo.git",
        "1.21",
        "26.1",
        source_revision="a" * 40,
        workflow_mode="skill_generation",
        skill_kind="platform",
        budget=Budget(max_seconds=3600),
    )


def _local_migration_request(ws: Path) -> MigrationRequest:
    return MigrationRequest(
        "demo_mod",
        ws.as_uri(),
        "1.20.1",
        "1.21.1",
        source_revision="a" * 40,
        source_snapshot=True,
        local_workspace={"mode": "direct", "path": str(ws), "original_path": str(ws)},
        budget=Budget(max_seconds=3600),
    )


def _handlers_map(**kwargs):
    return registry(**kwargs)


def _record_dead_driver_epoch(root: Path, run_id: str, epoch: int, pid: int, ticks: str) -> None:
    eng = open_modport_workflow_engine(root, enable_dbos=False)
    try:
        doc = json.dumps({"driver_epoch": epoch, "pid": pid, "start_ticks": ticks, "recorded_at": time.time()})
        with eng.db.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO sdk_kv_meta (namespace, k, v, updated_at) VALUES ('wf_driver_history', :k, :v, :ts) "
                    "ON CONFLICT(namespace, k) DO UPDATE SET v = excluded.v, updated_at = excluded.updated_at"
                ),
                {"k": run_id, "v": doc, "ts": time.time()},
            )
    finally:
        eng.close()


class RunLifecycleConcurrencyAuditTests(unittest.TestCase):
    """Findings #1, #2, #9 (runtime cleanup), #21.4a, #21.4b."""

    def test_finding1_cancel_never_overwritten_to_failed_and_blocks_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            ops = MigrationOperations(handlers=_handlers_map(), isolation_mode="thread")
            ops.submit(_skill_request(), run_dir=root, run_id="run-cancel-1")
            ops.cancel(root, "run-cancel-1")
            self.assertFalse((root / ".modport/control/host-stop.json").exists())

            engine = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                updated = engine.store.update_run_status("run-cancel-1", "failed", error={"message": "late fault"})
                self.assertFalse(updated)
                self.assertEqual("cancelled", engine.store.get_run("run-cancel-1")["status"])
            finally:
                engine.close()

            with self.assertRaisesRegex(ValueError, "cancelled"):
                ops.reopen(root, "run-cancel-1", reason="illegal retry")

    def test_finding2_and_21_4b_reopen_continue_guards_locks_and_envelope_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            ops = MigrationOperations(handlers=_handlers_map(), isolation_mode="thread")
            ops.submit(_skill_request(), run_dir=root, run_id="run-cont-1")

            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.update_run_status("run-cont-1", "failed", error={"message": "boom"})
                orig_req_json = eng.store.get_run("run-cont-1")["request"]
            finally:
                eng.close()

            with DriverLease(root, "run-cont-1"):
                with self.assertRaises(DriverLeaseBusyError):
                    ops.reopen(root, "run-cont-1", reason="concurrent reopen")
                with self.assertRaises(DriverLeaseBusyError):
                    continue_from_planner(ops, root, "run-cont-1", reason="concurrent continue")

            before_header = (root / "run.json").read_text(encoding="utf-8")
            with patch("modport.lifecycle.open_modport_workflow_engine") as mock_open:
                fake_eng = MagicMock()
                fake_eng.store.get_run.return_value = {"status": "failed", "request": orig_req_json}
                fake_eng.reopen_run.side_effect = RuntimeError("db failure")
                mock_open.return_value = fake_eng
                with self.assertRaisesRegex(RuntimeError, "db failure"):
                    continue_from_planner(
                        ops,
                        root,
                        "run-cont-1",
                        reason="failing swap",
                        model_policy=update_model_config(load_model_config(), "coder", "openai/mock-m", "low"),
                    )
            self.assertEqual(before_header, (root / "run.json").read_text(encoding="utf-8"))

            new_models = update_model_config(load_model_config(), "coder", "openai/mock-m", "low")
            continue_from_planner(ops, root, "run-cont-1", reason="swap model", model_policy=new_models)
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.update_run_status("run-cont-1", "failed", error={"message": "boom2"})
            finally:
                eng.close()
            ops.reopen(root, "run-cont-1", reason="retry after continue")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                self.assertEqual(orig_req_json, eng.store.get_run("run-cont-1")["request"])
            finally:
                eng.close()

            ops.cancel(root, "run-cont-1")
            with self.assertRaisesRegex(ValueError, "cancelled"):
                continue_from_planner(ops, root, "run-cont-1", reason="after cancel")

            root_ok = Path(tmp) / "run-ok"
            ops.submit(_skill_request(), run_dir=root_ok, run_id="run-ok-1")
            eng = open_modport_workflow_engine(root_ok, enable_dbos=False)
            try:
                eng.store.update_run_status("run-ok-1", "succeeded", result={"ok": True})
            finally:
                eng.close()
            with self.assertRaisesRegex(ValueError, "succeeded"):
                continue_from_planner(ops, root_ok, "run-ok-1", reason="reopen succeeded")

    def test_finding9_agent_app_closed_if_engine_open_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            ops = MigrationOperations(handlers=None, isolation_mode="thread")
            run = ops.submit(_skill_request(), run_dir=root, run_id="run-ctrl-leak")
            fake_app = MagicMock()
            with (
                patch("modport.operations.build_agent_app", return_value=fake_app),
                patch("modport.operations.open_modport_workflow_engine", side_effect=RuntimeError("boom engine")),
            ):
                with self.assertRaisesRegex(RuntimeError, "boom engine"):
                    ops.execute(run)
            fake_app.close.assert_called_once()

    def test_finding21_4a_driver_lease_exit_always_releases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            root.mkdir()
            with self.assertRaises(KeyboardInterrupt):
                with DriverLease(root, "run-lease-exit", heartbeat_interval=60.0):
                    self.assertTrue(is_driver_lease_held(root))
                    raise KeyboardInterrupt("interrupted")
            self.assertFalse(is_driver_lease_held(root))


class DesktopWatchdogConcurrencyAuditTests(unittest.TestCase):
    """Findings #3, #7, #9 (projection), #11, #12, #21.4d."""

    def _make_desktop_instance(self, tmp: str, *, local_ws: Path | None = None, watchdog_enabled: bool = True):
        data_root = Path(tmp) / "desktop-data"
        store = DesktopState(data_root)
        inst_id = "desktop-" + "1" * 32
        root = store.run_dir(inst_id)
        ops = MigrationOperations(handlers=_handlers_map(), isolation_mode="thread")
        req = _local_migration_request(local_ws) if local_ws is not None else _skill_request()
        ops.submit(req, run_dir=root, run_id=inst_id)
        store.register(inst_id, "demo-mod")
        if local_ws is not None:
            store.reserve_workspace(inst_id, local_ws)
        header = json.loads((root / "run.json").read_text(encoding="utf-8"))
        header["watchdog_policy"] = {"enabled": watchdog_enabled, "inactivity_seconds": 600}
        atomic_json(root / "run.json", header)
        return store, inst_id, root, header

    def test_finding3_workspace_not_released_while_driver_active_or_failed_recoverable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "direct-ws"
            ws.mkdir()
            store, inst_id, root, header = self._make_desktop_instance(tmp, local_ws=ws, watchdog_enabled=True)
            other_inst = "desktop-" + "2" * 32

            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.cancel_run(inst_id, reason="user_cancelled")
            finally:
                eng.close()

            with DriverLease(root, inst_id):
                publish_snapshot(header, {"run_id": inst_id, "state": "cancelled", "generation": 1, "revision": 5, "tasks": {}, "waits": {}}, force=True)
                with self.assertRaisesRegex(ValueError, "重叠"):
                    store.reserve_workspace(other_inst, ws)

            publish_snapshot(header, {"run_id": inst_id, "state": "cancelled", "generation": 1, "revision": 6, "tasks": {}, "waits": {}}, force=True)
            store.reserve_workspace(other_inst, ws)
            store.release_workspace(other_inst)

            inst_id2 = "desktop-" + "3" * 32
            r2 = store.run_dir(inst_id2)
            ws2 = Path(tmp) / "direct-ws-2"
            ws2.mkdir()
            ops = MigrationOperations(handlers=_handlers_map(), isolation_mode="thread")
            ops.submit(_local_migration_request(ws2), run_dir=r2, run_id=inst_id2)
            store.register(inst_id2, "demo-mod-2")
            store.reserve_workspace(inst_id2, ws2)
            eng2 = open_modport_workflow_engine(r2, enable_dbos=False)
            try:
                eng2.store.update_run_status(inst_id2, "failed", error={"type": "Crash", "message": "recoverable"})
            finally:
                eng2.close()
            hdr2 = json.loads((r2 / "run.json").read_text(encoding="utf-8"))
            publish_snapshot(hdr2, {"run_id": inst_id2, "state": "failed", "generation": 1, "revision": 3, "tasks": {}, "waits": {}}, force=True)
            with self.assertRaisesRegex(ValueError, "重叠"):
                store.reserve_workspace(other_inst, ws2)

    def test_finding7_and_finding3_watchdog_breaker_trips_across_reopens_and_checks_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "direct-ws"
            ws.mkdir()
            store, inst_id, root, header = self._make_desktop_instance(tmp, local_ws=ws, watchdog_enabled=True)

            state = {"run_id": inst_id, "state": "failed", "generation": 1, "revision": 5}

            class _FakeSDK:
                def deliver_notifications(self, *_a, **_kw):
                    return 0

                def get_run_summary(self, _rid):
                    return dict(state)

            class _FakeOps:
                def watchdog_recover(self, _root, _rid):
                    state["generation"] += 1
                    state["revision"] += 1
                    state["state"] = "running"
                    eng = open_modport_workflow_engine(root, enable_dbos=False)
                    try:
                        eng.reopen_run(inst_id, reason="watchdog_recovery")
                    finally:
                        eng.close()
                    return {"status": "reopened", "reason": "reopened_failed_run"}

            launched: list[str] = []

            class _FakeSup:
                platform = "Other"

                def launch_driver(self, iid):
                    launched.append(iid)

            now = [1000.0]
            wd = DesktopWatchdog(
                store, inst_id, _FakeSDK(), operations=_FakeOps(), supervisor=_FakeSup(),
                accept_notification=lambda *_a, **_kw: None, clock=lambda: now[0],
            )
            tripped = None
            for idx in range(6):
                state["state"] = "failed"
                eng = open_modport_workflow_engine(root, enable_dbos=False)
                try:
                    eng.store.update_run_status(inst_id, "failed", error={"message": f"crash-{idx}"})
                finally:
                    eng.close()
                _record_dead_driver_epoch(root, inst_id, idx + 1, 999000 + idx, f"dead-boot:{idx}")
                now[0] += 5000.0
                out = wd.step()
                if out.get("reason") == "zero_progress_crash_circuit_breaker":
                    tripped = out
                    break
            self.assertFalse((root / "desktop-driver-state.json").exists())
            self.assertIsNotNone(tripped, "Zero-progress crash circuit breaker MUST trip despite reopen bumping gen+rev")
            self.assertEqual("terminal", tripped["state"])
            self.assertGreaterEqual(tripped["zero_progress_crashes"], 4)

            ws_conflict = Path(tmp) / "direct-ws-conflict"
            ws_conflict.mkdir()
            inst_a = "desktop-" + "a" * 32
            inst_b = "desktop-" + "b" * 32
            root_a = store.run_dir(inst_a)
            MigrationOperations(handlers=_handlers_map()).submit(
                _local_migration_request(ws_conflict),
                run_dir=root_a,
                run_id=inst_a,
            )
            store.register(inst_a, "mod-a")
            store.reserve_workspace(inst_b, ws_conflict)
            _record_dead_driver_epoch(root_a, inst_a, 1, 888888, "dead:1")
            launched_a: list[str] = []

            class _FakeSDKA:
                def deliver_notifications(self, *_a, **_kw):
                    return 0

                def get_run_summary(self, _rid):
                    return {"run_id": inst_a, "state": "running", "generation": 1, "revision": 2}

            class _FakeSupA:
                platform = "Other"

                def launch_driver(self, iid):
                    launched_a.append(iid)

            wd_a = DesktopWatchdog(
                store, inst_a, _FakeSDKA(), supervisor=_FakeSupA(),
                accept_notification=lambda *_a, **_kw: None, clock=lambda: now[0],
            )
            res_a = wd_a.step()
            self.assertEqual("workspace_reservation_conflict", res_a["reason"])
            self.assertEqual([], launched_a)

    def test_finding9_and_11_monotonic_projection_and_atomic_enqueue_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, inst_id, root, header = self._make_desktop_instance(tmp)
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.cancel_run(inst_id, reason="user_cancelled")
            finally:
                eng.close()
            publish_snapshot(header, {"run_id": inst_id, "state": "cancelled", "generation": 1, "revision": 10, "tasks": {}, "waits": {}}, force=True)
            publish_snapshot(header, {"run_id": inst_id, "state": "running", "generation": 1, "revision": 9, "tasks": {}, "waits": {}}, force=True)
            publish_snapshot(header, {"run_id": inst_id, "state": "running", "generation": 1, "revision": 12, "tasks": {}, "waits": {}}, force=True)
            desktop_doc = json.loads((root / "desktop-status.json").read_text(encoding="utf-8"))
            monitor_doc = json.loads((root / "artifacts" / "monitor" / "monitor-status.json").read_text(encoding="utf-8"))
            self.assertEqual("cancelled", desktop_doc["status"])
            self.assertEqual("cancelled", monitor_doc["run_state"])

            # Even if desktop-status.json is tampered to say 'running', authoritative state.sqlite3 status='cancelled' blocks enqueue_message!
            atomic_json(root / "desktop-status.json", {**desktop_doc, "status": "running", "sdk_state": "running"})
            with self.assertRaisesRegex(ValueError, "已结束"):
                store.enqueue_message(inst_id, "hello zombie")

    def test_finding12_duplicate_driver_rejected_by_flock_and_cancelled_launch_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, inst_id, root, _header = self._make_desktop_instance(tmp)
            with DriverLease(root, inst_id):
                with self.assertRaises(DriverLeaseBusyError):
                    run_instance(store.root, inst_id)
            self.assertFalse((root / "desktop-driver-state.json").exists())

            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.cancel_run(inst_id, reason="user_cancelled")
            finally:
                eng.close()
            atomic_json(root / "desktop-watchdog-control.json", {"instance": inst_id, "suppressed": True, "reason": "user_cancelled", "at": time.time()})
            sup = PersistentSupervisor(store)
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                sup.launch(inst_id)
            ctrl = json.loads((root / "desktop-watchdog-control.json").read_text(encoding="utf-8"))
            self.assertTrue(ctrl["suppressed"])

    def test_finding21_4d_create_run_releases_workspace_on_register_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / "data"
            ws = Path(tmp) / "mod-src"
            ws.mkdir()
            (ws / "build.gradle").write_text("// demo\n", encoding="utf-8")
            svc = DesktopApplication(data_root)
            with (
                patch.object(svc, "environment", return_value={"ready": True}),
                patch("modport.desktop_service.prepare_local_workspace", return_value={
                    "source_repository": ws.as_uri(),
                    "source_revision": "a" * 40,
                    "source_snapshot": True,
                    "workspace": {"mode": "direct", "path": str(ws), "original_path": str(ws)},
                    "file_count": 1,
                    "excluded_count": 0,
                    "warnings": [],
                }),
                patch.object(svc.state, "register", side_effect=RuntimeError("db error")),
                patch("modport.operations.MigrationOperations") as mock_ops_cls,
            ):
                mock_ops_cls.return_value.submit.return_value = MagicMock(snapshot={"state": "running"})
                svc._local_sources["tok1"] = {"path": str(ws)}
                with self.assertRaisesRegex(RuntimeError, "db error"):
                    svc.create_run({
                        "project_name": "Demo",
                        "source_mode": "local",
                        "local_source_token": "tok1",
                        "local_workspace_mode": "direct",
                        "direct_workspace_confirmed": True,
                        "source_minecraft": "1.21",
                        "target_minecraft": "26.1",
                        "source_loader": "neoforge",
                        "target_loader": "neoforge",
                        "max_seconds": 600,
                        "max_tokens": 50000,
                        "model_config": load_model_config(),
                    })
            svc.state.reserve_workspace("desktop-" + "9" * 32, ws)


class AgentRuntimeAndSandboxAuditTests(unittest.TestCase):
    """Findings #4, #5, #6, #8, #10, #18, #20, #21.3, #21.4e on native AgentApp + GitStore."""

    def test_finding4_and_5_stateless_tools_and_storage_root_context_thread_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s1 = Path(tmp) / "store1"
            s2 = Path(tmp) / "store2"
            s1.mkdir()
            s2.mkdir()
            prior = os.environ.get("MODPORT_STORAGE_ROOT")
            observed: dict[str, Path] = {}
            barrier = threading.Barrier(2)

            def worker(name: str, target: Path):
                with storage_root_context(str(target)):
                    barrier.wait(timeout=5)
                    observed[name] = storage_root()
                    barrier.wait(timeout=5)

            t1 = threading.Thread(target=worker, args=("t1", s1))
            t2 = threading.Thread(target=worker, args=("t2", s2))
            t1.start()
            t2.start()
            t1.join(5)
            t2.join(5)
            self.assertEqual(s1.resolve(), observed["t1"])
            self.assertEqual(s2.resolve(), observed["t2"])
            self.assertEqual(prior, os.environ.get("MODPORT_STORAGE_ROOT"))

            # Custom tools require bound context_payload["workspace"] and never leak across concurrent workspaces
            root = Path(tmp) / "run"
            ws_a = root / ".modport/sdk/workspaces/a/workspace"
            ws_b = root / ".modport/sdk/workspaces/b/workspace"
            ws_a.mkdir(parents=True)
            ws_b.mkdir(parents=True)
            tools = build_custom_tools(AgentRuntimeContext(run_dir=root))
            with self.assertRaises(PermissionError):
                tools["update_working_goal"]["handler"]({"goal": "orphan"}, {})
            tools["update_working_goal"]["handler"]({"goal": "goal-A"}, {"workspace": str(ws_a)})
            tools["update_working_goal"]["handler"]({"goal": "goal-B"}, {"workspace": str(ws_b)})
            self.assertIn("goal-A", (ws_a / ".modport/working-goal.json").read_text(encoding="utf-8"))
            self.assertIn("goal-B", (ws_b / ".modport/working-goal.json").read_text(encoding="utf-8"))

    def test_finding8_converge_loop_stagnation_parks_and_reopen_resets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"

            def always_rework(ctx, **_kwargs):
                allowed = list((ctx.decision_context or {}).get("allowed_rework_targets") or ())
                return Decision.rework(allowed[0]["ticket_id"], instructions="stagnant")

            ops = MigrationOperations(handlers=_handlers_map(overrides={"platform_skill_review": always_rework}), isolation_mode="thread")
            run = ops.submit(_skill_request(), run_dir=root, run_id="run-stagnant")
            parked = ops.execute(run)
            self.assertEqual("waiting", parked.status)
            self.assertEqual("parked_action_required", parked.snapshot["sdk_workflow_status"])
            self.assertFalse((root / "artifacts/final-gate-breaker.json").exists())

            ops_ok = MigrationOperations(handlers=_handlers_map(), isolation_mode="thread")
            reopened = ops_ok.reopen(root, "run-stagnant", stage="platform_diff", reason="operator reset")
            done = ops_ok.execute(reopened)
            self.assertEqual("succeeded", done.status)

    def test_finding21_3_bounded_command_reserves_positive_cleanup_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            ws = root / ".modport/sdk/workspaces/t1/workspace"
            ws.mkdir(parents=True)
            recorded_kwargs: list[dict] = []

            def fake_bounded(_argv, _ws, timeout, **kwargs):
                recorded_kwargs.append({"timeout": timeout, **kwargs})
                return {"exit_code": 0, "stdout": "ok", "stderr": "", "stdout_truncated": False, "stderr_truncated": False}

            rt_ctx = AgentRuntimeContext(run_dir=root, deadline_epoch=time.time() + 10.0)
            with (
                patch("modport.handlers._sandboxed_build_command", return_value=["true"]),
                patch("modport.opencode_shell_mcp._bounded_command", side_effect=fake_bounded),
            ):
                execute_workspace_tool(rt_ctx, ws, "run_project_command", {"command": "./gradlew classes", "timeout_seconds": 10}, agent="coder")
            self.assertEqual(1, len(recorded_kwargs))
            self.assertGreater(recorded_kwargs[0]["cleanup_timeout"], 0.0)
            self.assertLessEqual(recorded_kwargs[0]["timeout"], 10.0)

    def test_finding20_git_store_three_way_merge_and_owned_paths_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, base_sha = make_run_root(
                Path(tmp),
                run_id="run-merge",
                files={"src/A.java": "class A {}\n", "src/B.java": "class B {}\n"},
            )
            plan_tasks = [
                {"id": "u1", "dependencies": [], "owned_paths": ["src/A.java"]},
                {"id": "u2", "dependencies": [], "owned_paths": ["src/B.java"]},
            ]
            ctx = make_step_context(
                root,
                ticket_id="integrate",
                role="development_integrate",
                base_sha=base_sha,
                input_artifacts={
                    "implementation_manifest": (
                        json.dumps({"tasks": plan_tasks}),
                        ".modport/in/implementation-manifest.json",
                    )
                },
            )
            c1 = ctx.git.commit_synthetic(base_sha=base_sha, files={"src/A.java": "class A { int x = 1; }\n"}, ticket_id="u1", rev=1)
            c2 = ctx.git.commit_synthetic(base_sha=base_sha, files={"src/B.java": "class B { int y = 2; }\n"}, ticket_id="u2", rev=1)
            s1 = SimpleNamespace(data={"unit": "u1", "touched_files": ["src/A.java"]}, git_commit=c1)
            s2 = SimpleNamespace(data={"unit": "u2", "touched_files": ["src/B.java"]}, git_commit=c2)
            out = step_development_integrate.fn(ctx, impl={"tasks": plan_tasks}, coders=[s1, s2], units=["u1", "u2"], base=base_sha)
            self.assertEqual(["u1", "u2"], out["integrated_units"])
            self.assertIn("int x = 1;", (ctx.workspace / "src/A.java").read_text(encoding="utf-8"))
            self.assertIn("int y = 2;", (ctx.workspace / "src/B.java").read_text(encoding="utf-8"))

            # Out-of-bounds edit by u1 touching src/B.java MUST fail owned_paths validation!
            c_bad = ctx.git.commit_synthetic(base_sha=base_sha, files={"src/B.java": "class B { int hijack = 1; }\n"}, ticket_id="u1_bad", rev=1)
            s_bad = SimpleNamespace(data={"unit": "u1", "touched_files": ["src/B.java"]}, git_commit=c_bad)
            with self.assertRaisesRegex(ValueError, "owned_paths"):
                step_development_integrate.fn(ctx, impl={"tasks": plan_tasks}, coders=[s_bad, s2], units=["u1", "u2"], base=base_sha)

    def test_finding21_4e_working_goal_workspace_confined_atomic_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ephem-ws"
            ws.mkdir()
            res = update_working_goal_workspace(ws, {"goal": "Migrate blocks", "completed_steps": ["scan"], "remaining_steps": ["compile"]})
            self.assertFalse(res["isError"])
            self.assertEqual("Migrate blocks", res["value"]["working_goal"]["objective"])
            saved = json.loads((ws / ".modport/working-goal.json").read_text(encoding="utf-8"))
            self.assertEqual("Migrate blocks", saved["current"]["objective"])


class StorageRuntimeAndGraphWikiWebAuditTests(unittest.TestCase):
    """Findings #13, #14, #15, #16, #17, #19, #21.1, #21.2."""

    def test_finding13_graph_rag_atomic_wiki_sync_and_concurrent_repair_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            wiki_dir = root / "artifacts" / "wiki" / "pages"
            wiki_dir.mkdir(parents=True)
            atomic_json(wiki_dir / "p1.json", {
                "id": "p1",
                "kind": "platform",
                "source": {"loader": "forge", "minecraft": "1.21"},
                "target": {"loader": "neoforge", "minecraft": "26.1"},
                "entries": [{"id": "e1", "category": "api", "summary": "Changed Foo"}],
            })
            with patch("modport.graph_rag._ingest_wiki_pages_conn", side_effect=RuntimeError("wiki failed")):
                with self.assertRaisesRegex(RuntimeError, "wiki failed"):
                    sync_run_graph(root)
            stats = sync_run_graph(root)
            self.assertEqual(1, stats["wiki_entries"])

            results: list[dict] = []
            errors: list[Exception] = []
            barrier = threading.Barrier(6)

            def writer(idx: int):
                try:
                    barrier.wait(timeout=5)
                    res = record_repair_attempt(
                        root,
                        scope_key="unit-x",
                        author_task_id="coder.unit-x",
                        author_stage="coder",
                        author_execution_id=f"exec-{idx}",
                        hypothesis=f"hyp {idx}",
                    )
                    results.append(res)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertEqual([], errors)
            self.assertEqual([1, 2, 3, 4, 5, 6], sorted(r["attempt_seq"] for r in results))

    def test_finding14_github_login_cancelled_state_monotonic_and_cleanup_guards_reaped_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gh = GitHubContributor(Path(tmp) / "data", executable="/bin/true")
            reaped_proc = MagicMock()
            reaped_proc.pid = 54321
            reaped_proc.poll.return_value = 0
            with patch("modport.wiki_contributions.os.killpg") as mock_killpg:
                gh._cleanup(reaped_proc)
            mock_killpg.assert_not_called()

            fake_proc = MagicMock()
            fake_proc.pid = 99999
            fake_proc.returncode = 0
            fake_proc.poll.return_value = 0
            fake_proc.stdout = MagicMock(closed=True)
            fake_proc.stderr = MagicMock(closed=True)
            fake_stdin = MagicMock()
            fake_guard = MagicMock()

            def fake_capture(_proc, on_output=None):
                gh._login["state"] = "cancelled"
                if on_output:
                    on_output(b"Code: ABCD-1234\n")
                return [bytearray(), bytearray()], [], threading.Event()

            gh._login = {"state": "starting", "verification_url": None, "user_code": None}
            gh._login_process = fake_proc
            with (
                patch.object(gh, "_capture", side_effect=fake_capture),
                patch.object(gh, "status", side_effect=RuntimeError("unexpected status boom")),
            ):
                gh._watch_login(fake_proc, fake_stdin, fake_guard)
            self.assertEqual("cancelled", gh.login_status()["state"])
            self.assertIsNone(gh._login_process)

            order: list[str] = []
            srv = DesktopServer.__new__(DesktopServer)
            srv.application = SimpleNamespace(github=SimpleNamespace(close=lambda: order.append("github_close")))
            with patch("modport.desktop_service.ThreadingHTTPServer.server_close", side_effect=lambda: order.append("super_close")):
                srv.server_close()
            self.assertEqual(["super_close", "github_close"], order)

    def test_finding15_process_cleanup_unknown_never_misclassified_as_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            ops = MigrationOperations(handlers=_handlers_map(), isolation_mode="thread")
            ops.submit(_skill_request(), run_dir=root, run_id="run-clean-1")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.record_trace("run-clean-1", "process_cleanup", payload={"execution_id": "exec-1", "attempt": 1, "fence": 1, "state": "confirmed"})
                eng.store.record_trace("run-clean-1", "process_cleanup", payload={"execution_id": "exec-1", "attempt": 1, "fence": 1, "state": "unknown"})
                eng.store.record_trace("run-clean-1", "process_cleanup", payload={"execution_id": "exec-10", "attempt": 1, "fence": 1, "state": "confirmed"})
            finally:
                eng.close()

            owner = {
                "run_dir": str(root.resolve()),
                "run_id": "run-clean-1",
                "state_path": str(sdk_state_db_path(root).resolve()),
                "source_id": "modport-sdk-0.9",
                "execution_id": "exec-1",
                "attempt": 1,
                "fence": 1,
            }
            self.assertFalse(_sdk_cleanup_confirmed(owner, time.time() + 30, lambda: True))

            lc = ReclamationLifecycle.__new__(ReclamationLifecycle)
            lc.root = root.resolve()
            lc._state_db = sdk_state_db_path(root).resolve()
            lc.cleanup = {}
            lc.cleanup_confirmations = {}
            lc.cleanup_diagnostics = {}
            lc.storage_observations = {}
            lc._check_storage_observations = lambda: None
            self.assertFalse(lc._cleanup_confirmed("exec-1", "run-clean-1", {"state": "failed", "attempt": 1}))
            self.assertTrue(lc._cleanup_confirmed("exec-10", "run-clean-1", {"state": "failed", "attempt": 1}))

    def test_finding16_cow_orphan_self_heal_reader_lock_and_pending_tx_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_root = Path(tmp) / "env"
            run_root = Path(tmp) / "run"
            env_root.mkdir()
            run_root.mkdir()

            tx1 = begin_runtime_tx(env_root, "default", execution_id="exec-1", nonce="11111111aaaa")
            orphan = tx1.scope_root / "committed" / "1"
            orphan.mkdir(parents=True, exist_ok=True)
            (orphan / "stale.txt").write_text("orphan", encoding="utf-8")
            (tx1.tx_dir / "good.txt").write_text("fresh", encoding="utf-8")
            res = settle_runtime_tx(run_root, tx1, exit_code=0)
            self.assertEqual("committed", res["outcome"])
            self.assertEqual(1, res["committed_seq"])
            self.assertEqual("fresh", (tx1.scope_root / "committed" / "1" / "good.txt").read_text(encoding="utf-8"))

            with hold_baseline_read_lock(tx1.scope_root, 0):
                for i in range(2, 6):
                    tx = begin_runtime_tx(env_root, "default", execution_id=f"exec-{i}", nonce=f"{i:08x}bbbb")
                    settle_runtime_tx(run_root, tx, exit_code=0)
                self.assertTrue((tx1.scope_root / "committed" / "0").is_dir())

            from modport import target_runtime

            target_runtime._PENDING.spec = {"execution_id": "exec-A", "base_seq": 0}
            self.assertIsNone(consume_pending_runtime_tx(expected_execution_id="exec-B"))
            target_runtime._PENDING.spec = {"execution_id": "exec-A", "base_seq": 0}
            clear_pending_runtime_tx()
            self.assertIsNone(consume_pending_runtime_tx())

            storage = Path(tmp) / "storage"
            env_dir = storage / "test-environments" / "env1"
            with shared_environment_lease(storage, [], deadline_epoch=time.time() + 30, shared_paths=[env_dir]):
                with shared_environment_lease(storage, [], deadline_epoch=time.time() + 1, shared_paths=[env_dir]):
                    pass
                with self.assertRaises(TimeoutError):
                    with shared_environment_lease(storage, [env_dir], deadline_epoch=time.time() + 0.15):
                        pass

    def test_finding17_memory_lease_atomic_tmp_publish_and_orphan_tmp_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mdir = Path(tmp) / "mem"
            mdir.mkdir(mode=0o700)
            stray = mdir / (".tmp-" + "a" * 32)
            stray.write_bytes(b"")
            stray.chmod(0o600)
            ctx = {"run_id": "r", "task_id": "t", "stage_id": "target_build", "command_id": "c", "run_dir": tmp, "attempt": 1}
            snap = MemorySnapshot(available_bytes=16 * 1024**3, ceiling_bytes=16 * 1024**3, source="test")
            policy = MemoryPolicy(heavy_slot_bytes=1024**3, host_guard_bytes=1024**3)
            with memory_permit(ctx, probe=lambda: snap, policy=policy, directory=mdir, wait_seconds=0.05):
                self.assertFalse(stray.exists())
                leases = list(mdir.glob("*.lease"))
                self.assertEqual(1, len(leases))
                doc = json.loads(leases[0].read_text(encoding="utf-8"))
                self.assertEqual(1, doc["version"])

    def test_finding19_web_data_large_detail_recovers_from_ready_plus_stale_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / "runs"
            run_path = runs_dir / "r1"
            run_path.mkdir(parents=True)
            store = ProgressStore(runs_dir)
            started = threading.Event()

            def fake_load(_ident, _path, _fp):
                started.set()

            fp = ("f1", 100)
            store._cache["r1"] = (time.monotonic(), None, {"id": "r1", "stale": True})
            store._large_loads["r1"] = (fp, "ready", None)
            with (
                patch.object(store, "_fingerprint", return_value=fp),
                patch.object(store, "_list_preview", return_value={"id": "r1"}),
                patch.object(store, "_load_large", side_effect=fake_load),
            ):
                row = store._large_detail("r1", run_path)
            self.assertTrue(row["detail_pending"])
            self.assertTrue(started.wait(2.0))

    def test_finding21_1_wrapper_cache_cleans_failed_candidate_and_validates_before_publish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache-root"
            gradle_home = Path(tmp) / "gradle-home"
            root.mkdir()
            gradle_home.mkdir()
            good_zip_bytes_path = Path(tmp) / "good.zip"
            with zipfile.ZipFile(good_zip_bytes_path, "w") as zf:
                zf.writestr("gradle-8.10/bin/gradle", "#!/bin/sh\n")
            good_bytes = good_zip_bytes_path.read_bytes()
            import hashlib

            good_sha = hashlib.sha256(good_bytes).hexdigest()
            calls = {"n": 0}

            def fake_download(_url, dest: Path, *, deadline=None):
                del deadline
                calls["n"] += 1
                if calls["n"] == 1:
                    dest.write_bytes(b"partial-broken-download")
                    raise OSError("primary URL failed")
                dest.write_bytes(good_bytes)
                return good_sha, len(good_bytes)

            cache = EnvironmentWrapperDistributionCache(root)
            props = Path(tmp) / "gradle-wrapper.properties"
            props.write_text(
                f"distributionUrl=https\\://services.gradle.org/distributions/gradle-8.10-bin.zip\n"
                f"distributionSha256Sum={good_sha}\n",
                encoding="utf-8",
            )
            dist = load_wrapper_distribution(props)
            self.assertIsNotNone(dist)
            with patch("modport.environment_wrapper_cache._write_download", side_effect=fake_download):
                out = cache.seed(dist, gradle_home, timeout_seconds=30.0)
            self.assertIsNotNone(out)
            self.assertEqual("stored", out["state"])
            self.assertEqual(2, calls["n"])

    def test_finding21_2_artifact_retention_uses_atomic_replace_and_respects_driver_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            archive = Path(tmp) / "archive"
            root.mkdir()
            archive.mkdir()
            src = root / "artifacts" / "continuations" / "seg1" / "prepared.json"
            src.parent.mkdir(parents=True)
            src.write_bytes(b'{"hello":"world"}')
            import hashlib

            fp = {"sha256": hashlib.sha256(src.read_bytes()).hexdigest(), "size": src.stat().st_size}
            rec = _store_archive(src, archive, fp)
            dest = archive / rec["locator"]
            self.assertEqual(1, dest.lstat().st_nlink)

            with DriverLease(root, "run-ret"):
                with patch("modport.artifact_retention._device", side_effect=lambda p: 1 if p == root.resolve() else 2):
                    rep = apply_retention(root, {"schema_version": 1, "candidates": []}, archive)
                self.assertTrue(any("active writer" in e["reason"] for e in rep["errors"]))
                with self.assertRaisesRegex(ArtifactRetentionError, "active workspace writer"):
                    restore_archived_artifact(root, "artifacts/continuations/seg1/prepared.json")

    def test_sdk09_reopen_epoch_projection_atomic_cancel_invocations_and_web_race_discard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            ops = MigrationOperations(handlers=_handlers_map(), isolation_mode="thread")
            ops.submit(_skill_request(), run_dir=root, run_id="run-sdk09")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.update_run_status("run-sdk09", "failed", error={"message": "boom"})
            finally:
                eng.close()
            ops.reopen(root, "run-sdk09", reason="test reopen epoch")
            snap = read_run_snapshot_readonly(root, "run-sdk09")
            self.assertGreaterEqual(int(snap.get("sdk_reopen_epoch") or 0), 1)
            self.assertGreaterEqual(int(snap.get("generation") or 0), 1)

            # Seed active invocation in sdk_invocations and verify cross-process ops.cancel cascades cancel_requested=1 without host-stop.json
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                now = time.time()
                with eng.db.begin() as conn:
                    conn.execute(
                        sa.insert(sdk_invocations).values(
                            invocation_id="inv-live-1", request_id="r1", run_id="run-sdk09", agent="coder",
                            state="running", parent_invocation_id=None, session_id="s1", input_json="{}",
                            output_json=None, artifacts_json="{}", error_json=None, metadata_json="{}",
                            cancel_requested=0, deadline=now + 600.0, created_at=now, updated_at=now,
                        )
                    )
            finally:
                eng.close()
            ops.cancel(root, "run-sdk09")
            self.assertFalse((root / ".modport/control/host-stop.json").exists())
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                with eng.db.connect() as conn:
                    flag = conn.execute(sa.select(sdk_invocations.c.cancel_requested).where(sdk_invocations.c.invocation_id == "inv-live-1")).scalar_one()
                    self.assertEqual(1, int(flag))
            finally:
                eng.close()

            runs_dir = Path(tmp) / "runs-web"
            rpath = runs_dir / "r-web"
            rpath.mkdir(parents=True)
            pstore = ProgressStore(runs_dir)
            fp1, fp2 = ("a", 1), ("a", 2)
            pstore._large_loads["r-web"] = (fp1, "running", None)
            with (
                patch.object(pstore, "_read_with_sidecars", return_value=({"id": "r-web", "state": "running", "stale": False}, {"s1": [{"path": "x"}]}, (1.0, str(rpath), {"ev": 1}))),
                patch.object(pstore, "_fingerprint", return_value=fp2),
            ):
                pstore._load_large("r-web", rpath, fp1)
            self.assertNotIn("r-web", pstore._summary_refs)
            self.assertNotIn("r-web", pstore._evidence_cache)
            self.assertEqual("error", pstore._large_loads["r-web"][1])


class AdversarialHardeningAndStressAuditTests(unittest.TestCase):
    """Deep adversarial regression tests covering multi-process, HTTP, and lease-loss boundaries."""

    def test_recover_refuses_while_driver_lease_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            ops = MigrationOperations(handlers=_handlers_map(), isolation_mode="thread")
            ops.submit(_skill_request(), run_dir=root, run_id="run-adv-1")
            with DriverLease(root, "run-adv-1"):
                with self.assertRaises(DriverLeaseBusyError):
                    ops.recover(root, "run-adv-1")

    def test_driver_lease_loss_aborts_execution_without_branch_fault(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"

            def slow_source(ctx, *_a, **_kw):
                time.sleep(0.4)
                from tests.support.stage_fakes import write_fixture_declared_artifacts
                from dispatcher_sdk.workflows.contracts import synthesize_mock
                from modport.triad_contracts import STEPS

                write_fixture_declared_artifacts(ctx)
                return synthesize_mock(STEPS["source"].output_schema)

            ops = MigrationOperations(handlers=_handlers_map(overrides={"source": slow_source}), isolation_mode="thread")
            run = ops.submit(_skill_request(), run_dir=root, run_id="run-lease-abort")

            calls = {"n": 0}
            real_check = DriverLease.check_health

            def flaky_check(lease_self):
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise DriverLeaseError("heartbeat died mid-stage")
                return real_check(lease_self)

            with (
                patch.object(DriverLease, "check_health", flaky_check),
                patch("dispatcher_sdk.workflows.engine.handle_branch_fault", side_effect=AssertionError("handle_branch_fault must NOT run after lease loss")),
            ):
                with self.assertRaisesRegex(DriverLeaseError, "heartbeat died mid-stage"):
                    ops.execute(run, poll_interval=0.25)
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                self.assertEqual("running", eng.store.get_run("run-lease-abort")["status"])
            finally:
                eng.close()

    def test_watchdog_breaker_and_workspace_conflict_never_reopen_failed_run_and_release_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / "desktop"
            ws = Path(tmp) / "direct-ws"
            ws.mkdir()
            store = DesktopState(data_root)
            inst_id = "desktop-" + "5" * 32
            root = store.run_dir(inst_id)
            MigrationOperations(handlers=_handlers_map()).submit(
                _local_migration_request(ws),
                run_dir=root,
                run_id=inst_id,
            )
            store.register(inst_id, "demo")
            store.reserve_workspace(inst_id, ws)

            state = {"run_id": inst_id, "state": "failed", "generation": 1, "revision": 5}
            recover_calls = {"n": 0}

            class _SDK:
                def deliver_notifications(self, *_a, **_kw):
                    return 0

                def get_run_summary(self, _rid):
                    return dict(state)

            class _Ops:
                def watchdog_recover(self, _root, _rid):
                    recover_calls["n"] += 1
                    state["generation"] += 1
                    state["revision"] += 1
                    state["state"] = "running"
                    eng = open_modport_workflow_engine(root, enable_dbos=False)
                    try:
                        eng.reopen_run(inst_id, reason="watchdog_recovery")
                    finally:
                        eng.close()
                    return {"status": "reopened", "reason": "reopened_failed_run"}

            class _Sup:
                platform = "Other"

                def launch_driver(self, _iid):
                    pass

            now = [1000.0]
            wd = DesktopWatchdog(store, inst_id, _SDK(), operations=_Ops(), supervisor=_Sup(),
                                 accept_notification=lambda *_a, **_kw: None, clock=lambda: now[0])
            tripped = None
            for idx in range(6):
                state["state"] = "failed"
                eng = open_modport_workflow_engine(root, enable_dbos=False)
                try:
                    eng.store.update_run_status(inst_id, "failed", error={"message": f"crash-{idx}"})
                finally:
                    eng.close()
                _record_dead_driver_epoch(root, inst_id, idx + 1, 777000 + idx, f"dead:{idx}")
                now[0] += 5000.0
                out = wd.step()
                if out.get("reason") == "zero_progress_crash_circuit_breaker":
                    tripped = out
                    break
            self.assertIsNotNone(tripped)
            self.assertEqual("failed", state["state"], "Tripping crash MUST NOT reopen failed Run in SQLite")
            self.assertEqual("failed", tripped["business_state"])
            store.reserve_workspace("desktop-" + "6" * 32, ws)

            recover_calls_b = {"n": 0}
            inst_c = "desktop-" + "7" * 32
            root_c = store.run_dir(inst_c)
            MigrationOperations(handlers=_handlers_map()).submit(
                _local_migration_request(ws),
                run_dir=root_c,
                run_id=inst_c,
            )
            store.register(inst_c, "demo-c")
            eng_c = open_modport_workflow_engine(root_c, enable_dbos=False)
            try:
                eng_c.store.update_run_status(inst_c, "failed", error={"message": "failed"})
            finally:
                eng_c.close()
            _record_dead_driver_epoch(root_c, inst_c, 1, 666001, "dead:c")

            class _SDKC:
                def deliver_notifications(self, *_a, **_kw):
                    return 0

                def get_run_summary(self, _rid):
                    return {"run_id": inst_c, "state": "failed", "generation": 1, "revision": 2}

            class _OpsC:
                def watchdog_recover(self, _root, _rid):
                    recover_calls_b["n"] += 1
                    return {"status": "reopened", "reason": "reopened_failed_run"}

            wd_c = DesktopWatchdog(store, inst_c, _SDKC(), operations=_OpsC(), supervisor=_Sup(),
                                   accept_notification=lambda *_a, **_kw: None, clock=lambda: now[0])
            out_c = wd_c.step()
            self.assertEqual("workspace_reservation_conflict", out_c["reason"])
            self.assertEqual(0, recover_calls_b["n"])

    def test_desktop_cancel_on_succeeded_preserves_lifecycle_and_stop_user_stop_keeps_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / "desktop"
            ws = Path(tmp) / "direct-ws"
            ws.mkdir()
            ops = MigrationOperations(handlers=_handlers_map(), isolation_mode="thread")
            svc = DesktopApplication(data_root, operations=ops)
            inst_id = "desktop-" + "8" * 32
            root = svc.state.run_dir(inst_id)
            ops.submit(_skill_request(), run_dir=root, run_id=inst_id)
            svc.state.register(inst_id, "demo")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.update_run_status(inst_id, "succeeded", result={"ok": True})
            finally:
                eng.close()
            svc.request("POST", f"/api/runs/{inst_id}/cancel", {"confirmed": True})
            self.assertEqual("succeeded", read_driver_observation_readonly(root, inst_id)["status"])

            inst_p = "desktop-" + "9" * 32
            root_p = svc.state.run_dir(inst_p)
            ops.submit(_local_migration_request(ws), run_dir=root_p, run_id=inst_p)
            svc.state.register(inst_p, "demo-pause")
            svc.state.reserve_workspace(inst_p, ws)
            sup = PersistentSupervisor(svc.state)
            with patch.object(sup, "_stop_component", return_value={"state": "stopped"}):
                sup.stop(inst_p, reason="user_stop")
                with self.assertRaisesRegex(ValueError, "重叠"):
                    svc.state.reserve_workspace("desktop-" + "e" * 32, ws)
                ops.cancel(root_p, inst_p)
                sup.stop(inst_p, reason="user_cancelled")
                svc.state.reserve_workspace("desktop-" + "e" * 32, ws)

    def test_bounded_command_propagates_storage_root_context_to_real_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom_storage = str((Path(tmp) / "isolated-storage").resolve())
            prior_env = os.environ.get("MODPORT_STORAGE_ROOT")
            with storage_root_context(custom_storage):
                res = _bounded_command(
                    [sys.executable, "-c", "import os; print(os.environ.get('MODPORT_STORAGE_ROOT', ''))"],
                    Path(tmp),
                    10.0,
                )
            self.assertEqual(0, res["exit_code"])
            self.assertEqual(custom_storage, res["stdout"].strip())
            self.assertEqual(prior_env, os.environ.get("MODPORT_STORAGE_ROOT"))

    def test_wiki_submit_blocks_concurrent_draft_update_during_remote_api_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gh = GitHubContributor(Path(tmp) / "data", executable="/bin/true")
            draft = gh.store.create(
                "java",
                {"java": "17"},
                {"java": "25"},
                [{
                    "id": "java.changed",
                    "category": "api",
                    "summary": "A versioned API changed",
                    "applicability": "Uses the documented API",
                    "migration": "Use the documented replacement",
                    "compat": "Use a version-specific adapter",
                    "verification": "Read the locked JDK source; runtime behavior remains unverified",
                    "evidence": [{"source": "https://openjdk.org/projects/jdk/25/", "locator": "JDK 25 source", "supports": "Version applicability"}],
                }],
            )
            update_blocked = {"entered": False, "raised": False}

            def fake_api(path, method="GET", payload=None):
                del payload
                if path == "repos/" + _WIKI_UPSTREAM and method == "GET":
                    update_blocked["entered"] = True
                    try:
                        gh.store.update(draft["id"], {"body": "mutated mid-flight"})
                    except ValueError as err:
                        if "Submission has started" in str(err):
                            update_blocked["raised"] = True
                    raise RuntimeError("abort after check")
                return {}

            with (
                patch.object(gh, "_configured_login", return_value="reader"),
                patch.object(gh, "_frozen_credentials", return_value=MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: None)),
                patch.object(gh, "status", return_value={"available": True, "authenticated": True, "login": "reader"}),
                patch.object(gh, "_api", side_effect=fake_api),
            ):
                with self.assertRaises(Exception):
                    gh.submit(draft["id"], expected_login="reader")
            self.assertTrue(update_blocked["entered"])
            self.assertTrue(update_blocked["raised"])

    def test_multiprocess_cancel_vs_reopen_stress_preserves_monotonic_cancelled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            ops = MigrationOperations(handlers=_handlers_map(), isolation_mode="thread")
            ops.submit(_skill_request(), run_dir=root, run_id="run-mp-race")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.update_run_status("run-mp-race", "failed", error={"message": "initial"})
            finally:
                eng.close()

            worker_code = (
                "import sys; from modport import MigrationOperations; "
                "ops = MigrationOperations(); mode, root, rid = sys.argv[1:4]\n"
                "for i in range(6):\n"
                "    try:\n"
                "        if mode == 'cancel': ops.cancel(root, rid)\n"
                "        else: ops.reopen(root, rid, reason=f'race-{i}')\n"
                "    except Exception:\n"
                "        pass\n"
            )
            procs = [
                subprocess.Popen([sys.executable, "-c", worker_code, "reopen", str(root), "run-mp-race"]),
                subprocess.Popen([sys.executable, "-c", worker_code, "cancel", str(root), "run-mp-race"]),
                subprocess.Popen([sys.executable, "-c", worker_code, "reopen", str(root), "run-mp-race"]),
            ]
            for p in procs:
                self.assertEqual(0, p.wait(timeout=30))
            self.assertEqual("cancelled", read_driver_observation_readonly(root, "run-mp-race")["status"])
            with self.assertRaisesRegex(ValueError, "cancelled"):
                ops.reopen(root, "run-mp-race", reason="post-race reopen")

    def test_desktop_http_concurrent_cancel_and_chat_leaves_zero_zombie_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / "desktop-http"
            ops = MigrationOperations(handlers=_handlers_map(), isolation_mode="thread")
            app = DesktopApplication(data_root, operations=ops)
            inst_id = "desktop-" + "c" * 32
            root = app.state.run_dir(inst_id)
            ops.submit(_skill_request(), run_dir=root, run_id=inst_id)
            app.state.register(inst_id, "http-race")
            header = json.loads((root / "run.json").read_text(encoding="utf-8"))
            publish_snapshot(header, {"run_id": inst_id, "state": "running", "generation": 1, "revision": 1, "tasks": {}, "waits": {}}, force=True)

            token = "a" * 64
            server = DesktopServer(("127.0.0.1", 0), app, token)
            port = server.server_address[1]
            srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
            srv_thread.start()
            try:
                statuses: list[int] = []
                barrier = threading.Barrier(5)

                def hit(path: str, payload: dict):
                    barrier.wait(timeout=5)
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    try:
                        conn.request(
                            "POST",
                            path,
                            body=json.dumps(payload).encode("utf-8"),
                            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
                        )
                        resp = conn.getresponse()
                        resp.read()
                        statuses.append(resp.status)
                    finally:
                        conn.close()

                with patch.object(app.supervisor, "suppress_watchdog"), patch.object(app.supervisor, "stop_driver"):
                    threads = [
                        threading.Thread(target=hit, args=(f"/api/runs/{inst_id}/cancel", {"confirmed": True})),
                        *[threading.Thread(target=hit, args=(f"/api/runs/{inst_id}/chat", {"message": f"msg-{i}"})) for i in range(4)],
                    ]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(15)
                self.assertIn(200, statuses)
                self.assertTrue(all(code in {200, 400} for code in statuses))
                pending = [m for m in app.state.messages(inst_id) if m["state"] in {"queued", "running"}]
                self.assertEqual([], pending)
                self.assertEqual("cancelled", read_driver_observation_readonly(root, inst_id)["status"])
            finally:
                server.shutdown()
                server.server_close()
                srv_thread.join(5)


if __name__ == "__main__":
    unittest.main()
