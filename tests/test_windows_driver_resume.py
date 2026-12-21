import json
import socket
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from modport import desktop_driver as drivers, lifecycle, desktop_state
from modport.models import Budget, MigrationRequest
from modport.operations import MigrationOperations
from modport.sdk_workflows import open_modport_workflow_engine
from modport.web_data import ProgressStore


class WindowsResumeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = desktop_state.DesktopState(Path(temp.name) / "desktop")
        self.run = "desktop-" + "e" * 32
        self.root = self.state.run_dir(self.run)
        MigrationOperations().submit(
            MigrationRequest("sample", "https://example.invalid/demo.git", "1.20.1", "1.21.1",
                             budget=Budget(max_seconds=3600)), run_dir=self.root, run_id=self.run)
        self.state.register(self.run, "Sample")
        drivers.save_host_environment(self.state, self.run, {})
        self.hist = dict(pid=1234, host=socket.gethostname(), start_ticks=None, boot_id=None,
                         acquired_at=1, released_at=3, driver_epoch=1)

    def test_released_legacy_driver_restarts(self):
        launch = Mock()
        now = time.time() + 120
        wd = drivers.DesktopWatchdog(self.state, self.run, clock=lambda: now, respawn_driver=launch)
        obs = lifecycle.read_driver_observation_readonly(self.root, self.run)
        obs.update(driver_history=self.hist, driver_epoch=1, driver_owner=None)
        with patch.object(drivers, "read_driver_observation_readonly", return_value=obs):
            self.assertEqual(wd.step()["reason"], "dead_driver_restarted")
            self.assertEqual(wd.step()["reason"], "driver_restart_already_requested")
        launch.assert_called_once_with(self.run)

    def test_ticks_and_legacy_identity(self):
        wd = drivers.DesktopWatchdog(self.state, self.run)
        for ticks in (12345, "windows:12345"):
            h = dict(self.hist, pid_namespace="windows-native", start_ticks=ticks)
            self.assertEqual(drivers._driver_marker_from_history(self.run, self.run, h)["birth"], "windows:12345")
        obs = dict(driver_history=dict(self.hist, released_at=None), driver_owner="old", driver_epoch=1)
        with patch.object(drivers.platform_runtime, "process_birth", return_value=None):
            self.assertEqual(wd._driver_identity(obs)[0], "dead")
            obs["driver_history"]["host"] = "foreign"
            self.assertEqual(wd._driver_identity(obs)[0], "unknown")
            self.assertEqual(wd._driver_identity(dict(obs, lease_held=True))[0], "alive")

    def test_watchdog_without_worker_is_not_success(self):
        sup = Mock()
        sup.check.return_value = (True, "available")
        wd = dict(instance=self.run, execution_run_id=self.run, state="running", pid=12, birth="old")
        (self.root / "desktop-watchdog-state.json").write_text(json.dumps(wd))
        with patch("modport.platform_runtime.process_identity_state", return_value=True):
            result = lifecycle.ensure_run_driver_active(self.root, self.run, supervisor=sup, startup_timeout=0)
        sup.launch.assert_called_once()
        self.assertFalse(result["driver_launched"])
        obs = dict(driver_epoch=1, reopen_epoch=3)
        with patch.object(lifecycle, "read_driver_observation_readonly", return_value=dict(obs, driver_epoch=2)):
            self.assertTrue(lifecycle._await_worker(self.root, self.run, obs, 0))
            self.assertFalse(lifecycle._await_worker(self.root, self.run, dict(obs, reopen_epoch=2), 0))

    def test_queued_and_stalled(self):
        eng = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            eng.store.register_or_invalidate_ticket(
                run_id=self.run, ticket_id="root/environment", scope_path="root", role="environment",
                instance_key=None, kind="step", reworkable=False, owner_loop_key=None,
                input_digest="fixture", input_lineage=[], payload={})
        finally:
            eng.close()
        header = json.loads((self.root / "run.json").read_text())
        from modport.native_projection import read_run_snapshot_readonly
        desktop_state.publish_snapshot(header, read_run_snapshot_readonly(self.root, self.run), force=True)
        view = self.state.status(self.run)
        self.assertEqual(view["graph"][0]["state"], "queued")
        self.assertEqual(view["stages"]["preparation"]["items"][0]["state"], "queued")
        self.assertFalse(view["driver_health"]["stalled_without_worker"])
        with patch("time.time", return_value=time.time()+60):
            view = self.state.status(self.run)
            web = ProgressStore._with_driver_health(dict(state="running", run_id=self.run), self.root)
        for obj in (view, web):
            self.assertEqual(obj.get("status", obj.get("state")), "interrupted")
            self.assertTrue(obj["driver_health"]["stalled_without_worker"])
            self.assertEqual(obj["unblock_action"]["block_kind"], "driver_interrupted")
            self.assertTrue(obj["unblock_action"]["can_unblock"])
