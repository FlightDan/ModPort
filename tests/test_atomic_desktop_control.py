"""Exercise the durable desktop protocols with concurrent callers and restart boundaries."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
import json
import os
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

        # Cancelled run still allows on-demand Supervisor chat while detaching parent budget
        lifecycle.cancel_run(root, instance, reason="user_cancelled")
        snap_cancelled = read_run_snapshot_readonly(root, instance)
        self.assertTrue(publish_snapshot(header, snap_cancelled, force=True))
        msg_cancelled = store.enqueue_message(instance, "after cancel", thread_id="t-after-cancel")
        self.assertEqual("t-after-cancel", msg_cancelled["thread_id"])
        self.assertEqual("on_demand", store.get_message(msg_cancelled["id"])["dispatch_mode"])
        store.settle_messages(snap_cancelled, instance_id=instance)
        self.assertEqual("queued", store.get_message(msg_cancelled["id"])["state"])
        self.assertTrue(
            process_ondemand_desktop_chat(store, instance, message_id=msg_cancelled["id"], agent_app=fake_app)
        )
        self.assertIsNone(captured_calls[-1][2]["parent_budget_scope_id"])
        self.assertFalse(captured_calls[-1][2]["charge_parent_call"])
        self.assertEqual(instance, captured_calls[-1][2]["root_run_id"])

        # Abandoned pre-run.json instance remains closed to Supervisor chat
        abandoned_id = "desktop-" + "e" * 32
        with store.transaction() as db:
            db.execute(
                "INSERT INTO instances(id, project_name, created, phase) VALUES (?, ?, ?, 'abandoned')",
                (abandoned_id, "broken-init", time.time()),
            )
        with self.assertRaisesRegex(ValueError, "已结束"):
            store.enqueue_message(abandoned_id, "after abandon", thread_id="t-abandoned")

    def test_chat_thread_fallback_and_llm_summary_titles(self) -> None:
        from modport.desktop_state import derive_fallback_thread_title
        from modport.desktop_supervisor import clean_generated_thread_title, summarize_chat_thread_title

        store, instance, root, header = self.fixture()
        self.assertEqual(
            "Mixin 注入报错怎么处理",
            derive_fallback_thread_title("[Node: coder[main]]\n请问一下 Mixin 注入报错怎么处理？谢谢"),
        )
        self.assertEqual(
            "修复 Mixin 目标签名",
            clean_generated_thread_title('标题："修复 Mixin 目标签名。"'),
        )

        msg = store.enqueue_message(
            instance,
            "[Node: coder[__integrate__]]\n帮我排查一下配方注册冲突导致启动崩溃的问题？",
            thread_id="t-summary",
        )
        threads_initial = store.chat_threads(instance)
        self.assertEqual(1, len(threads_initial))
        self.assertEqual("t-summary", threads_initial[0]["thread_id"])
        self.assertEqual("fallback", threads_initial[0]["title_source"])
        self.assertEqual("配方注册冲突导致启动崩溃的问题", threads_initial[0]["title"])
        self.assertEqual(threads_initial, store.status(instance)["chat_threads"])
        recent_entry = next(r for r in store.recent() if r["id"] == instance)
        self.assertEqual(threads_initial, recent_entry["chat_threads"])

        # Complete first turn so title summarization has user + assistant content
        claim = store.claim_message(msg["id"], {"kind": "desktop_chat"})
        self.assertIsNotNone(claim)
        self.assertTrue(
            store.complete_message(
                msg["id"],
                "原因是 RecipeSerializer 注册表键重复，需要移除旧命名空间注册。",
                task_id=f"desktop.chat.{msg['id']}",
                claim_id=claim["claim_id"],
            )
        )

        # Summary failure keeps fallback title intact
        self.assertIsNone(
            summarize_chat_thread_title(
                store,
                instance,
                "t-summary",
                header=header,
                llm_invoker=Mock(side_effect=RuntimeError("network down")),
            )
        )
        self.assertEqual("fallback", store.chat_threads(instance)[0]["title_source"])

        # Successful summary persists LLM title and avoids re-invocation
        llm_invoker = Mock(return_value="「配方注册冲突排查」")
        title = summarize_chat_thread_title(
            store,
            instance,
            "t-summary",
            header=header,
            llm_invoker=llm_invoker,
        )
        self.assertEqual("配方注册冲突排查", title)
        self.assertEqual(1, llm_invoker.call_count)
        threads_after = store.chat_threads(instance)
        self.assertEqual("llm", threads_after[0]["title_source"])
        self.assertEqual("配方注册冲突排查", threads_after[0]["title"])
        self.assertEqual(
            "配方注册冲突排查",
            summarize_chat_thread_title(
                store,
                instance,
                "t-summary",
                header=header,
                llm_invoker=llm_invoker,
            ),
        )
        self.assertEqual(1, llm_invoker.call_count)

    def test_user_cancelled_run_exposes_all_active_nodes_and_supports_inplace_resume_and_targeted_node_rework(self) -> None:
        import time

        store, instance, root, header = self.fixture()
        atomic_json(root / "run.json", {**header, "deadline_epoch": time.time() + 3600.0})

        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            eng.store.register_or_invalidate_ticket(
                run_id=instance, ticket_id="root/source", scope_path="root", role="source",
                instance_key=None, kind="step", reworkable=False, owner_loop_key=None,
                input_digest="d-src", input_lineage=[], payload={},
            )
            eng.store.settle_ticket(
                run_id=instance, ticket_id="root/source", rev=1, role="source",
                instance_key=None, input_digest="d-src", input_lineage=[],
                data={"mod_id": "demo"}, artifacts={}, git_commit=None, session_id=None, invocation_id=None,
            )
            eng.store.register_or_invalidate_ticket(
                run_id=instance, ticket_id="root/environment", scope_path="root", role="environment",
                instance_key=None, kind="step", reworkable=False, owner_loop_key=None,
                input_digest="d-env", input_lineage=[["root/source", 1]], payload={},
            )
            eng.store.settle_ticket(
                run_id=instance, ticket_id="root/environment", rev=1, role="environment",
                instance_key=None, input_digest="d-env", input_lineage=[["root/source", 1]],
                data={"java_version": 21}, artifacts={}, git_commit=None, session_id=None, invocation_id=None,
            )
            eng.store.register_or_invalidate_ticket(
                run_id=instance, ticket_id="root/codemod_prepare", scope_path="root", role="codemod_prepare",
                instance_key=None, kind="step", reworkable=False, owner_loop_key=None,
                input_digest="d-cm", input_lineage=[["root/environment", 1]], payload={},
            )
            eng.store.claim_ticket_for_execution(instance, "root/codemod_prepare", 1)
            eng.store.register_or_invalidate_ticket(
                run_id=instance, ticket_id="root/probe_prepare", scope_path="root", role="probe_prepare",
                instance_key=None, kind="step", reworkable=False, owner_loop_key=None,
                input_digest="d-pp", input_lineage=[["root/environment", 1]], payload={},
            )
            eng.store.claim_ticket_for_execution(instance, "root/probe_prepare", 1)
            eng.store.register_or_invalidate_ticket(
                run_id=instance, ticket_id="root/coder[u1]", scope_path="root", role="coder",
                instance_key="u1", kind="role", reworkable=True, owner_loop_key=None,
                input_digest="d-c1", input_lineage=[["root/codemod_prepare", 1]], payload={},
            )
            eng.store.register_or_invalidate_ticket(
                run_id=instance, ticket_id="root/coder[u2]", scope_path="root", role="coder",
                instance_key="u2", kind="role", reworkable=True, owner_loop_key=None,
                input_digest="d-c2", input_lineage=[["root/codemod_prepare", 1]], payload={},
            )
            eng.store.set_ticket_state(instance, "root/coder[u2]", "invalidated")
        finally:
            eng.close()

        # Simulate user stop/cancel including watchdog suppression and desktop-status.json projection
        lifecycle.cancel_run(root, instance, reason="user_cancelled")
        store.update_supervisor_atomic(
            instance,
            lambda cur, _lc: {**cur, "watchdog": {"state": "suppressed", "reason": "user_cancelled"}},
        )
        publish_snapshot(header, read_run_snapshot_readonly(root, instance), force=True)

        sup = Mock()
        sup.check.return_value = (True, "ok")
        sup.launch.return_value = {"driver_state": "running"}
        app = DesktopApplication(store.root, supervisor=sup)

        status_cancelled = app.request("GET", f"/api/runs/{instance}")
        self.assertEqual("cancelled", status_cancelled["status"])
        ua = status_cancelled["unblock_action"]
        self.assertTrue(ua["can_unblock"])
        self.assertEqual("user_cancelled", ua["block_kind"])
        self.assertIsNone(ua["recommended_instructions"])
        self.assertEqual([], ua["recommended_targets"])
        avail_ids = [t["ticket_id"] for t in ua["available_targets"]]
        self.assertIn("root/source", avail_ids)
        self.assertIn("root/environment", avail_ids)
        self.assertIn("root/codemod_prepare", avail_ids)
        self.assertIn("root/probe_prepare", avail_ids)
        self.assertIn("root/coder[u1]", avail_ids)
        self.assertNotIn("root/coder[u2]", avail_ids)

        # 1. In-place resume from user_cancelled restores running state without resetting settled stages
        with patch("modport.platform_runtime.process_identity_state", return_value=False):
            resumed = app.request("POST", f"/api/runs/{instance}/rework", {"resume_only": True})
        self.assertEqual("running", resumed["status"])
        sup.launch.assert_called_once()
        ctrl = json.loads((root / "desktop-watchdog-control.json").read_text(encoding="utf-8"))
        self.assertFalse(ctrl["suppressed"])
        raw_sup = store.get(instance).get("supervisor")
        sup_doc = json.loads(raw_sup) if isinstance(raw_sup, str) and raw_sup else (raw_sup or {})
        self.assertNotEqual("suppressed", (sup_doc.get("watchdog") or {}).get("state"))

        eng2 = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            self.assertEqual("running", eng2.store.get_run(instance)["status"])
            self.assertEqual("settled", eng2.store.get_ticket(instance, "root/source")["state"])
            self.assertEqual("settled", eng2.store.get_ticket(instance, "root/environment")["state"])
            self.assertEqual("pending", eng2.store.get_ticket(instance, "root/codemod_prepare")["state"])
            self.assertEqual("pending", eng2.store.get_ticket(instance, "root/probe_prepare")["state"])
        finally:
            eng2.close()

        # 2. Targeted non-reworkable stage reset from a cancelled state also clears sibling parallel cancelled tickets
        eng3 = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            eng3.store.claim_ticket_for_execution(instance, "root/codemod_prepare", eng3.store.get_ticket(instance, "root/codemod_prepare")["current_rev"])
            eng3.store.claim_ticket_for_execution(instance, "root/probe_prepare", eng3.store.get_ticket(instance, "root/probe_prepare")["current_rev"])
        finally:
            eng3.close()
        lifecycle.cancel_run(root, instance, reason="user_cancelled")
        publish_snapshot(header, read_run_snapshot_readonly(root, instance), force=True)

        with patch("modport.platform_runtime.process_identity_state", return_value=False):
            reset_res = app.request(
                "POST",
                f"/api/runs/{instance}/rework",
                {"target_ticket_ids": ["root/codemod_prepare"], "instructions": "re-run codemod"},
            )
        self.assertEqual("running", reset_res["status"])
        eng4 = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            self.assertEqual("settled", eng4.store.get_ticket(instance, "root/source")["state"])
            self.assertEqual("settled", eng4.store.get_ticket(instance, "root/environment")["state"])
            self.assertEqual("pending", eng4.store.get_ticket(instance, "root/codemod_prepare")["state"])
            self.assertEqual("pending", eng4.store.get_ticket(instance, "root/probe_prepare")["state"])
            self.assertEqual("invalidated", eng4.store.get_ticket(instance, "root/coder[u1]")["state"])
        finally:
            eng4.close()

        # 3. Superseded runs remain blocked from reopen
        atomic_json(
            root / "desktop-watchdog-control.json",
            {"instance": instance, "suppressed": True, "reason": "superseded_by_repair", "at": time.time()},
        )
        rec_sup = lifecycle.inspect_rework_recommendation_readonly(root, instance)
        self.assertFalse(rec_sup["can_unblock"])
        self.assertEqual("superseded", rec_sup["disabled_reason"])
        with self.assertRaisesRegex(ValueError, "superseded"):
            app.request("POST", f"/api/runs/{instance}/rework", {"resume_only": True})

    def test_rework_synchronizes_saved_model_settings_prunes_removed_providers_and_isolates_supervisor_crash(self) -> None:
        import time
        from modport.desktop_driver import _read_saved_host_environment, save_host_environment
        from modport.opencode_provider import managed_provider_config
        from modport.operations import header_matches_sdk_input

        store, instance, root, header = self.fixture()
        atomic_json(root / "run.json", {**header, "deadline_epoch": time.time() + 3600.0})

        # Seed initial host-runtime with legacy bailian + custom provider keys before settings change
        save_host_environment(
            store,
            instance,
            {
                "BAILIAN_API_KEY": "sk-old-bailian",
                "MODPORT_PROVIDER_KEY_6C6567616379": "sk-old-legacy",
                "MODPORT_SKILL_STORE": str(store.root / "migration-skills"),
            },
        )

        # Simulate FarmersDelight: root/source failed with [WinError 3] (recorded in supervision_started trace),
        # then invoke_supervisor crashed with an unconfigured bailian provider exception.
        win_err_msg = (
            "[WinError 3] 系统找不到指定的路径: "
            "'C:\\\\Users\\\\Administrator\\\\.modport\\\\instances\\\\"
            f"{instance}\\\\.modport\\\\sdk\\\\.sdk\\\\workspaces\\\\123456789abc-12345678\\\\"
            "src\\\\generated\\\\resources\\\\data\\\\farmersdelight\\\\advancements\\\\recipes\\\\cooking\\\\mushroom_rice.json'"
        )
        sup_crash_msg = "WorkflowExecutionError: provider 'bailian' is not configured for model bailian/deepseek-v4-flash-0731"
        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            eng.store.register_or_invalidate_ticket(
                run_id=instance, ticket_id="root/source", scope_path="root", role="source",
                instance_key=None, kind="step", reworkable=False, owner_loop_key=None,
                input_digest="d-src", input_lineage=[], payload={},
            )
            eng.store.claim_ticket_for_execution(instance, "root/source", 1)
            orig_err = {"type": "FileNotFoundError", "message": win_err_msg}
            eng.store.record_trace(instance, "supervision_started", ticket_id="root/source", rev=1, payload=orig_err)
            # Simulate historical DB where ticket/run error_json only carried sup_crash_msg without original_error
            eng.store.set_ticket_state(
                instance, "root/source", "failed",
                error={"type": "WorkflowExecutionError", "message": sup_crash_msg, "ticket_id": "root/source"},
            )
            eng.store.update_run_status(
                instance, "failed",
                error={"type": "WorkflowExecutionError", "message": sup_crash_msg, "ticket_id": "root/source"},
            )
        finally:
            eng.close()

        publish_snapshot(read_json_doc := json.loads((root / "run.json").read_text(encoding="utf-8")), read_run_snapshot_readonly(root, instance), force=True)

        sup = Mock()
        sup.check.return_value = (True, "ok")
        sup.launch.return_value = {"driver_state": "running"}
        app = DesktopApplication(store.root, supervisor=sup)

        # 1. Verify raw invoke_supervisor crash NEVER leaks into recommended_instructions, while root [WinError 3] is surfaced
        failed_view = app.request("GET", f"/api/runs/{instance}")
        self.assertEqual("failed", failed_view["status"])
        self.assertIsNone(failed_view["unblock_action"]["recommended_instructions"])
        self.assertIn(sup_crash_msg, failed_view["unblock_action"]["block_reason"])
        prep_items = failed_view["stages"]["preparation"]["items"]
        source_item = next(i for i in prep_items if i["stage_id"] == "source")
        self.assertIn("[WinError 3]", source_item["detail"])
        self.assertIn("Supervisor Fault", source_item["detail"])

        # 2. Operator removes bailian in Settings, configures only openai/gpt-5.4, and saves /api/model-settings
        openai_policy = {
            "default": {"model": "openai/gpt-5.4", "reasoning_effort": "high"},
            "roles": {
                "planner": {"model": "openai/gpt-5.4", "reasoning_effort": "high"},
                "coder": {"model": "openai/gpt-5.4", "reasoning_effort": "high"},
                "supervisor": {"model": "openai/gpt-5.4", "reasoning_effort": "high"},
                "contract_review": {"model": "openai/gpt-5.4", "reasoning_effort": "high"},
                "summary": {"model": "openai/gpt-5.4", "reasoning_effort": "medium"},
                "subagent": {"model": "openai/gpt-5.4", "reasoning_effort": "medium"},
            },
            "stages": {},
        }
        app.request(
            "POST",
            "/api/model-settings",
            {
                "providers": [
                    {
                        "id": "openai",
                        "name": "OpenAI",
                        "api_type": "openai",
                        "base_url": "https://api.openai.com/v1",
                        "api_key": "sk-fresh-openai",
                        "models": [
                            {
                                "id": "gpt-5.4",
                                "context_window": 272000,
                                "max_output_tokens": 65536,
                                "reasoning_efforts": ["medium", "high"],
                                "off_peak_pricing": False,
                            }
                        ],
                    }
                ],
                "model_config": openai_policy,
            },
        )

        # 3. Rework via live watchdog_respawn path must STILL refresh host-runtime AND synchronize run.json + state.sqlite3
        atomic_json(
            root / "desktop-watchdog-state.json",
            {
                "instance": instance,
                "execution_run_id": instance,
                "pid": 424242,
                "birth": "alive:1",
                "state": "running",
                "at": time.time(),
            },
        )
        with patch.dict("os.environ", {}, clear=False):
            import os
            old_bailian = os.environ.pop("BAILIAN_API_KEY", None)
            try:
                with patch("modport.platform_runtime.process_identity_state", return_value=True), \
                        patch("modport.platform_runtime.driver_namespace_match", return_value=True):
                    reworked = app.request(
                        "POST",
                        f"/api/runs/{instance}/rework",
                        {"target_ticket_ids": ["root/source"], "instructions": "retry source checkout after long-path fix"},
                    )
            finally:
                if old_bailian is not None:
                    os.environ["BAILIAN_API_KEY"] = old_bailian

        self.assertEqual("running", reworked["status"])
        sup.launch.assert_called_once()  # A live watchdog without a worker needs a fallback launch.

        # All 6 configuration authorities must agree on openai/gpt-5.4 with bailian removed
        updated_header = json.loads((root / "run.json").read_text(encoding="utf-8"))
        projected_policy = json.loads((root / "artifacts" / "model-policy.json").read_text(encoding="utf-8"))
        sql_cfg = lifecycle.read_sql_run_config_readonly(root, instance)
        snap_after = read_run_snapshot_readonly(root, instance)

        self.assertEqual("openai/gpt-5.4", updated_header["model_policy"]["default"]["model"])
        self.assertEqual("openai/gpt-5.4", updated_header["model_policy"]["roles"]["supervisor"]["model"])
        self.assertEqual(updated_header["model_policy"], projected_policy)
        self.assertEqual(updated_header["model_policy"], sql_cfg["model_policy"])
        self.assertTrue(
            header_matches_sdk_input(snap_after.get("input"), updated_header, generation=int(snap_after.get("generation", 0) or 0))
        )

        saved_host_env = _read_saved_host_environment(store, instance)
        self.assertEqual("sk-fresh-openai", saved_host_env.get("OPENAI_API_KEY"))
        self.assertNotIn("BAILIAN_API_KEY", saved_host_env)
        self.assertNotIn("MODPORT_PROVIDER_KEY_6C6567616379", saved_host_env)
        catalog = managed_provider_config(env=saved_host_env)
        self.assertEqual(["openai"], list(catalog.keys()))

    def test_farmers_delight_deep_paths_and_windows_long_path_normalization(self) -> None:
        from modport import platform_files as pf
        from modport.analysis_stages import detect_source_preparation
        from modport.codemod import FORGE_1_20_1, VersionIdentity, apply_codemod, loader_transition_rules, plan_codemod
        from modport.handlers import _copy_clean_checkout
        from modport.manifest_alignment import extract_tree_manifest

        neoforge_1_21_1 = VersionIdentity("1.21.1", "neoforge", "21.1.77")

        checkout = self.base / "fd-checkout"
        ws = self.base / ("instances/desktop-" + "b" * 32 + "/.modport/sdk/.sdk/workspaces/abcdef012345-89abcdef")
        deep_rel = (
            "src/generated/resources/data/farmersdelight/advancements/recipes/"
            "farmersdelight.cooking/mushroom_rice_from_red_mushroom_and_brown_mushroom_in_cooking_pot.json"
        )
        src_recipe = checkout / deep_rel
        src_recipe.parent.mkdir(parents=True, exist_ok=True)
        src_recipe.write_text('{"type": "minecraft:crafting_shapeless"}\n', encoding="utf-8")
        (checkout / "gradle.properties").write_text("minecraft_version=1.20.1\nforge_version=47.3.0\n", encoding="utf-8")
        (checkout / "build.gradle").write_text(
            "java.toolchain.languageVersion = JavaLanguageVersion.of(17)\n",
            encoding="utf-8",
        )
        (checkout / "src/main/resources/META-INF").mkdir(parents=True, exist_ok=True)
        (checkout / "src/main/resources/META-INF/mods.toml").write_text(
            'modLoader="javafml"\nloaderVersion="[47,)"\nlicense="MIT"\n[[mods]]\nmodId="farmersdelight"\nversion="1.2.4"\n',
            encoding="utf-8",
        )

        _copy_clean_checkout(checkout, ws)
        copied_recipe = ws / deep_rel
        self.assertGreater(len(str(copied_recipe)), 260)
        self.assertTrue(copied_recipe.is_file())

        manifest = extract_tree_manifest(ws, fallback_mod_id="farmersdelight")
        self.assertIn("farmersdelight", manifest["declared_mod_ids"])
        prep = detect_source_preparation(ws, {"source_loader": "forge", "source_minecraft": "1.20.1"})
        self.assertEqual("17", prep["source_java"])

        rules = loader_transition_rules(FORGE_1_20_1, neoforge_1_21_1, workspace=ws, mode="transform")
        plan = plan_codemod(ws, source_identity=FORGE_1_20_1, target_identity=neoforge_1_21_1, rules=rules)
        res = apply_codemod(ws, plan)
        self.assertGreaterEqual(res.applied_changes, 1)
        singular_rel = deep_rel.replace("/advancements/", "/advancement/")
        self.assertTrue((ws / singular_rel).is_file())
        pf.win_rmtree(ws)
        self.assertFalse(ws.exists())

        with patch.object(pf.os, "name", "nt"), patch.object(pf.os.path, "abspath", side_effect=lambda p: str(p).replace("/", "\\")):
            sample = r"C:\Users\Administrator\.modport\instances\desktop-" + ("c" * 32) + r"\src\generated\recipe.json"
            self.assertEqual("\\\\?\\" + sample, pf.win_long_path_str(sample))
            self.assertEqual(sample, str(pf.strip_win_long_path("\\\\?\\" + sample)))
            with self.assertRaises(pf.UnsafePathError):
                pf._absolute(r"\\?\UNC\evil\share\file.txt")
            with self.assertRaises(pf.UnsafePathError):
                pf._absolute(r"\\.\PhysicalDrive0")

    def test_parked_stale_status_reconciled_inplace_resume_and_converge_breaker_round_delta(self) -> None:
        import time

        from dispatcher_sdk.workflows import CircuitBreakerPolicy, CircuitBreakerTrippedError, Decision
        from dispatcher_sdk.workflows.convergence import apply_unified_decision

        # 1) Stale desktop-status.json ("running") reconciled to "waiting" when parked with released lease,
        #    and resume_only reopens root/environment in place while preserving settled root/source.
        store, instance, root, header = self.fixture()
        atomic_json(root / "run.json", {**header, "deadline_epoch": time.time() + 3600.0})

        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            eng.store.register_or_invalidate_ticket(
                run_id=instance, ticket_id="root/source", scope_path="root", role="source",
                instance_key=None, kind="step", reworkable=False, owner_loop_key=None,
                input_digest="d-src", input_lineage=[], payload={},
            )
            eng.store.settle_ticket(
                run_id=instance, ticket_id="root/source", rev=1, role="source",
                instance_key=None, input_digest="d-src", input_lineage=[],
                data={"mod_id": "inmis"}, artifacts={}, git_commit=None, session_id=None, invocation_id=None,
            )
            eng.store.register_or_invalidate_ticket(
                run_id=instance, ticket_id="root/environment", scope_path="root", role="environment",
                instance_key=None, kind="step", reworkable=False, owner_loop_key=None,
                input_digest="d-env", input_lineage=[["root/source", 1]], payload={},
            )
            eng.store.set_ticket_state(
                instance, "root/environment", "parked",
                error={"type": "RuntimeError", "message": "environment blocked"},
                expected_rev=1,
            )
            eng.store.update_run_status(
                instance, "parked_action_required",
                parked_report={"ticket_id": "root/environment", "reason": "environment blocked"},
            )
        finally:
            eng.close()

        atomic_json(
            root / "desktop-status.json",
            {
                "id": instance,
                "execution_run_id": instance,
                "project_name": header["request"]["mod_id"],
                "status": "running",
                "sdk_state": "running",
                "generation": 1,
                "sdk_revision": 1,
                "elapsed_seconds": 30,
                "budget": {"max_seconds": 3600, "max_tokens": None},
                "stages": {
                    "preparation": {"label": "Preparation", "state": "waiting", "items": []},
                    "implementation": {"label": "Implementation", "state": "pending", "items": []},
                    "testing": {"label": "Testing", "state": "pending", "items": []},
                },
                "observed_at": time.time(),
                "workflow_version": header["definition"]["workflow_version"],
            },
        )

        sup = Mock()
        sup.check.return_value = (True, "ok")
        sup.launch.return_value = {"driver_state": "running"}
        app = DesktopApplication(store.root, supervisor=sup)

        status_before = app.request("GET", f"/api/runs/{instance}")
        self.assertEqual("waiting", status_before["status"])
        self.assertTrue(status_before["unblock_action"]["can_unblock"])
        self.assertEqual("parked_escalated", status_before["unblock_action"]["block_kind"])

        with patch("modport.platform_runtime.process_identity_state", return_value=False):
            resumed = app.request("POST", f"/api/runs/{instance}/rework", {"resume_only": True})
        self.assertEqual("running", resumed["status"])
        sup.launch.assert_called_once()

        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            self.assertEqual("running", eng.store.get_run(instance)["status"])
            src_ticket = eng.store.get_ticket(instance, "root/source")
            env_ticket = eng.store.get_ticket(instance, "root/environment")
            self.assertEqual("settled", src_ticket["state"])
            self.assertEqual(1, src_ticket["settled_rev"])
            self.assertEqual("pending", env_ticket["state"])
            self.assertEqual(2, env_ticket["current_rev"])
        finally:
            eng.close()

        # 2) resume_only=True on a converge_breaker Run increments tripped loop max_rounds by 1 and reactivates it.
        base2 = self.base / "breaker-case"
        base2.mkdir()
        store2, inst2, root2, header2 = fixtures.DesktopWatchdogConcurrencyAuditTests._make_desktop_instance(
            self, str(base2), local_ws=None,
        )
        atomic_json(root2 / "run.json", {**header2, "deadline_epoch": time.time() + 3600.0})
        eng2 = open_modport_workflow_engine(root2, enable_dbos=False)
        try:
            eng2.store.register_or_invalidate_ticket(
                run_id=inst2, ticket_id="root/development_convergence/coder[a]",
                scope_path="root/development_convergence", role="coder", instance_key="a",
                kind="role", reworkable=True, owner_loop_key="root/development_convergence",
                input_digest="d1", input_lineage=[], payload={},
            )
            eng2.store.settle_ticket(
                run_id=inst2, ticket_id="root/development_convergence/coder[a]", rev=1,
                role="coder", instance_key="a", input_digest="d1", input_lineage=[],
                data={"unit": "a"}, artifacts={}, git_commit=None, session_id=None, invocation_id="inv1",
            )
            eng2.store.register_or_invalidate_ticket(
                run_id=inst2, ticket_id="root/development_convergence/code_review",
                scope_path="root/development_convergence", role="code_review", instance_key=None,
                kind="decision", reworkable=False, owner_loop_key="root/development_convergence",
                input_digest="d2", input_lineage=[["root/development_convergence/coder[a]", 1]], payload={},
            )
            eng2.store.get_or_create_loop(inst2, "root/development_convergence", max_rounds=1)
            with self.assertRaises(CircuitBreakerTrippedError):
                apply_unified_decision(
                    eng2.store,
                    run_id=inst2,
                    decision_key="review:breaker",
                    source_kind="review",
                    reviewer_ticket_id="root/development_convergence/code_review",
                    decision=Decision.rework(
                        target="root/development_convergence/coder[a]",
                        instructions="fix issue",
                        reason="breaker test",
                    ),
                    allowed_target_ids=["root/development_convergence/coder[a]"],
                    loop_key="root/development_convergence",
                    round_num=1,
                    breaker=CircuitBreakerPolicy(max_rounds=1),
                )
        finally:
            eng2.close()

        rec2 = lifecycle.inspect_rework_recommendation_readonly(root2, inst2)
        self.assertEqual("converge_breaker", rec2["block_kind"])
        res2 = lifecycle.submit_rework_or_unblock(root2, inst2, resume_only=True, reason="resume breaker")
        self.assertEqual("reopen", res2["applied_action"])

        eng2 = open_modport_workflow_engine(root2, enable_dbos=False)
        try:
            loop_row = eng2.store.get_or_create_loop(inst2, "root/development_convergence")
            self.assertEqual("active", loop_row["state"])
            self.assertEqual(2, loop_row["max_rounds"])
        finally:
            eng2.close()

    def test_idle_blocked_time_excluded_and_in_place_budget_extension_works_via_api(self) -> None:
        import time
        from dispatcher_sdk import BudgetSpec
        from dispatcher_sdk.core.errors import BudgetError
        from modport.desktop_state import read_sdk_token_budget_readonly
        from modport.operations import header_matches_sdk_input

        store, instance, root, header = self.fixture()
        now = time.time()

        # 1. Run blocked/failed on environment 5 hours ago (with 4h max_seconds), released after 60s active time:
        #    idle waiting time must NOT exhaust the time budget!
        started_at = now - 18_000.0
        dl_epoch = started_at + 14_400.0
        released_at = started_at + 60.0
        hdr_idle = {**header, "started_at": started_at, "deadline_epoch": dl_epoch}
        hdr_idle["request"] = {
            **hdr_idle["request"],
            "budget": {**hdr_idle["request"]["budget"], "max_seconds": 14_400, "max_tokens": 1_000_000},
        }
        atomic_json(root / "run.json", hdr_idle)
        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            with eng.store.transaction() as conn:
                from sqlalchemy import update
                from dispatcher_sdk.core.db import wf_runs, upsert_row, sdk_kv_meta

                conn.execute(update(wf_runs).where(wf_runs.c.run_id == instance).values(status="parked_action_required"))
                upsert_row(
                    conn,
                    sdk_kv_meta,
                    values={
                        "namespace": "wf_driver_history",
                        "k": instance,
                        "v": json.dumps({
                            "driver_epoch": 1,
                            "reopen_epoch": 0,
                            "owner_id": "drv-1",
                            "pid": 12345,
                            "acquired_at": started_at,
                            "released_at": released_at,
                        }),
                        "updated_at": released_at,
                    },
                    conflict_cols=("namespace", "k"),
                )
            eng.configure_run_budget(
                instance,
                BudgetSpec(seconds=14_400.0, agent_calls=None, model_turns=None, tokens=1_000_000),
                now=started_at,
                replace_limits=True,
                deadline=dl_epoch,
            )
        finally:
            eng.close()

        tstate_idle = lifecycle.compute_time_budget_state(root, instance, hdr_idle, now=now)
        self.assertTrue(tstate_idle["paused"])
        self.assertFalse(tstate_idle["exhausted"])
        self.assertAlmostEqual(tstate_idle["remaining_seconds"], 14_340.0, delta=1.0)
        self.assertAlmostEqual(tstate_idle["active_elapsed_seconds"], 60.0, delta=1.0)

        rec_idle = lifecycle.inspect_rework_recommendation_readonly(root, instance)
        self.assertTrue(rec_idle["can_unblock"])
        self.assertFalse(rec_idle["time_exhausted"])

        # 2. Genuine time + token overrun exhaustion blocks bare resume (+0), allows in-place extension via API.
        sup = Mock()
        sup.check.return_value = (True, "ok")
        sup.launch.return_value = {"driver_state": "running"}
        app = DesktopApplication(store.root, supervisor=sup)

        base2 = self.base / "budget-ext-case"
        base2.mkdir()
        store2, inst2, root2, hdr2 = fixtures.DesktopWatchdogConcurrencyAuditTests._make_desktop_instance(
            self, str(base2), local_ws=None,
        )
        app2 = DesktopApplication(store2.root, supervisor=sup)
        expired_dl = now - 300.0
        atomic_json(root2 / "run.json", {**hdr2, "started_at": now - 4000.0, "deadline_epoch": expired_dl})
        atomic_json(
            root2 / "desktop-watchdog-state.json",
            {
                "instance": inst2,
                "execution_run_id": inst2,
                "pid": os.getpid(),
                "birth": "alive:stale",
                "state": "terminal",
                "reason": "original_budget_exhausted",
                "at": now - 10.0,
            },
        )
        eng2 = open_modport_workflow_engine(root2, enable_dbos=False)
        try:
            eng2.store.put_effect(inst2, "modport_run_config:000000", {"generation": 1, "deadline_epoch": expired_dl})
            eng2.configure_run_budget(
                inst2,
                BudgetSpec(seconds=60.0, agent_calls=1, model_turns=None, tokens=1000),
                now=now - 4000.0,
                replace_limits=True,
                deadline=expired_dl,
            )
            with self.assertRaises(BudgetError):
                eng2.budget.charge(
                    f"run:{inst2}",
                    agent_calls=1,
                    tokens=1200,
                    record_actual_on_exceed=True,
                    now=now - 5.0,
                )
            eng2.store.update_run_status(
                inst2,
                "failed",
                error={"type": "BudgetError", "code": "budget_tokens_exhausted", "message": "tokens exhausted"},
            )
        finally:
            eng2.close()

        rec_ex = lifecycle.inspect_rework_recommendation_readonly(root2, inst2)
        self.assertFalse(rec_ex["can_unblock"])
        self.assertTrue(rec_ex["can_extend_budget"])
        self.assertTrue(rec_ex["time_exhausted"])
        self.assertTrue(rec_ex["token_exhausted"])
        self.assertEqual("budget_exhausted", rec_ex["block_kind"])

        # Bare resume without extending budget MUST still raise ValueError.
        with self.assertRaises(ValueError):
            app2.request("POST", f"/api/runs/{inst2}/rework", {"resume_only": True})

        # Extending with +7200s and +5000 tokens succeeds in place, keeping overrun headroom (1200 + 5000 = 6200).
        resp = app2.request(
            "POST",
            f"/api/runs/{inst2}/rework",
            {
                "resume_only": True,
                "additional_seconds": 7200,
                "additional_tokens": 5000,
                "additional_agent_assignments": 4,
            },
        )
        self.assertEqual("queued", resp["status"])
        self.assertEqual(7200, round(resp["budget"]["remaining_seconds"], -1))
        self.assertEqual(6200, resp["budget"]["max_tokens"])
        self.assertFalse(resp["budget"]["time_exhausted"])
        self.assertFalse(resp["budget"]["token_exhausted"])

        tok_after = read_sdk_token_budget_readonly(root2, inst2)
        self.assertEqual(1200, tok_after["used_tokens"])
        self.assertEqual(6200, tok_after["max_tokens"])
        self.assertEqual(5, tok_after["max_calls"])
        self.assertFalse(tok_after["exhausted"])

        # Terminal watchdog pid/birth must have been cleared on reopen so supervisor launches cleanly.
        wd_after = json.loads((root2 / "desktop-watchdog-state.json").read_text(encoding="utf-8"))
        self.assertIsNone(wd_after.get("pid"))
        self.assertIsNone(wd_after.get("birth"))
        sup.launch.assert_called()

        # Updated header must remain authenticated against frozen SDK request envelope.
        hdr_after = json.loads((root2 / "run.json").read_text(encoding="utf-8"))
        snap_after = read_run_snapshot_readonly(root2, inst2)
        self.assertTrue(
            header_matches_sdk_input(
                snap_after.get("input"), hdr_after, generation=int(snap_after.get("generation", 0) or 0)
            )
        )

        # Switching to unlimited clears deadline and token caps cleanly.
        eng2 = open_modport_workflow_engine(root2, enable_dbos=False)
        try:
            eng2.store.update_run_status(inst2, "failed", error={"type": "BudgetError", "code": "budget_seconds_exhausted", "message": "time up"})
        finally:
            eng2.close()
        resp_unlim = app2.request(
            "POST",
            f"/api/runs/{inst2}/rework",
            {"resume_only": True, "unlimited_budget": True},
        )
        self.assertTrue(resp_unlim["budget"]["unlimited_budget"])
        self.assertIsNone(resp_unlim["budget"]["max_seconds"])
        self.assertIsNone(resp_unlim["budget"]["max_tokens"])
        self.assertFalse(resp_unlim["budget"]["time_exhausted"])
        self.assertFalse(resp_unlim["budget"]["token_exhausted"])
        self.assertFalse(read_sdk_token_budget_readonly(root2, inst2)["exhausted"])
