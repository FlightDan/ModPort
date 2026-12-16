"""Exercise the durable desktop protocols with concurrent callers and restart boundaries."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
import json
import sqlite3
import unittest
import uuid

from modport import desktop_state, lifecycle
from modport.desktop_driver import DesktopWatchdog, _publish_worker_terminal
from modport.desktop_service import DesktopApplication
from modport.desktop_state import DesktopState, publish_snapshot
from modport.desktop_supervisor import process_ondemand_desktop_chat, process_queued_desktop_chat
from modport.evidence import atomic_json
from modport.model_policy import load_model_config
from modport.native_projection import read_run_snapshot_readonly
from modport.sdk_workflows import open_modport_workflow_engine
from tests import test_concurrency_and_state_machine_audit as fixtures


class AtomicDesktopTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.app = DesktopApplication(self.base / "app", supervisor=Mock())
        self.app.environment = lambda: {"ready": True}
        self.body = {"operation_id": uuid.uuid4().hex, "project_name": "Display",
                     "source_repository": "https://github.com/example/sample", "source_minecraft": "1.20.1",
                     "target_minecraft": "1.21.1", "max_tokens": 10000, "max_seconds": 300,
                     "model_config": load_model_config()}

    def test_legacy_schema_upgrade_preserves_rows_and_reconnects_frozen_message(self):
        root = self.base / "original"
        root.mkdir()
        instance = "desktop-" + "1" * 32
        db = sqlite3.connect(root / "desktop.sqlite3")
        with db:
            db.execute("CREATE TABLE instances(id TEXT PRIMARY KEY, project_name TEXT NOT NULL, created REAL NOT NULL, launch_error TEXT, supervisor TEXT)")
            db.execute("INSERT INTO instances VALUES (?, 'old', 1, NULL, NULL)", (instance,))
            db.execute("CREATE TABLE messages(id TEXT PRIMARY KEY, instance TEXT NOT NULL, content TEXT NOT NULL, created REAL NOT NULL, state TEXT NOT NULL, task_id TEXT, reply TEXT, error TEXT)")
            db.execute("INSERT INTO messages VALUES ('message', ?, 'hello', 1, 'running', NULL, NULL, NULL)", (instance,))
        db.close()
        state = DesktopState(root)
        self.assertEqual(state.get(instance)["phase"], "ready")
        self.assertIsNone(state.claim_message("message", {"unverified": True}))
        state.reconnect_message("message", "original-request", {"message": "original"})
        recovered = DesktopState(root).claim_message("message", {"changed": True})
        self.assertEqual(recovered["request_id"], "original-request")
        self.assertEqual(json.loads(recovered["payload_json"]), {"message": "original"})

    def test_f06_unknown_response_replay_conflict_and_invalid_request(self):
        for changes in ({"operation_id": ""}, {"operation_id": None}, {"max_seconds": -1}):
            with self.assertRaises(ValueError):
                self.app.create_run({**self.body, **changes})
        with self.app.state.transaction() as db:
            for table in ("instances", "create_operations", "workspace_reservations"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        first = self.app.create_run(self.body)
        self.assertEqual(self.app.create_run(self.body), first)
        with self.assertRaises(ValueError):
            self.app.create_run({**self.body, "project_name": "Changed"})
        self.app.supervisor.launch.assert_called_once()

    def test_f11_restart_reconstructs_missing_marker_and_resumes_same_instance(self):
        with patch.object(self.app.state, "register", side_effect=OSError("lost marker")), self.assertRaises(OSError):
            self.app.create_run(self.body)
        with self.app.state.transaction() as db:
            item = db.execute("SELECT * FROM instances").fetchone()
        self.assertEqual(item["phase"], "submitting")
        self.assertEqual(json.loads(item["marker_json"])["id"], item["id"])
        restart = DesktopApplication(self.app.state.root, supervisor=Mock())
        self.assertEqual(restart.create_run(self.body)["id"], item["id"])
        self.assertTrue((restart.state.run_dir(item["id"]) / "desktop-instance.json").is_file())

    def test_f15_cancel_other_instance_while_host_launch_is_blocked(self):
        first = self.app.create_run(self.body)
        entered, finish = Event(), Event()
        def launch(*args, **kwargs):
            entered.set()
            self.assertTrue(finish.wait(10))
        self.app.supervisor.launch.side_effect = launch
        with ThreadPoolExecutor(2) as pool:
            creating = pool.submit(self.app.create_run, {**self.body, "operation_id": uuid.uuid4().hex})
            try:
                self.assertTrue(entered.wait(5))
                result = pool.submit(self.app.request, "POST", f"/api/runs/{first['id']}/cancel", {"confirmed": True})
                self.assertEqual(result.result(5)["status"], "cancelled")
                self.assertEqual(self.app.state.get(first["id"])["desired_state"], "stopped")
            finally:
                finish.set()
            creating.result()

    def fixture(self, direct=False):
        path = self.base / "workspace" if direct else None
        if path:
            path.mkdir()
        return fixtures.DesktopWatchdogConcurrencyAuditTests._make_desktop_instance(self, str(self.base), local_ws=path)

    def test_f05_concurrent_claim_and_process_restart_reuse_frozen_input(self):
        store, instance, root, header = self.fixture()
        message = store.enqueue_message(instance, "hello")
        snap = read_run_snapshot_readonly(root, instance)
        entered, finish = Event(), Event()
        def ask(*args, **kwargs):
            entered.set()
            self.assertTrue(finish.wait(5))
            raise SystemExit("driver interrupted")
        app = Mock(ask=Mock(side_effect=ask))
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(process_queued_desktop_chat, app, header, snap)
            try:
                self.assertTrue(entered.wait(5))
                self.assertFalse(process_queued_desktop_chat(app, header, snap))
            finally:
                finish.set()
            with self.assertRaises(SystemExit):
                first.result()
        self.assertEqual(app.ask.call_count, 1)
        app.ask.side_effect = None
        app.ask.return_value = SimpleNamespace(output_text="answer")
        self.assertTrue(process_queued_desktop_chat(app, header, {**snap, "revision": 999}))
        self.assertEqual(*app.ask.call_args_list)
        self.assertEqual(app.ask.call_args.kwargs["request_id"], "desktop-chat:" + message["id"])

    def test_f05_sdk_reply_lost_before_desktop_commit_charges_parent_once(self):
        from dispatcher_sdk.agents import AgentApp, ApplicationSpec, RuntimeResult
        from dispatcher_sdk.adapters import CallableAgentAdapter
        from modport.sdk_compat import sdk_state_dir

        store, instance, root, header = self.fixture()
        store.enqueue_message(instance, "explain status")
        snap = read_run_snapshot_readonly(root, instance)
        spec = ApplicationSpec({"supervisor": {"runtime": {"name": "callable"}}})
        adapter = CallableAgentAdapter(lambda req, port: RuntimeResult(output="done", session_id=req.session_id))
        with AgentApp(spec, state_dir=sdk_state_dir(root), adapters={"callable": adapter}, start_triggers=False) as app:
            with patch.object(DesktopState, "complete_message", side_effect=SystemExit), self.assertRaises(SystemExit):
                process_queued_desktop_chat(app, header, snap)
            self.assertTrue(process_queued_desktop_chat(app, header, snap))
            invocations = app.list_invocations(run_id=instance)
            self.assertEqual(len(invocations), 1)
            self.assertEqual(app.budget.snapshot("run:" + instance)["used"]["agent_calls"], 1)

    def test_f12_late_callback_cannot_replace_cancelled_message(self):
        store, instance, root, header = self.fixture()
        store.enqueue_message(instance, "message")
        def ask(*args, **kwargs):
            store.settle_terminal_messages(instance, task_ids=set(), task_scan_complete=True, terminal_state="cancelled")
            return SimpleNamespace(output_text="late answer")
        self.assertFalse(process_queued_desktop_chat(Mock(ask=ask), header, read_run_snapshot_readonly(root, instance)))
        with store.transaction() as db:
            row = db.execute("SELECT state,reply,error FROM messages").fetchone()
        self.assertEqual((row["state"], row["reply"]), ("failed", None))
        self.assertTrue(row["error"])

    def test_f07_release_rechecks_epoch_and_reopen_requires_workspace(self):
        store, instance, root, header = self.fixture(direct=True)
        eng = open_modport_workflow_engine(root, enable_dbos=False)
        self.addCleanup(eng.close)
        eng.store.update_run_status(instance, "failed")
        read = lifecycle.read_driver_observation_readonly
        observations = 0
        def interleave(*args, **kwargs):
            nonlocal observations
            obs = read(*args, **kwargs)
            observations += 1
            if observations == 1:
                lifecycle.reopen_run(root, instance, reason="explicit")
            return obs
        with patch.object(desktop_state, "read_driver_observation_readonly", side_effect=interleave):
            self.assertFalse(store.release_workspace_if_quiescent(instance, root, watchdog_terminal=True))
        store.release_workspace(instance)
        with self.assertRaisesRegex(ValueError, "重叠"):
            store.reserve_workspace("desktop-" + "9"*32, self.base / "workspace")
        eng.store.update_run_status(instance, "failed")
        self.assertTrue(store.release_workspace_if_quiescent(instance, root, watchdog_terminal=True))
        store.reserve_workspace("desktop-" + "9"*32, self.base / "workspace")
        with self.assertRaisesRegex(ValueError, "重叠"):
            lifecycle.reopen_run(root, instance, reason="manual")
        self.assertEqual(eng.store.get_run(instance)["status"], "failed")

    def test_f14_old_terminal_cannot_overwrite_or_stop_new_generation(self):
        store, instance, root, header = self.fixture()
        eng = open_modport_workflow_engine(root, enable_dbos=False)
        self.addCleanup(eng.close)
        eng.store.update_run_status(instance, "failed")
        stale = read_run_snapshot_readonly(root, instance)
        lifecycle.reopen_run(root, instance, reason="explicit")
        current = read_run_snapshot_readonly(root, instance)
        publish_snapshot(json.loads((root / "run.json").read_text()), current, force=True)
        with patch("modport.desktop_driver.PersistentSupervisor.disable_terminal_driver_unit") as disable:
            _publish_worker_terminal(store, header, stale)
        disable.assert_not_called()
        self.assertEqual(store.status(instance)["sdk_revision"], current["revision"])
        self.assertEqual(store.status(instance)["sdk_state"], "running")

    def test_f17_persisted_breaker_precedes_initial_launch_and_seen_dead(self):
        store, instance, root, _ = self.fixture()
        for tracker, legacy in (({"crashes": 4}, 0), ({}, 4)):
            atomic_json(root / "desktop-watchdog-state.json", {"instance": instance, "execution_run_id": instance,
                "zero_progress_crashes": legacy, "crash_tracker": {**tracker, "progress_key": [], "seen_dead": ["1:old"]}})
            launch = Mock()
            watchdog = DesktopWatchdog(store, instance, respawn_driver=launch)
            self.assertEqual(watchdog.step()["reason"], "zero_progress_crash_circuit_breaker")
            launch.assert_not_called()

    def test_explicit_reopen_resets_tripped_crash_breaker(self):
        store, instance, root, _ = self.fixture()
        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            eng.store.update_run_status(instance, "failed")
        finally:
            eng.close()
        atomic_json(root / "desktop-watchdog-state.json", {
            "instance": instance,
            "execution_run_id": instance,
            "zero_progress_crashes": 4,
            "crash_tracker": {"crashes": 4, "progress_key": [], "seen_dead": ["1:old"]},
            "state": "terminal",
            "reason": "zero_progress_crash_circuit_breaker",
        })
        lifecycle.reopen_run(root, instance, reason="operator reopen")
        reopened = json.loads((root / "desktop-watchdog-state.json").read_text(encoding="utf-8"))
        self.assertEqual(0, reopened["zero_progress_crashes"])
        self.assertEqual({}, reopened["crash_tracker"])
        launch = Mock(return_value={"kind": "worker_subprocess", "pid": 4321})
        watchdog = DesktopWatchdog(store, instance, respawn_driver=launch)
        out = watchdog.step()
        self.assertNotEqual("zero_progress_crash_circuit_breaker", out.get("reason"))
        saved = json.loads((root / "desktop-watchdog-state.json").read_text(encoding="utf-8"))
        self.assertEqual(0, saved["zero_progress_crashes"])
        self.assertEqual(0, saved["crash_tracker"]["crashes"])
        self.assertEqual([], saved["crash_tracker"]["seen_dead"])

    def test_unlimited_budget_submit_recover_reopen_and_desktop_chat(self):
        import os
        from modport import Budget, MigrationOperations, MigrationRequest

        store = DesktopState(self.base / "unlimited-store")
        inst_id = "desktop-" + "2" * 32
        root = store.run_dir(inst_id)
        ops = MigrationOperations(handlers=fixtures._handlers_map(), isolation_mode="thread")
        req = MigrationRequest(
            "example",
            "https://example.invalid/mod.git",
            "1.20.1",
            "1.21.1",
            source_revision="a" * 40,
            budget=Budget(max_seconds=300, max_tokens=1000, max_agent_assignments=2),
        )
        with patch.dict(os.environ, {"MODPORT_UNLIMITED_BUDGET": "1"}, clear=False):
            run = ops.submit(req, run_dir=root, run_id=inst_id)
        header = json.loads((root / "run.json").read_text(encoding="utf-8"))
        self.assertIsNone(header["deadline_epoch"])
        self.assertIsNone(header["request"]["budget"]["max_seconds"])
        self.assertIsNone(header["request"]["budget"]["max_tokens"])
        self.assertIsNone(header["request"]["budget"]["max_agent_assignments"])

        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            snap = eng.budget.snapshot(f"run:{run.run_id}")
            self.assertIsNone(snap["limits"]["deadline"])
            self.assertIsNone(snap["limits"]["tokens"])
            self.assertIsNone(snap["limits"]["agent_calls"])
            eng.store.update_run_status(run.run_id, "failed")
        finally:
            eng.close()

        reopened = ops.reopen(root, run.run_id, reason="reopen unlimited")
        self.assertEqual(reopened.snapshot["state"], "running")
        self.assertIsNone(json.loads((root / "run.json").read_text(encoding="utf-8"))["deadline_epoch"])

        rec = ops.watchdog_recover(root, run.run_id)
        self.assertNotEqual(rec.get("reason"), "original_budget_exhausted")

        # Desktop chat remains dispatchable when deadline_epoch is None.
        with store.transaction() as db:
            db.execute(
                "INSERT INTO instances(id, project_name, created, phase, desired_state, marker_json, supervisor) VALUES (?, 'Unlimited', 1.0, 'ready', 'running', '{}', '{}')",
                (inst_id,),
            )
        store.enqueue_message(inst_id, "status?")
        chat_header = {**header, "run_dir": str(root)}
        fake_agent_app = Mock()
        fake_agent_app.ask.return_value = "req-1"
        with patch("modport.desktop_supervisor.managed_state", return_value=store), \
             patch("modport.desktop_supervisor.managed_instance_id", return_value=inst_id):
            dispatched = process_queued_desktop_chat(fake_agent_app, chat_header, {"state": "running", "application_state": {}, "tasks": {}})
        self.assertTrue(dispatched)
        fake_agent_app.ask.assert_called_once()

    def test_desktop_rework_endpoint_and_watchdog_epoch_reload(self):
        from dispatcher_sdk.workflows import Decision
        from dispatcher_sdk.workflows.convergence import apply_unified_decision

        store, instance, root, header = self.fixture()
        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            eng.store.register_or_invalidate_ticket(
                run_id=instance, ticket_id="root/coder[a]", scope_path="root",
                role="coder", instance_key="a", kind="stage", reworkable=True,
                owner_loop_key=None, input_digest="d1", input_lineage=[], payload={},
            )
            eng.store.settle_ticket(
                run_id=instance, ticket_id="root/coder[a]", rev=1, role="coder",
                instance_key="a", input_digest="d1", input_lineage=[], data={"unit": "a"},
                artifacts={}, git_commit=None, session_id=None, invocation_id="inv1",
            )
            apply_unified_decision(
                eng.store,
                run_id=instance,
                decision_key="sup:park",
                source_kind="supervisor",
                reviewer_ticket_id="supervisor:root/coder[a]",
                decision=Decision.escalate(
                    reason="repair stalled",
                    report={"ticket_id": "root/coder[a]", "reason": "needs manual retry"},
                ),
                allowed_target_ids=["root/coder[a]"],
            )
        finally:
            eng.close()

        atomic_json(root / "desktop-watchdog-state.json", {
            "instance": instance,
            "execution_run_id": instance,
            "pid": 999999,
            "birth": "dead:1",
            "reopen_epoch": 0,
            "zero_progress_crashes": 3,
            "crash_tracker": {"crashes": 3, "progress_key": [], "seen_dead": ["999999:dead:1"], "cooldown_until": 9999999999.0},
            "state": "running",
            "reason": "open_coordination_wait",
        })
        launch = Mock(return_value={"kind": "worker_subprocess", "pid": 4321})
        watchdog = DesktopWatchdog(store, instance, respawn_driver=launch)
        parked_step = watchdog.step()
        self.assertEqual("open_coordination_wait", parked_step["reason"])
        launch.assert_not_called()

        sup = Mock()
        sup.check.return_value = (True, "ok")
        sup.launch.return_value = {"driver_state": "running"}
        app = DesktopApplication(store.root, supervisor=sup)
        status = app.request("GET", f"/api/runs/{instance}")
        self.assertTrue(status["unblock_action"]["can_unblock"])
        self.assertEqual(["coder[a]"], status["unblock_action"]["recommended_displays"])

        with patch("modport.platform_runtime.process_identity_state", return_value=False):
            reworked = app.request("POST", f"/api/runs/{instance}/rework", {"instructions": "retry unit a"})
        self.assertEqual("running", reworked["status"])
        sup.launch.assert_called_once()

        eng2 = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            coder = eng2.store.get_ticket(instance, "root/coder[a]")
            self.assertEqual("pending", coder["state"])
            self.assertIn("retry unit a", coder["rework_feedback"]["instructions"])
        finally:
            eng2.close()

        # Simulate an already-running live watchdog process polling after reopen.
        dead_hist = {"pid": 999999, "birth": "dead:1", "status": "stopped", "timestamp": 1.0}
        with patch("modport.desktop_driver.read_driver_observation_readonly", return_value={
            "run_id": instance, "status": "running", "revision": 5, "reopen_epoch": 1,
            "lease_held": False, "open_waits": [], "driver_history": dead_hist,
        }), patch("modport.desktop_driver.process_identity_state", return_value=False):
            resumed_step = watchdog.step()
        self.assertEqual("dead_driver_restarted", resumed_step["reason"])
        self.assertEqual(0, resumed_step["zero_progress_crashes"])
        launch.assert_called_once_with(instance)

    def test_async_create_run_streams_stage0_bootstrap_and_reconciles_orphaned_submitting(self):
        import time
        from modport.operations import MigrationOperations

        entered_submit, release_submit = Event(), Event()
        real_ops = MigrationOperations()
        real_submit = real_ops.submit

        def gated_submit(request, **kwargs):
            cb = kwargs.get("progress_callback")
            if callable(cb):
                cb("git_store", "正在初始化 Dispatcher SDK 内部 Git 裸仓库 (git init --bare repo.git) 与状态库…", "running")
            entered_submit.set()
            self.assertTrue(release_submit.wait(10))
            return real_submit(request, **kwargs)

        self.app.operations = Mock(wraps=real_ops)
        self.app.operations.submit.side_effect = gated_submit

        async_body = {**self.body, "operation_id": uuid.uuid4().hex, "async_submit": True}
        created = self.app.create_run(async_body)
        instance_id = created["id"]
        self.assertIn(created["status"], {"preparing", "submitting"})

        self.assertTrue(entered_submit.wait(5))
        mid_status = self.app.state.status(instance_id)
        self.assertEqual(mid_status["status"], "submitting")
        self.assertEqual(mid_status["request"]["source_minecraft"], "1.20.1")
        self.assertTrue(mid_status["bootstrap"]["active"])
        log_texts = [entry["text"] for entry in mid_status["bootstrap"]["logs"]]
        self.assertTrue(any("git init --bare repo.git" in txt for txt in log_texts))

        release_submit.set()
        deadline = time.time() + 10.0
        while time.time() < deadline:
            if self.app.state.get(instance_id)["phase"] == "ready":
                break
            time.sleep(0.05)
        self.assertEqual(self.app.state.get(instance_id)["phase"], "ready")
        self.app.supervisor.launch.assert_called_once()

        # Verify startup reconciliation abandons unlocked orphaned submitting instance without run.json
        orphan_id = "desktop-" + "e" * 32
        orphan_op = uuid.uuid4().hex
        ws_dir = self.base / "orphan-ws"
        ws_dir.mkdir()
        self.app.state.begin_creation(
            orphan_op,
            "{}",
            orphan_id,
            "Orphaned",
            {"notice": None, "request": self.body, "path": str(ws_dir), "workspace_mode": "direct", "branch": None},
            ws_dir,
        )
        self.app.state.set_phase(orphan_id, "submitting")
        reconciled = self.app.reconcile_incomplete_creations()
        self.assertIn(orphan_id, reconciled["abandoned"])
        self.assertEqual(self.app.state.get(orphan_id)["phase"], "abandoned")
        orphan_status = self.app.state.status(orphan_id)
        self.assertFalse(orphan_status["bootstrap"]["active"])
        self.assertIn("未完成", orphan_status["error"])
        with self.app.state.transaction() as db:
            res_cnt = db.execute("SELECT COUNT(*) FROM workspace_reservations WHERE instance=?", (orphan_id,)).fetchone()[0]
        self.assertEqual(res_cnt, 0)

    def test_post_delivery_ondemand_supervisor_chat_threads_and_rework(self):
        import time

        store, instance, root, header = self.fixture()
        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            eng.store.register_or_invalidate_ticket(
                run_id=instance, ticket_id="root/coder[__integrate__]", scope_path="root",
                role="coder", instance_key="__integrate__", kind="stage", reworkable=True,
                owner_loop_key="root/dev_loop", input_digest="d1", input_lineage=[], payload={},
            )
            eng.store.settle_ticket(
                run_id=instance, ticket_id="root/coder[__integrate__]", rev=1, role="coder",
                instance_key="__integrate__", input_digest="d1", input_lineage=[], data={"unit": "__integrate__"},
                artifacts={}, git_commit=None, session_id=None, invocation_id="inv-coder",
            )
            eng.store.register_or_invalidate_ticket(
                run_id=instance, ticket_id="root/delivery", scope_path="root",
                role="delivery", instance_key=None, kind="step", reworkable=False,
                owner_loop_key=None, input_digest="d2", input_lineage=[["root/coder[__integrate__]", 1]], payload={},
            )
            eng.store.settle_ticket(
                run_id=instance, ticket_id="root/delivery", rev=1, role="delivery",
                instance_key=None, input_digest="d2", input_lineage=[["root/coder[__integrate__]", 1]],
                data={"status": "passed"}, artifacts={}, git_commit=None, session_id=None, invocation_id="inv-deliv",
            )
            eng.store.update_run_status(instance, "succeeded", result={"status": "passed"})
        finally:
            eng.close()

        # Publish succeeded snapshot at generation 1, then simulate expired original build deadline for post-delivery chat
        snap_ok = read_run_snapshot_readonly(root, instance)
        self.assertTrue(publish_snapshot(header, snap_ok, force=True))
        expired_header = {**header, "deadline_epoch": time.time() - 3600.0}
        atomic_json(root / "run.json", expired_header)

        # Thread 1 turn 1 on a succeeded run with expired original deadline
        msg1 = store.enqueue_message(instance, "打开 GUI 时按钮重叠了", thread_id="t-gui-bug")
        self.assertEqual("t-gui-bug", msg1["thread_id"])
        row1 = store.get_message(msg1["id"])
        self.assertEqual("on_demand", row1["dispatch_mode"])

        # Settling a succeeded snapshot must NOT fail an in-flight on_demand message
        store.settle_messages(snap_ok, instance_id=instance)
        self.assertEqual("queued", store.get_message(msg1["id"])["state"])

        captured_calls = []

        def fake_ask(role, payload, **kwargs):
            captured_calls.append((role, payload, kwargs))
            return SimpleNamespace(output_text=f"reply-for-{payload['thread_id']}-{len(captured_calls)}")

        fake_app = Mock(ask=Mock(side_effect=fake_ask))
        self.assertTrue(process_ondemand_desktop_chat(store, instance, message_id=msg1["id"], agent_app=fake_app))
        self.assertEqual("t-gui-bug", captured_calls[0][1]["thread_id"])
        self.assertNotIn("thread_history", captured_calls[0][1])
        self.assertIn("delivery", captured_calls[0][1]["evidence"])
        # Expired original build deadline detached parent budget while preserving root_run_id
        self.assertIsNone(captured_calls[0][2]["parent_budget_scope_id"])
        self.assertFalse(captured_calls[0][2]["charge_parent_call"])
        self.assertEqual(instance, captured_calls[0][2]["root_run_id"])

        # Thread 1 turn 2 receives thread_history from Thread 1 only
        msg2 = store.enqueue_message(instance, "能给出具体修改类吗？", thread_id="t-gui-bug")
        self.assertTrue(process_ondemand_desktop_chat(store, instance, message_id=msg2["id"], agent_app=fake_app))
        self.assertEqual(1, len(captured_calls[1][1]["thread_history"]))
        self.assertEqual("打开 GUI 时按钮重叠了", captured_calls[1][1]["thread_history"][0]["user"])

        # Thread 2 starts fresh with ZERO thread_history from Thread 1
        msg3 = store.enqueue_message(instance, "联机服务端配方不同步", thread_id="t-net-sync")
        self.assertTrue(process_ondemand_desktop_chat(store, instance, message_id=msg3["id"], agent_app=fake_app))
        self.assertEqual("t-net-sync", captured_calls[2][1]["thread_id"])
        self.assertNotIn("thread_history", captured_calls[2][1])

        all_msgs = store.messages(instance)
        self.assertEqual(6, len(all_msgs))
        self.assertEqual({"t-gui-bug", "t-net-sync"}, {m["thread_id"] for m in all_msgs})

        # Restore active deadline for post-delivery rework test on succeeded run
        atomic_json(root / "run.json", {**header, "deadline_epoch": time.time() + 3600.0})
        sup = Mock()
        sup.check.return_value = (True, "ok")
        sup.launch.return_value = {"driver_state": "running"}
        app = DesktopApplication(store.root, supervisor=sup)

        status_before = app.request("GET", f"/api/runs/{instance}")
        self.assertTrue(status_before["unblock_action"]["can_unblock"])
        self.assertEqual("post_delivery_rework", status_before["unblock_action"]["block_kind"])
        self.assertEqual(["coder[__integrate__]"], status_before["unblock_action"]["recommended_displays"])

        # resume_only is rejected on a succeeded run
        with self.assertRaisesRegex(ValueError, "至少一个返工目标"):
            app.request("POST", f"/api/runs/{instance}/rework", {"resume_only": True})

        # Post-delivery rework reopens succeeded run via reset_stage + Decision.rework and updates monotonic projection
        with patch("modport.platform_runtime.process_identity_state", return_value=False):
            reworked = app.request(
                "POST",
                f"/api/runs/{instance}/rework",
                {"instructions": "修复 GUI 按钮坐标与高分屏缩放"},
            )
        self.assertEqual("running", reworked["status"])
        sup.launch.assert_called_once()

        eng2 = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            self.assertEqual("running", eng2.store.get_run(instance)["status"])
            self.assertEqual(1, eng2.store.get_reopen_epoch(instance))
            coder = eng2.store.get_ticket(instance, "root/coder[__integrate__]")
            delivery = eng2.store.get_ticket(instance, "root/delivery")
            self.assertEqual("pending", coder["state"])
            self.assertIn("修复 GUI 按钮坐标", coder["rework_feedback"]["instructions"])
            self.assertEqual("invalidated", delivery["state"])
        finally:
            eng2.close()

        # Cancelled run still rejects enqueue_message and fails queued on_demand messages
        lifecycle.cancel_run(root, instance, reason="user_cancelled")
        with self.assertRaisesRegex(ValueError, "已结束"):
            store.enqueue_message(instance, "after cancel", thread_id="t-after-cancel")
