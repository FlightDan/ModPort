"""Crash and interleaving regressions against the normal ModPort control entry points."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modport import lifecycle
from modport.continuation import continue_from_planner
from modport.native_projection import read_run_snapshot_readonly
from modport.operations import MigrationOperations
from modport.runner import DriverLease, DriverLeaseBusyError
from modport.sdk_compat import open_sdk_state_readonly
from modport.sdk_workflows import open_modport_workflow_engine
from tests.test_concurrency_and_state_machine_audit import _skill_request


class AtomicRunControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "run"
        self.ops = MigrationOperations()
        self.ops.submit(_skill_request(), run_dir=self.root, run_id="r")
        self.engine = open_modport_workflow_engine(self.root, enable_dbos=False)
        self.addCleanup(self.engine.close)
        self.store = self.engine.store

    def research(self):
        self.store.register_or_invalidate_ticket(
            run_id="r", ticket_id="root/architect", scope_path="root", role="architect",
            instance_key=None, kind="role", reworkable=True, owner_loop_key=None, input_digest="input",
            input_lineage=[], payload={"args": [], "kwargs": {}})
        self.store.set_ticket_state("r", "root/architect", "running")

    def gate(self):
        return self.store.get_wait("r", "research_cancelled:root/architect")

    def recover(self):
        return lifecycle.recover_run(self.root, "r", cancel_interrupted_research=True)

    def test_f01_watchdog_rechecks_after_manual_reopen_and_wait(self):
        self.store.update_run_status("r", "failed")
        old = lifecycle.read_driver_observation_readonly(self.root, "r")
        lifecycle.reopen_run(self.root, "r", reason="manual")
        self.store.open_wait("r", "approval")
        with patch.object(lifecycle, "read_driver_observation_readonly", return_value=old):
            self.assertEqual(lifecycle.watchdog_recover(self.root, "r")["status"], "blocked")
        self.assertEqual(self.store.get_reopen_epoch("r"), 1)
        self.assertEqual(self.store.get_wait("r", "approval")["state"], "open")

    def test_operator_stage_reopen_preserves_other_waits_and_full_reopen_releases_them(self):
        for role in ("code_review", "target_verify"):
            tid = "root/" + role
            self.store.register_or_invalidate_ticket(
                run_id="r", ticket_id=tid, scope_path="root", role=role, instance_key=None, kind="role",
                reworkable=True, owner_loop_key=None, input_digest=role, input_lineage=[], payload={},
            )
            self.store.open_wait("r", role)
            self.store.set_ticket_state("r", tid, "waiting", error={"wait_key": role})
        self.store.open_wait("r", "external")
        self.store.update_run_status("r", "waiting")
        lifecycle.reopen_run(self.root, "r", start_stage="code_review", reason="refresh reviewer")
        self.assertEqual({"target_verify", "external"}, {w["wait_key"] for w in self.store.list_open_waits("r")})
        self.assertEqual("waiting", self.store.get_ticket("r", "root/target_verify")["state"])
        lifecycle.reopen_run(self.root, "r", reason="operator unlock")
        self.assertEqual([], self.store.list_open_waits("r"))
        self.assertEqual("pending", self.store.get_ticket("r", "root/target_verify")["state"])

    def test_f02_replay_repairs_files_without_advancing_epoch(self):
        self.store.update_run_status("r", "failed")
        args = dict(operation_id="control-request", reason="explicit", isolate_test_runtime=True)
        with patch.object(lifecycle, "_save_run_header", side_effect=OSError("projection fault")):
            with self.assertRaisesRegex(OSError, "projection fault"):
                lifecycle.reopen_run(self.root, "r", **args)
        self.assertEqual(self.store.get_reopen_epoch("r"), 1)
        self.assertTrue(self.store.get_effect("r", "reopen-op:control-request")[0])
        replay = lifecycle.reopen_run(self.root, "r", **args)
        self.assertEqual(replay["request"], self.store.get_run("r")["request"])
        self.assertEqual(self.store.get_reopen_epoch("r"), 1)
        cfg = self.store.get_effect("r", "modport_run_config:000001")[1]
        header = json.loads((self.root / "run.json").read_text())
        self.assertEqual({k: header[k] for k in cfg}, cfg)
        with self.assertRaisesRegex(ValueError, "different"):
            lifecycle.reopen_run(self.root, "r", **{**args, "reason": "different"})

    def test_f08_busy_driver_preserves_shortened_deadline_and_header(self):
        header = (self.root / "run.json").read_bytes()
        with DriverLease(self.root, "r"), self.assertRaises(DriverLeaseBusyError):
            continue_from_planner(self.ops, self.root, "r", reason="shorten",
                                  authorized_deadline_epoch=json.loads(header)["deadline_epoch"]-1)
        self.assertEqual((self.root / "run.json").read_bytes(), header)

    def test_f09_failure_before_publication_leaves_retryable_destination(self):
        dest = Path(self.temp.name) / "second"
        dest.mkdir()
        with patch("os.rename", side_effect=OSError("publication fault")), self.assertRaises(OSError):
            self.ops.submit(_skill_request(), run_dir=dest, run_id="second")
        self.assertFalse(dest.exists() and any(dest.iterdir()))
        self.assertEqual(self.ops.submit(_skill_request(), run_dir=dest, run_id="second").run_id, "second")

    def test_f10_recovery_rolls_back_and_repairs_only_recovery_cancellation(self):
        self.research()
        with patch.object(type(self.store), "open_wait", side_effect=OSError("wait fault")), self.assertRaises(OSError):
            self.recover()
        self.assertEqual(self.store.get_ticket("r", "root/architect")["state"], "running")
        self.assertIsNone(self.gate())
        self.store.set_ticket_state("r", "root/architect", "cancelled", expected_rev=1,
                                    error={"type": "InterruptedResearchCancelled", "message": "cancelled on recover"})
        lifecycle.recover_run(self.root, "r")
        self.assertEqual(self.gate()["payload"]["rev"], 1)
        self.engine.cancel_run("r")
        self.recover()
        self.assertFalse(self.store.list_open_waits("r"))

    def import_data(self, gate, summary="verified_existing"):
        return lifecycle.import_research(
            self.root,
            "r",
            ticket_id="root/architect",
            rev=gate["rev"],
            wait_id=gate["wait_id"],
            data={"product_state": "empty_valid", "preparation_status": summary, "changed_paths": []},
            artifacts={
                "background_doc": ("evidence", ".modport/background.md"),
                "env_prepare_doc": ("evidence", ".modport/env-prepare.md"),
                "build_preparation_result": ('{"product_state":"empty_valid"}', ".modport/out/build-preparation-result.json"),
            },
        )

    def test_f03_old_wait_cannot_settle_new_revision(self):
        self.research()
        self.recover()
        old = self.gate()["payload"]
        self.engine.reopen_run("r", reset_stage="architect")
        self.store.set_ticket_state("r", "root/architect", "running")
        self.recover()
        with self.assertRaisesRegex(ValueError, "stale"):
            self.import_data(old)
        self.assertNotEqual(self.gate()["payload"]["rev"], old["rev"])
        self.assertEqual(self.gate()["state"], "open")

    def test_f04_release_fault_rolls_back_then_exact_replay_repairs_legacy_gate(self):
        self.research()
        self.recover()
        gate = self.gate()["payload"]
        with patch.object(type(self.engine), "release_wait", side_effect=OSError("gate fault")), self.assertRaises(OSError):
            self.import_data(gate)
        self.assertIsNone(self.store.get_snapshot("r", "root/architect", gate["rev"]))
        receipt = self.import_data(gate)
        self.store.open_wait("r", "research_cancelled:root/architect", payload=gate)
        with self.assertRaisesRegex(ValueError, "conflicting"):
            self.import_data(gate, "changed")
        self.assertEqual(self.gate()["state"], "open")
        self.assertEqual(self.import_data(gate), receipt)
        self.assertEqual(self.import_data(gate), receipt)

    def test_f13_reader_pins_snapshot_before_concurrent_reopen(self):
        self.store.update_run_status("r", "failed")
        def open_with_writer(path):
            conn = open_sdk_state_readonly(path)
            def interleave(sql):
                if sql.startswith("SELECT v FROM sdk_kv_meta"):
                    self.engine.reopen_run("r")
            conn.set_trace_callback(interleave)
            return conn
        with patch("modport.native_projection.open_sdk_state_readonly", side_effect=open_with_writer):
            snap = read_run_snapshot_readonly(self.root, "r")
        self.assertEqual((snap["state"], snap["sdk_reopen_epoch"]), ("failed", 0))
        self.assertEqual(self.store.get_reopen_epoch("r"), 1)
