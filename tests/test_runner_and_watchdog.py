"""Runner, progress monitor, watchdog daemon/service, driver bootstrap, continuation, and worker cleanup tests."""
from __future__ import annotations

# --- Source: test_watchdog_service.py & test_watchdog_process.py (unified single-service supervision) ---
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from modport.desktop_driver import DesktopWatchdog, PersistentSupervisor, supervise_instance
from modport.desktop_state import DesktopState, read_json
from modport.evidence import atomic_json
from modport.lifecycle import read_run_availability
from modport.platform_runtime import pid_namespace, process_birth
from modport.sdk_compat import sdk_state_db_path
from modport.sdk_workflows import open_modport_workflow_engine
from modport.workflow import WORKFLOW_VERSION


class WatchdogServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = DesktopState(Path(self.temporary.name) / 'data with spaces %')
        self.instance = 'desktop-' + 'a' * 32
        self.root = self.store.run_dir(self.instance)
        self.root.mkdir()
        self.store.register(self.instance, 'Watchdog service probe')
        atomic_json(self.root / 'run.json', {'run_id': self.instance})
        self.calls = []
        self._driver_obs = {
            'status': 'running',
            'lease_held': False,
            'driver_epoch': 0,
            'driver_history': None,
        }
        obs_patch = patch(
            'modport.desktop_driver.read_driver_observation_readonly',
            side_effect=lambda *args, **kwargs: dict(self._driver_obs),
        )
        obs_patch.start()
        self.addCleanup(obs_patch.stop)

    def execute(self, argv, **kwargs):
        self.calls.append(argv)
        if argv[0] == 'whoami':
            output = '"HOST\\user","S-1-5-21-123-456-789-1001"\n'
        else:
            output = 'active\n' if 'is-active' in argv else ''
        if 'enable' in argv or '/Run' in argv:
            self.write_watchdog_marker()
            header = read_json(self.root / 'run.json')
            birth = process_birth(os.getpid())
            boot, ticks = (birth.rsplit(':', 1) if ':' in str(birth) else ('', '0'))
            self._driver_obs = {
                'status': 'running',
                'lease_held': True,
                'driver_epoch': 1,
                'driver_history': {
                    'run_id': header['run_id'],
                    'pid': os.getpid(),
                    'birth': birth,
                    'boot_id': boot,
                    'start_ticks': int(ticks) if str(ticks).isdigit() else 0,
                    'pid_namespace': None,
                    'acquired_at': time.time(),
                    'released_at': None,
                },
            }
        return subprocess.CompletedProcess(argv, 0, output, '')

    def write_watchdog_marker(self):
        header = read_json(self.root / 'run.json') if (self.root / 'run.json').exists() else {}
        atomic_json(self.root / 'desktop-watchdog-state.json',
                    {'instance': self.instance, 'execution_run_id': header.get('run_id'),
                     'pid': os.getpid(), 'birth': process_birth(os.getpid()),
                     'state': 'running', 'at': time.time()})

    def enable_watchdog(self):
        header = {'run_id': 'same-frozen-run', 'run_dir': str(self.root),
                  'deadline_epoch': time.time() + 600, 'watchdog_policy': {'enabled': True}}
        atomic_json(self.root / 'run.json', header)
        return header

    def test_driver_only_launch_preserves_suppression_and_refuses_supervised_claim(self):
        header = self.enable_watchdog()
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        for reason in ('authorized_host_bug_upgrade', 'user_stop', 'user_cancel'):
            with self.subTest(reason=reason):
                atomic_json(self.root / 'desktop-watchdog-control.json',
                            {'instance': self.instance, 'suppressed': True, 'reason': reason})
                with self.assertRaisesRegex(RuntimeError, 'watchdog is suppressed: ' + reason):
                    supervisor.launch_driver(self.instance)
                self.assertEqual(self.calls, [])
                self.assertTrue(read_json(self.root / 'desktop-watchdog-control.json')['suppressed'])
                self.assertEqual(read_json(self.root / 'run.json'), header)

    def test_full_launch_restores_maintenance_suppression_and_proves_readiness(self):
        header = self.enable_watchdog()
        atomic_json(self.root / 'desktop-watchdog-control.json',
                    {'instance': self.instance, 'suppressed': True, 'reason': 'authorized_host_bug_upgrade'})
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        result = supervisor.launch(self.instance)
        self.assertTrue(result['supervision_ready'])
        self.assertFalse(read_json(self.root / 'desktop-watchdog-control.json')['suppressed'])
        self.assertEqual(read_json(self.root / 'desktop-watchdog-state.json')['execution_run_id'], header['run_id'])
        self.assertEqual(read_json(self.root / 'run.json'), header)

    def test_disabled_policy_permits_worker_only_but_refuses_full_supervision(self):
        atomic_json(self.root / 'run.json', {'run_id': self.instance, 'watchdog_policy': {'enabled': False}})
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        with self.assertRaisesRegex(RuntimeError, 'policy is disabled'):
            supervisor.launch(self.instance)
        self.assertEqual(self.calls, [])
        res = supervisor.launch_driver(self.instance)
        self.assertFalse(res['supervision_ready'])
        unit_text = (self.store.root / 'supervision' / res['unit']).read_text()
        self.assertIn('RestartPreventExitStatus=78', unit_text)
        self.assertIn('--worker', unit_text)

    def test_linux_installs_single_unified_service_without_leaking_secrets(self):
        self.enable_watchdog()
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        result = supervisor.launch(self.instance, environment={'OPENAI_API_KEY': 'service-test-key'})
        unit_path = self.store.root / 'supervision' / result['unit']
        unit_text = unit_path.read_text()
        self.assertEqual(result['unit'], f'modport-{self.instance}.service')
        self.assertFalse((self.store.root / 'supervision' / f'modport-{self.instance}-watchdog.service').exists())
        self.assertIn('modport.desktop_driver', unit_text)
        self.assertIn('Restart=on-failure', unit_text)
        self.assertIn('KillMode=control-group', unit_text)
        self.assertIn('"-I"', unit_text)
        for unwanted in ('modport.watchdog_process', 'service-test-key', 'RestartPreventExitStatus=78'):
            self.assertNotIn(unwanted, unit_text)
        self.assertEqual(result['watchdog']['state'], 'running')

    def test_full_relaunch_preserves_saved_host_runtime_settings_and_allows_explicit_override(self):
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        custom_storage = str(self.root / 'custom-storage')
        supervisor.launch(
            self.instance,
            environment={'OPENAI_API_KEY': 'initial-service-key', 'MODPORT_STORAGE_ROOT': custom_storage},
        )
        runtime_file = self.store.root / 'host-runtime' / (self.instance + '.json')
        with patch.dict(os.environ, {'PATH': '/usr/bin:/bin', 'HOME': str(self.root)}, clear=True):
            supervisor.launch(self.instance)
        preserved = json.loads(runtime_file.read_text(encoding='utf-8'))
        self.assertEqual('initial-service-key', preserved['OPENAI_API_KEY'])
        self.assertEqual(str(Path(custom_storage).resolve()), preserved['MODPORT_STORAGE_ROOT'])
        self.assertEqual('/usr/bin:/bin', preserved['PATH'])

        supervisor.launch(self.instance, environment={'OPENAI_API_KEY': 'rotated-service-key'})
        rotated = json.loads(runtime_file.read_text(encoding='utf-8'))
        self.assertEqual('rotated-service-key', rotated['OPENAI_API_KEY'])
        self.assertEqual(str(Path(custom_storage).resolve()), rotated['MODPORT_STORAGE_ROOT'])

    def test_service_start_failure_is_visible_in_receipt(self):
        def execute(argv, **kwargs):
            if 'enable' in argv:
                return subprocess.CompletedProcess(argv, 1, '', 'service admission failed')
            return self.execute(argv, **kwargs)
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=execute)
        with self.assertRaisesRegex(RuntimeError, 'service admission failed'):
            supervisor.launch(self.instance)
        record = self.store.get(self.instance)
        receipt = json.loads(record['supervisor'])
        self.assertIn(self.instance, receipt['unit'])
        self.assertEqual(receipt['driver_state'], 'unconfirmed')
        self.assertFalse(receipt['supervision_ready'])
        self.assertIn('service admission failed', record['launch_error'])

    def test_fast_terminal_handshake_uses_sdk_authority_instead_of_stale_projection(self):
        atomic_json(self.root / 'run.json', {'run_id': self.instance})
        marker = self.root / 'desktop-watchdog-state.json'
        atomic_json(marker, {'instance': self.instance, 'execution_run_id': self.instance,
                            'state': 'terminal', 'at': time.time()})
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        with patch.object(self.store, 'status', side_effect=AssertionError('cached projection is not lifecycle authority')), \
                patch('modport.desktop_driver.read_run_availability', return_value=SimpleNamespace(run_state='failed')) as inspect:
            value = supervisor._wait_entry(self.instance, requested_at=time.time() - 1)
        self.assertEqual(value['state'], 'terminal')
        inspect.assert_called_once_with(self.root, self.instance, sample_limit=0, effect_scan_limit=0)

    def test_suppression_precedes_stop_and_persists_control_file(self):
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        supervisor.launch(self.instance)
        self.calls.clear()
        suppressed = supervisor.suppress_watchdog(self.instance, reason='user_cancel')
        self.assertEqual(suppressed['state'], 'suppressed')
        self.assertEqual(read_json(self.root / 'desktop-watchdog-control.json')['reason'], 'user_cancel')
        self.assertEqual(self.calls, [])
        supervisor.stop_driver(self.instance)
        self.assertEqual(
            [next(a for a in ('show', 'stop', 'disable') if a in command) for command in self.calls],
            ['show', 'stop', 'disable'],
        )

    def test_suppression_storage_failure_remains_visible(self):
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        with patch('modport.desktop_driver.atomic_json', side_effect=PermissionError('control write denied')):
            with self.assertRaisesRegex(PermissionError, 'control write denied'):
                supervisor.suppress_watchdog(self.instance, reason='user_cancel')
        self.assertEqual(self.calls, [])

    def test_windows_uses_single_task_and_locale_independent_stop(self):
        supervisor = PersistentSupervisor(self.store, platform_name='Windows', execute=self.execute)
        result = supervisor.launch(self.instance)
        self.assertEqual(result['task'], f'ModPort-{self.instance}')
        self.assertEqual(result['native_acceptance'], 'pending')
        xml = (self.store.root / 'supervision' / (result['task'] + '.xml')).read_text(encoding='utf-16')
        self.assertIn('modport.desktop_driver', xml)
        self.assertIn('IgnoreNew', xml)
        self.assertIn('RestartOnFailure', xml)
        self.calls.clear()
        supervisor.stop(self.instance, reason='user_cancel')
        self.assertIn('/DISABLE', self.calls[0])
        self.assertEqual(self.calls[1][0], 'powershell.exe')
        self.assertIn('GetInstances(0).Count', self.calls[1][-1])
        self.assertIn(result['task'], self.calls[1][-1])

    def test_actual_process_handshake_rejects_marker_after_process_exit(self):
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        source = str(Path(__file__).resolve().parents[1] / 'src')
        marker = self.root / 'desktop-watchdog-state.json'
        code = ('import os,sys,time; sys.path.insert(0,' + repr(source) + '); '
                'from pathlib import Path; from modport.evidence import atomic_json; '
                'from modport.platform_runtime import process_birth; '
                'atomic_json(Path(' + repr(str(marker)) + '), '
                + repr({'instance': self.instance, 'execution_run_id': self.instance, 'state': 'running'})
                + ' | dict(pid=os.getpid(),birth=process_birth(os.getpid()),at=time.time())); '
                'sys.stdin.buffer.read(1)')
        process = subprocess.Popen([sys.executable, '-I', '-c', code], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def cleanup():
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=3)
        self.addCleanup(cleanup)
        value = supervisor._wait_entry(self.instance, requested_at=time.time())
        self.assertEqual(value['pid'], process.pid)
        self.assertEqual(value['birth'], process_birth(process.pid))
        process.communicate(b'x', timeout=3)
        self.assertEqual(process.returncode, 0)
        with patch('modport.desktop_driver.time.monotonic', side_effect=[0, 0, 13]), \
                patch('modport.desktop_driver.time.sleep'):
            with self.assertRaisesRegex(RuntimeError, 'service entry was not observed'):
                supervisor._wait_entry(self.instance, requested_at=time.time())


class WatchdogSDK:
    def __init__(self, run_id):
        self.summary = {'run_id': run_id, 'state': 'running', 'generation': 0}

    def get_run_summary(self, run_id):
        if run_id != self.summary['run_id']:
            raise ValueError('wrong Run')
        return copy.deepcopy(self.summary)


class WatchdogProcessTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = DesktopState(self.temporary.name)
        self.instance = 'desktop-' + 'b' * 32
        self.root = self.store.run_dir(self.instance)
        self.root.mkdir()
        self.header = {'run_id': self.instance, 'run_dir': str(self.root),
                       'deadline_epoch': time.time() + 600, 'started_at': time.time(),
                       'request': {'budget': {'max_seconds': 600, 'max_tokens': 1000}},
                       'definition': {'workflow_version': WORKFLOW_VERSION}}
        atomic_json(self.root / 'run.json', self.header)
        self.store.register(self.instance, 'Unified watchdog')
        self.sdk = WatchdogSDK(self.instance)
        self.supervisor = Mock()
        self.operations = Mock()
        self.health = {'run_id': self.instance, 'run_dir': str(self.root),
                       'pid': 42, 'birth': 'boot:worker', 'pid_namespace': pid_namespace(),
                       'acquired_at': time.time(), 'driver_epoch': 0}
        self.watchdog = DesktopWatchdog(self.store, self.instance, self.sdk,
            operations=self.operations, supervisor=self.supervisor)

    def _obs(self):
        return {
            'status': self.sdk.summary['state'],
            'lease_held': False,
            'driver_epoch': (self.health or {}).get('driver_epoch', 0),
            'driver_history': dict(self.health) if self.health is not None else None,
        }

    def step_with_driver(self, identity):
        with patch('modport.desktop_driver.read_driver_observation_readonly', side_effect=lambda *a, **kw: self._obs()), \
                patch('modport.desktop_driver.process_identity_state', return_value=identity):
            return self.watchdog.step()

    def test_dead_driver_restarts_once_and_persists_last_restart(self):
        result = self.step_with_driver(False)
        self.assertEqual(result['reason'], 'dead_driver_restarted')
        self.supervisor.launch_driver.assert_called_once_with(self.instance)
        again = self.step_with_driver(False)
        self.assertEqual(again['reason'], 'driver_restart_already_requested')
        restored = DesktopWatchdog(self.store, self.instance, self.sdk,
            operations=self.operations, supervisor=self.supervisor)
        self.assertEqual(restored.last_restart, result['last_driver_restart'])

    def test_another_driver_identity_does_not_resolve_failed_launch_diagnostic(self):
        self.supervisor.launch_driver.side_effect = [RuntimeError('driver admission refused'), {}]
        failed = self.step_with_driver(False)
        self.assertEqual(failed['reason'], 'driver_restart_deferred')
        self.health.update(pid=43, birth='boot:another-driver')
        succeeded = self.step_with_driver(False)
        self.assertEqual(succeeded['reason'], 'dead_driver_restarted')
        self.assertEqual(succeeded['driver_restart_retry'], failed['driver_restart_retry'])
        self.assertEqual(succeeded['driver_restart_retry']['status'], 'deferred')
        self.assertEqual(succeeded['last_driver_restart']['pid'], 43)

    def test_launch_retry_rechecks_dead_identity_suppression_and_original_deadline(self):
        current_time = [time.time()]
        self.watchdog.clock = lambda: current_time[0]
        self.supervisor.launch_driver.side_effect = RuntimeError('driver admission refused')
        self.step_with_driver(False)
        current_time[0] += 31
        self.assertEqual(self.step_with_driver(None)['driver_identity'], 'unknown')
        self.supervisor.launch_driver.assert_called_once_with(self.instance)
        self.sdk.summary['state'] = 'failed'
        self.watchdog.header['deadline_epoch'] = current_time[0] - 1
        self.assertEqual(self.step_with_driver(False)['reason'], 'original_budget_exhausted')
        self.supervisor.launch_driver.assert_called_once_with(self.instance)
        atomic_json(self.root / 'desktop-watchdog-control.json',
                    {'instance': self.instance, 'suppressed': True, 'reason': 'user_cancel'})
        self.assertEqual(self.step_with_driver(False)['reason'], 'user_suppressed')

    def test_unknown_and_other_namespace_never_restart(self):
        self.assertEqual(self.step_with_driver(None)['driver_identity'], 'unknown')
        self.health['pid_namespace'] = 'pid:[another]'
        self.assertEqual(self.step_with_driver(False)['driver_identity'], 'unknown')
        self.supervisor.launch_driver.assert_not_called()
        self.operations.watchdog_recover.assert_not_called()

    def test_fresh_launcher_marker_does_not_restart_previous_dead_driver(self):
        from modport.runner import DriverLease

        with DriverLease(self.root, self.instance):
            self.assertEqual(self.step_with_driver(False)['driver_identity'], 'alive')
        self.supervisor.launch_driver.assert_not_called()
        saved = self.health
        self.health = None
        try:
            self.assertEqual(self.step_with_driver(False)['driver_identity'], 'unknown')
        finally:
            self.health = saved
        self.supervisor.launch_driver.assert_not_called()

    def test_terminal_failure_recovery_uses_public_policy_then_authoritative_generation(self):
        self.sdk.summary['state'] = 'failed'
        def recover(root, run_id):
            self.assertEqual((root, run_id), (self.root, self.instance))
            self.sdk.summary.update(state='running', generation=1)
            return {'status': 'reopened', 'run_id': run_id, 'state': 'running', 'generation': 1}
        self.operations.watchdog_recover.side_effect = recover
        result = self.step_with_driver(False)
        self.assertEqual(result['last_driver_restart']['generation'], 1)
        self.supervisor.launch_driver.assert_called_once_with(self.instance)
        self.assertEqual(read_json(self.root / 'run.json'), self.header)

    def test_success_user_cancel_and_budget_exhaustion_never_restart(self):
        for state in ('succeeded', 'cancelled'):
            self.sdk.summary['state'] = state
            self.assertEqual(self.step_with_driver(False)['state'], 'terminal')
        self.sdk.summary['state'] = 'failed'
        self.watchdog.header['deadline_epoch'] = time.time() - 1
        self.assertEqual(self.step_with_driver(False)['reason'], 'original_budget_exhausted')
        self.operations.watchdog_recover.assert_not_called()
        self.supervisor.launch_driver.assert_not_called()

    def test_policy_terminal_or_blocked_does_not_request_driver_restart(self):
        self.sdk.summary['state'] = 'failed'
        for status in ('terminal', 'blocked'):
            self.watchdog.last_recovery_block = None
            self.operations.watchdog_recover.return_value = {'status': status, 'reason': 'concrete recovery diagnosis'}
            result = self.step_with_driver(False)
            self.assertEqual(result['state'], 'terminal' if status == 'terminal' else 'running')
            self.assertEqual(result['reason'], 'concrete recovery diagnosis' if status == 'terminal' else 'recovery_blocked')
        self.supervisor.launch_driver.assert_not_called()

    def test_coordination_wait_diagnosis_remains_observable_with_bounded_rechecks(self):
        self.sdk.summary['state'] = 'failed'
        self.operations.watchdog_recover.return_value = {'status': 'blocked', 'reason': 'effect_owner_recovery_required'}
        result = self.step_with_driver(False)
        self.assertEqual(result['state'], 'running')
        self.assertEqual(result['recovery']['reason'], 'effect_owner_recovery_required')
        self.step_with_driver(False)
        self.operations.watchdog_recover.assert_called_once_with(self.root, self.instance)
        self.supervisor.launch_driver.assert_not_called()

    def test_parked_software_bug_stop_does_not_restart_at_deadline(self):
        self.sdk.summary['sdk_workflow_status'] = 'parked_action_required'
        self.watchdog.header['deadline_epoch'] = time.time() - 1
        result = self.step_with_driver(False)
        self.assertEqual(result['reason'], 'open_coordination_wait')
        self.operations.watchdog_recover.assert_not_called()
        self.supervisor.launch_driver.assert_not_called()

    def test_budget_exhausted_nonterminal_dead_driver_requests_original_settlement(self):
        self.watchdog.header['deadline_epoch'] = time.time() - 1
        result = self.step_with_driver(False)
        self.assertEqual(result['reason'], 'original_budget_settlement_requested')
        self.supervisor.launch_driver.assert_called_once_with(self.instance)
        self.operations.watchdog_recover.assert_not_called()
        self.step_with_driver(False)
        self.supervisor.launch_driver.assert_called_once_with(self.instance)

    def test_concurrent_user_suppression_during_recovery_prevents_restart(self):
        self.sdk.summary['state'] = 'failed'
        def recover(*args):
            self.sdk.summary.update(state='running', generation=1)
            atomic_json(self.root / 'desktop-watchdog-control.json',
                        {'instance': self.instance, 'suppressed': True, 'reason': 'user_cancel'})
            return {'status': 'reopened'}
        self.operations.watchdog_recover.side_effect = recover
        self.assertEqual(self.step_with_driver(False)['reason'], 'user_suppressed')
        self.supervisor.launch_driver.assert_not_called()

    def test_startup_admission_failure_records_raw_error_without_creating_sdk_stores(self):
        with self.assertRaisesRegex(ValueError, r'existing SDK store: \.modport/sdk/state\.sqlite3'):
            supervise_instance(self.store.root, self.instance)
        marker = read_json(self.root / 'desktop-watchdog-state.json')
        self.assertEqual(marker['state'], 'failed')
        self.assertIn('state.sqlite3', marker['error'])
        self.assertIn('state.sqlite3', self.store.get(self.instance)['launch_error'])
        self.assertFalse(sdk_state_db_path(self.root).exists())

    def test_supervise_instance_subprocess_honors_suppression_cleanly(self):
        eng = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            eng.store.create_or_get_run(self.instance, 'modport_migration_workflow', {'run_id': self.instance})
            eng.store.open_wait(self.instance, 'admin_wait', payload={'reason': 'hold'})
        finally:
            eng.close()
        command = PersistentSupervisor(self.store).command(self.instance)
        watcher = subprocess.Popen(command + ['--poll-seconds', '0.03'],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def cleanup(proc):
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=3)
        self.addCleanup(cleanup, watcher)
        marker = self.root / 'desktop-watchdog-state.json'
        until = time.monotonic() + 5
        while time.monotonic() < until:
            if marker.exists() and read_json(marker).get('pid') == watcher.pid:
                break
            if watcher.poll() is not None:
                self.fail('supervisor exited before handshake: ' + watcher.communicate()[1].decode())
            time.sleep(0.02)
        self.assertEqual(read_json(marker)['pid'], watcher.pid)
        atomic_json(self.root / 'desktop-watchdog-control.json',
                    {'instance': self.instance, 'suppressed': True, 'reason': 'user_cancel'})
        _, error = watcher.communicate(timeout=3)
        self.assertEqual(watcher.returncode, 0, error.decode())
        self.assertEqual(read_json(marker)['reason'], 'user_suppressed')

    def test_crash_tracker_backoff_cooldown_and_budget_settlement_guard(self):
        fake_now = [time.time()]
        self.sdk.summary = {'run_id': self.instance, 'state': 'running', 'generation': 0, 'revision': 1, 'business_progress': []}
        self.health['pid'] = 100
        self.health['birth'] = 'boot:100'
        wd = DesktopWatchdog(
            self.store, self.instance, self.sdk,
            operations=self.operations, supervisor=self.supervisor,
            clock=lambda: fake_now[0],
        )

        def step(identity):
            with patch('modport.desktop_driver.read_driver_observation_readonly', side_effect=lambda *a, **kw: self._obs()), \
                    patch('modport.desktop_driver.process_identity_state', return_value=identity):
                return wd.step()

        r1 = step(False)
        self.assertEqual(r1['reason'], 'dead_driver_restarted')
        self.assertEqual(self.supervisor.launch_driver.call_count, 1)

        fake_now[0] += 1.0
        self.health['pid'] = 101
        self.health['birth'] = 'boot:101'
        r2 = step(False)
        self.assertEqual(r2['reason'], 'driver_restart_deferred')
        self.assertEqual(r2['zero_progress_crashes'], 1)
        self.assertEqual(self.supervisor.launch_driver.call_count, 1)
        fake_now[0] += 31.0
        self.assertEqual(step(False)['reason'], 'dead_driver_restarted')
        self.assertEqual(self.supervisor.launch_driver.call_count, 2)

        fake_now[0] += 1.0
        self.health['pid'] = 102
        self.health['birth'] = 'boot:102'
        r3 = step(False)
        self.assertEqual(r3['reason'], 'driver_restart_deferred')
        self.assertEqual(r3['zero_progress_crashes'], 2)
        fake_now[0] += 61.0
        self.assertEqual(step(False)['reason'], 'dead_driver_restarted')
        self.assertEqual(self.supervisor.launch_driver.call_count, 3)

        fake_now[0] += 1.0
        self.health['pid'] = 103
        self.health['birth'] = 'boot:103'
        r4 = step(False)
        self.assertEqual(r4['reason'], 'zero_progress_crash_cooldown')
        self.assertGreaterEqual(r4['cooldown_until'], fake_now[0] + 1799.0)
        self.assertEqual(self.supervisor.launch_driver.call_count, 3)

        self.sdk.summary['generation'] = 2
        self.sdk.summary['revision'] = 5
        fake_now[0] += 1.0
        self.assertEqual(step(False)['reason'], 'zero_progress_crash_cooldown')
        self.assertEqual(self.supervisor.launch_driver.call_count, 3)

        self.sdk.summary['business_progress'] = [['root/source', 1]]
        fake_now[0] += 1.0
        self.health['pid'] = 104
        self.health['birth'] = 'boot:104'
        self.assertEqual(step(False)['reason'], 'dead_driver_restarted')
        self.assertEqual(self.supervisor.launch_driver.call_count, 4)

        expired_hdr = {**self.header, 'deadline_epoch': fake_now[0] - 5.0}
        atomic_json(self.root / 'run.json', expired_hdr)
        atomic_json(self.root / 'desktop-watchdog-state.json', {})
        sup2 = Mock()
        ops2 = Mock()
        wd2 = DesktopWatchdog(
            self.store, self.instance, self.sdk,
            operations=ops2, supervisor=sup2,
            clock=lambda: fake_now[0],
        )
        self.health['pid'] = 200
        self.health['birth'] = 'boot:200'
        with patch('modport.desktop_driver.read_driver_observation_readonly', side_effect=lambda *a, **kw: self._obs()), \
                patch('modport.desktop_driver.process_identity_state', return_value=False):
            first = wd2.step()
        self.assertEqual(first['reason'], 'original_budget_settlement_requested')
        self.assertEqual(sup2.launch_driver.call_count, 1)

        self.health['pid'] = 201
        self.health['birth'] = 'boot:201'
        with patch('modport.desktop_driver.read_driver_observation_readonly', side_effect=lambda *a, **kw: self._obs()), \
                patch('modport.desktop_driver.process_identity_state', return_value=False):
            second = wd2.step()
        self.assertEqual(second['state'], 'terminal')
        self.assertEqual(second['reason'], 'original_budget_exhausted')
        self.assertEqual(sup2.launch_driver.call_count, 1)


# --- Source: test_runner.py ---
import fcntl

import json

import multiprocessing

import os

from pathlib import Path

import signal

import subprocess

import sys

import tempfile

import time

import unittest

from unittest.mock import patch

import warnings

import modport.runner as runner_module

from modport.platform_runtime import pid_namespace, process_alive, process_birth

from modport.runner import (
    DRIVER_LOCK_NAME,
    DriverHealthError,
    DriverLease,
    DriverLeaseBusyError,
    DriverLeaseError,
    hold_driver_lock_nonblocking,
    is_driver_lease_held,
)

def _kill_same_process(pid: int, birth: str | None) -> None:
    if not process_alive(pid, birth):
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass

def _hold_lease(root: str, run_id: str, ready, release) -> None:
    with DriverLease(root, run_id, heartbeat_interval=0.05):
        ready.send(True)
        ready.close()
        release.recv()

def _crash_with_lease(root: str, ready) -> None:
    with DriverLease(root, "crashed", heartbeat_interval=0.05):
        ready.send(True)
        ready.close()
        signal.pause()

class DriverLeaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX flock process semantics")
    def test_same_root_rejects_a_second_process_across_run_ids(self):
        context = multiprocessing.get_context("fork")
        ready_parent, ready_child = context.Pipe()
        release_parent, release_child = context.Pipe()
        process = context.Process(
            target=_hold_lease,
            args=(str(self.root), "segment-a", ready_child, release_child),
        )
        process.start()
        self.addCleanup(lambda: process.is_alive() and process.kill())
        self.assertTrue(ready_parent.poll(5))
        self.assertTrue(ready_parent.recv())
        self.assertTrue(is_driver_lease_held(self.root))
        with self.assertRaises(DriverLeaseBusyError):
            with DriverLease(self.root, "segment-b"):
                pass
        release_parent.send(True)
        process.join(5)
        self.assertEqual(0, process.exitcode)
        self.assertFalse(is_driver_lease_held(self.root))
        with DriverLease(self.root, "segment-b"):
            self.assertTrue(is_driver_lease_held(self.root))

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX flock process semantics")
    def test_sigkill_releases_lock_for_a_new_driver(self):
        context = multiprocessing.get_context("fork")
        ready_parent, ready_child = context.Pipe()
        process = context.Process(target=_crash_with_lease, args=(str(self.root), ready_child))
        process.start()
        self.assertTrue(ready_parent.poll(5))
        self.assertTrue(ready_parent.recv())
        self.assertTrue(is_driver_lease_held(self.root))
        process.kill()
        process.join(5)
        self.assertEqual(-signal.SIGKILL, process.exitcode)
        self.assertFalse(is_driver_lease_held(self.root))
        with DriverLease(self.root, "replacement") as lease:
            self.assertEqual("replacement", lease.run_id)
            self.assertEqual(os.getpid(), lease.pid)
            self.assertTrue(is_driver_lease_held(self.root))

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork semantics")
    def test_fork_worker_does_not_keep_killed_driver_lock_alive(self):
        read_descriptor, write_descriptor = os.pipe()
        driver_pid = os.fork()
        if driver_pid == 0:
            os.close(read_descriptor)
            try:
                with DriverLease(self.root, "driver-with-worker", heartbeat_interval=0.05):
                    close_inherited = runner_module._close_inherited_lease_fds

                    def delayed_close_inherited() -> None:
                        time.sleep(0.2)
                        close_inherited()

                    runner_module._close_inherited_lease_fds = delayed_close_inherited
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", DeprecationWarning)
                        try:
                            worker_pid = os.fork()
                        finally:
                            runner_module._close_inherited_lease_fds = close_inherited
                    if worker_pid == 0:
                        os.close(write_descriptor)
                        signal.pause()
                        os._exit(0)
                    os.write(write_descriptor, str(worker_pid).encode())
                    os.close(write_descriptor)
                    signal.pause()
            finally:
                os._exit(2)
        os.close(write_descriptor)
        driver_birth = process_birth(driver_pid)
        self.addCleanup(_kill_same_process, driver_pid, driver_birth)
        worker_pid = int(os.read(read_descriptor, 64))
        os.close(read_descriptor)
        worker_birth = process_birth(worker_pid)
        self.addCleanup(_kill_same_process, worker_pid, worker_birth)
        os.kill(driver_pid, signal.SIGKILL)
        waited_pid, wait_status = os.waitpid(driver_pid, 0)
        self.assertEqual(driver_pid, waited_pid)
        self.assertEqual(-signal.SIGKILL, os.waitstatus_to_exitcode(wait_status))
        self.assertTrue(process_alive(worker_pid, worker_birth))
        self.assertFalse(is_driver_lease_held(self.root))
        with DriverLease(self.root, "replacement-after-worker") as replacement:
            self.assertEqual("replacement-after-worker", replacement.run_id)
            self.assertTrue(is_driver_lease_held(self.root))

    def test_fork_ack_timeout_marks_local_lease_unhealthy_without_blocking(self):
        lease = DriverLease(self.root, "fork-timeout", heartbeat_interval=10)
        with self.assertRaisesRegex(DriverLeaseError, "fork coordination failed"):
            with lease:
                started = time.monotonic()
                with patch.object(runner_module, "FORK_ACK_TIMEOUT", 0.01), \
                     patch("modport.runner.select.select", return_value=([], [], [])) as wait:
                    runner_module._before_fork()
                    runner_module._after_fork_parent()
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertLessEqual(wait.call_args.args[3], 0.01)
                lease.check_health()
        self.assertFalse(is_driver_lease_held(self.root))

    def test_exception_marks_failed_without_hiding_the_exception(self):
        with self.assertRaisesRegex(RuntimeError, "body failed"):
            with DriverLease(self.root, "run", heartbeat_interval=1):
                self.assertTrue(is_driver_lease_held(self.root))
                raise RuntimeError("body failed")
        self.assertFalse(is_driver_lease_held(self.root))
        with DriverLease(self.root, "next"):
            self.assertTrue(is_driver_lease_held(self.root))

    def test_lock_descriptor_is_not_inherited_by_exec_worker(self):
        with DriverLease(self.root, "run") as lease:
            self.assertFalse(os.get_inheritable(lease._descriptor))
            result = subprocess.run(
                [sys.executable, "-c", "import os,sys; os.fstat(int(sys.argv[1]))", str(lease._descriptor)],
                close_fds=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertNotEqual(0, result.returncode)

    def test_symlinked_root_lock_and_health_paths_are_rejected(self):
        real = self.root / "real"
        real.mkdir()
        linked = self.root / "linked"
        linked.symlink_to(real, target_is_directory=True)
        with self.assertRaises(OSError):
            with DriverLease(linked, "run"):
                pass

        lock_target = self.root / "lock-target"
        lock_target.write_text("untouched", encoding="utf-8")
        (self.root / DRIVER_LOCK_NAME).symlink_to(lock_target)
        with self.assertRaises(OSError):
            with DriverLease(self.root, "run"):
                pass
        self.assertEqual("untouched", lock_target.read_text(encoding="utf-8"))
        (self.root / DRIVER_LOCK_NAME).unlink()

    def test_hold_driver_lock_nonblocking_interoperates_with_driver_lease(self):
        self.assertTrue(issubclass(DriverHealthError, DriverLeaseError))
        with hold_driver_lock_nonblocking(self.root):
            self.assertTrue(is_driver_lease_held(self.root))
            with self.assertRaises(DriverLeaseBusyError):
                with hold_driver_lock_nonblocking(self.root):
                    pass
        self.assertFalse(is_driver_lease_held(self.root))

    def test_lease_does_not_construct_or_write_sdk_state(self):
        from dispatcher_sdk import WorkflowEngine
        from modport.sdk_compat import sdk_state_db_path

        with patch.object(WorkflowEngine, "__init__", side_effect=AssertionError("SDK writer opened")):
            with DriverLease(self.root, "run") as lease:
                self.assertTrue(is_driver_lease_held(self.root))
                self.assertEqual(process_birth(os.getpid()), lease.birth)
        self.assertFalse(sdk_state_db_path(self.root).exists())
        self.assertFalse((self.root / "artifacts/monitor/monitor-driver.json").exists())


class LifecycleReadonlyAvailabilityTests(unittest.TestCase):
    def test_public_sdk_reader_observes_real_run_without_opening_writers(self):
        from dispatcher_sdk import WorkflowEngine

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.create_or_get_run("run", "modport_migration_workflow", {"run_id": "run"})
                eng.store.open_wait("run", "repair", payload={"reason": "repair"})
            finally:
                eng.close()
            with patch.object(WorkflowEngine, "__init__", side_effect=AssertionError("writer initialized")):
                report = read_run_availability(root, "run")
            self.assertEqual("run", report.run_id)
            self.assertEqual(1, report.open_waits)
            self.assertGreaterEqual(report.run_revision, 0)


# --- Source: test_driver_bootstrap.py ---
import os

import tempfile

import threading

import time

import unittest

from unittest.mock import patch

from modport import storage_budget

from modport.desktop_driver import PersistentSupervisor

from modport.desktop_state import DesktopState

from modport.evidence import atomic_json

from modport.operations import FORMAT_VERSION, MigrationOperations, MigrationRun

from modport.platform_runtime import process_birth

from modport.runner import DriverLease, DriverLeaseBusyError, is_driver_lease_held

from modport.workflow import WORKFLOW_VERSION

class DriverBootstrapTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = DesktopState(temporary.name)
        self.instance = 'desktop-' + 'b' * 32
        self.root = self.store.run_dir(self.instance)
        self.root.mkdir()
        self.store.register(self.instance, 'driver-bootstrap')
        self.run = MigrationRun('bootstrap-run', self.root, {})
        atomic_json(self.root / 'run.json', {
            'format_version': FORMAT_VERSION, 'run_id': self.run.run_id,
            'run_dir': str(self.root),
            'definition': {'workflow_version': WORKFLOW_VERSION}})
        state_db = self.root / '.modport' / 'sdk' / 'state.sqlite3'
        state_db.parent.mkdir(parents=True, exist_ok=True)
        state_db.touch()
        self.operations = MigrationOperations()

    def test_slow_scan_has_real_lease_and_entry_before_sdk_execution(self):
        scan_entered = threading.Event()
        release_scan = threading.Event()
        completed = []
        errors = []
        real_check = storage_budget.check_storage_budget

        def slow_check(root, **kwargs):
            scan_entered.set()
            release_scan.wait()
            return real_check(root, **kwargs)

        def execute():
            try:
                completed.append(self.operations.execute(self.run))
            except BaseException as error:
                errors.append(error)

        requested_at = time.time()
        birth = process_birth(os.getpid())
        boot, ticks = (birth.rsplit(':', 1) if ':' in str(birth) else ('', '0'))
        fake_obs = lambda *a, **kw: {
            'status': 'running',
            'lease_held': is_driver_lease_held(self.root),
            'driver_epoch': 1,
            'driver_history': {
                'run_id': self.run.run_id,
                'pid': os.getpid(),
                'birth': birth,
                'boot_id': boot,
                'start_ticks': int(ticks) if str(ticks).isdigit() else 0,
                'pid_namespace': pid_namespace(),
                'acquired_at': requested_at,
                'released_at': None,
            },
        }
        with patch('modport.operations.check_storage_budget', side_effect=slow_check) as scan, \
                patch.object(self.operations, '_execute_owned', return_value=self.run) as owned, \
                patch('modport.desktop_driver.read_driver_observation_readonly', side_effect=fake_obs):
            worker = threading.Thread(target=execute, daemon=True)
            worker.start()
            try:
                self.assertTrue(scan_entered.wait(5), 'execute did not reach storage admission')
                self.assertTrue(is_driver_lease_held(self.root), 'slow admission hid the driver lease')
                marker = PersistentSupervisor(self.store)._wait_entry(
                    self.instance, requested_at=requested_at)
                self.assertEqual('running', marker['state'])
                self.assertEqual(self.run.run_id, marker['execution_run_id'])
                owned.assert_not_called()
                self.assertFalse(release_scan.is_set())
                with self.assertRaises(DriverLeaseBusyError):
                    self.operations.execute(self.run)
                self.assertEqual(1, scan.call_count)
                owned.assert_not_called()
            finally:
                release_scan.set()
                worker.join(5)
            self.assertFalse(worker.is_alive(), 'bootstrap test did not release its driver')
            self.assertEqual([], errors)
            self.assertEqual([self.run], completed)
            owned.assert_called_once()
        self.assertFalse(is_driver_lease_held(self.root))

    def test_storage_rejection_never_enters_sdk_and_releases_failed_lease(self):
        def rejected_check(root, **kwargs):
            self.assertTrue(is_driver_lease_held(root))
            raise storage_budget.StorageBudgetError('footprint rejected')

        with patch('modport.operations.check_storage_budget', side_effect=rejected_check), \
                patch.object(self.operations, '_execute_owned') as owned:
            with self.assertRaisesRegex(storage_budget.StorageBudgetError, 'footprint rejected'):
                self.operations.execute(self.run)
            owned.assert_not_called()
        self.assertFalse(is_driver_lease_held(self.root))
        with DriverLease(self.root, self.run.run_id):
            self.assertTrue(is_driver_lease_held(self.root))


# --- Source: test_host_driver_start.py ---
import copy

import json

import os

from pathlib import Path

import subprocess

import tempfile

import unittest

from modport.desktop_driver import PersistentSupervisor

from modport.desktop_state import DesktopState

from modport.evidence import atomic_json

from modport.interrupted_execution import host_start_receipt_path, host_start_receipt_proof

from modport.platform_runtime import pid_namespace, process_birth

@unittest.skipUnless(Path('/proc/sys/kernel/random/boot_id').exists(), 'Linux birth required')
class HostDriverStartTests(unittest.TestCase):
    def test_capture_survives_marker_replacement_and_rejects_unbound_main_pid(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = DesktopState(temporary)
            instance = 'desktop-' + 'd' * 32
            root = store.run_dir(instance)
            root.mkdir()
            store.register(instance, 'start-binding')
            header = {'run_id': 'current-run'}
            atomic_json(root / 'run.json', header)
            birth = process_birth(os.getpid())
            boot, ticks = birth.rsplit(':', 1)
            registration = {'pid': os.getpid(), 'namespace': pid_namespace(),
                'birth_identity': {'pid': os.getpid(), 'namespace': pid_namespace(),
                                   'start_ticks': int(ticks)}}
            hist_state = {
                'run_id': header['run_id'],
                'pid': os.getpid(),
                'birth': birth,
                'boot_id': boot,
                'start_ticks': int(ticks),
                'pid_namespace': pid_namespace(),
                'acquired_at': time.time(),
            }
            unit = 'modport-' + instance + '.service'
            facts = {'MainPID': str(os.getpid()), 'ExecMainPID': str(os.getpid()),
                'ActiveState': 'active', 'SubState': 'running', 'KillMode': 'control-group',
                'ControlGroup': '/system.slice/' + unit, 'InvocationID': 'native-invocation',
                'ExecMainStartTimestampMonotonic': str(int(ticks) * 1_000_000 // os.sysconf('SC_CLK_TCK') + 21154)}
            def execute(argv, **kwargs):
                self.assertEqual(['systemctl', 'show', unit], argv[:3])
                return subprocess.CompletedProcess(argv, 0,
                    '\n'.join(f'{key}={value}' for key, value in facts.items()), '')
            supervisor = PersistentSupervisor(store, platform_name='Linux', execute=execute)
            path = host_start_receipt_path(root, header['run_id'], boot, os.getpid(), int(ticks))
            with patch(
                'modport.desktop_driver.read_driver_observation_readonly',
                side_effect=lambda *a, **kw: {'status': 'running', 'lease_held': True, 'driver_history': dict(hist_state)},
            ):
                facts['MainPID'] = str(os.getpid() + 1)
                self.assertEqual('unknown', supervisor.retain_driver_start(instance)['status'])
                self.assertFalse(path.exists())
                facts['MainPID'] = str(os.getpid())
                result = supervisor.retain_driver_start(instance)
                self.assertEqual('confirmed', result['status'])
                original = path.read_bytes()
                record = json.loads(original)
                self.assertEqual(facts, record['facts'])
                self.assertEqual('native-invocation',
                    host_start_receipt_proof(root, header, registration, record)['invocation_id'])
                self.assertEqual('confirmed', supervisor.retain_driver_start(instance)['status'])
                self.assertEqual(original, path.read_bytes(), 'startup evidence must not be rewritten')
                hist_state['pid'] += 1
                self.assertEqual('unknown', supervisor.retain_driver_start(instance)['status'])
                self.assertEqual(original, path.read_bytes())
                self.assertIsNotNone(host_start_receipt_proof(root, header, registration, record))


# --- Source: test_managed_continuation.py ---
import json

import os

from pathlib import Path

import subprocess

from tempfile import TemporaryDirectory

import unittest

from unittest.mock import patch

from dispatcher_sdk.agents.model_client import ModelTurnResponse, ToolCallRequest
from dispatcher_sdk.core.budget import BudgetSpec
from dispatcher_sdk.workflows import Decision

from modport import Budget, MigrationOperations, MigrationRequest

from modport.agent_runtime import build_agent_app

from modport.codemod import CodemodConflictError, _clean_candidate_revision

from modport.continuation import continue_from_planner

from modport.desktop_state import read_sdk_token_budget_readonly

from modport.evidence import atomic_json

from modport.model_policy import load_model_config, update_model_config

from modport.models import LockedManifest

from modport.sdk_compat import inspect_managed_run, sdk_state_db_path

from modport.sdk_workflows import open_modport_workflow_engine

from modport.source_compile_probe import compile_source_probe, probe_java_home

from tests.support.stage_fakes import FixtureHandler, registry


class _SimpleModelClient:
    def __init__(self, handler) -> None:
        self._handler = handler

    def complete_turn(self, messages, tools, **kwargs) -> ModelTurnResponse:
        return self._handler(messages, tools, kwargs)


def _mark_run_failed(root: Path, run_id: str) -> None:
    engine = open_modport_workflow_engine(root, enable_dbos=False)
    try:
        engine.store.update_run_status(run_id, "failed", error={"message": "stage_failed"})
    finally:
        engine.close()


class ManagedContinuationTests(unittest.TestCase):
    def test_continue_single_db_run_preserves_deadline_and_updates_models(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            initial_models = load_model_config()
            updated_models = update_model_config(initial_models, "coder", "openai/gpt-test-new", "medium")
            ops = MigrationOperations(handlers=registry(), isolation_mode="thread")
            req = MigrationRequest(
                "mod", "https://example.invalid/mod.git", "1.21", "26.1",
                source_revision="a" * 40, workflow_mode="skill_generation", skill_kind="platform",
                budget=Budget(max_seconds=3600),
            )
            sub = ops.submit(req, run_dir=root, run_id="run-single-1", model_policy=initial_models)
            original_deadline = sub.snapshot["input"]["deadline_epoch"]
            _mark_run_failed(root, "run-single-1")
            continued = continue_from_planner(
                ops,
                root,
                "run-single-1",
                next_run_id="run-single-1",
                reason="update model config",
                model_policy=updated_models,
            )
            self.assertEqual("running", continued.snapshot["state"])
            self.assertEqual(2, continued.snapshot["generation"])
            after_header = json.loads((root / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(original_deadline, after_header["deadline_epoch"])
            self.assertEqual(updated_models, after_header["model_policy"])
            self.assertFalse((root / "kernel.sqlite3").exists())
            self.assertFalse((root / "orchestrator.sqlite3").exists())
            self.assertTrue(sdk_state_db_path(root).is_file())

    def test_submit_generation_1_continue_model_config_and_supervisor_reopen(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            fixture = FixtureHandler()
            handlers = {name: fixture for name in registry()}
            ops = MigrationOperations(handlers=handlers, isolation_mode="thread")
            req = MigrationRequest(
                "mod", "https://example.invalid/mod.git", "1.21", "26.1",
                source_revision="a" * 40, workflow_mode="skill_generation", skill_kind="platform",
                budget=Budget(max_seconds=3600),
            )
            submitted = ops.submit(req, run_dir=root, run_id="r-managed-1")
            info0 = inspect_managed_run(root)
            self.assertEqual(1, info0["managed_runs"][0]["generation"])
            original_deadline = submitted.snapshot["input"]["deadline_epoch"]

            _mark_run_failed(root, "r-managed-1")

            reopened = ops.reopen(root, "r-managed-1", reason="supervisor_diagnose_terminal")
            self.assertEqual("running", reopened.snapshot["state"])
            self.assertEqual(2, reopened.snapshot["generation"])

            _mark_run_failed(root, "r-managed-1")
            updated_models = update_model_config(load_model_config(), "coder", "openai/gpt-test-2", "low")
            continued = continue_from_planner(
                ops, root, "r-managed-1", next_run_id="r-managed-1",
                reason="swap model config", model_policy=updated_models,
            )
            self.assertEqual("running", continued.snapshot["state"])
            self.assertEqual(3, continued.snapshot["generation"])
            after_header = json.loads((root / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(original_deadline, after_header["deadline_epoch"])
            self.assertEqual(updated_models, after_header["model_policy"])
            self.assertEqual(3, inspect_managed_run(root)["managed_runs"][0]["generation"])

            from modport.web_data import ProgressStore
            web_store = ProgressStore(root.parent)
            web_row = web_store.get_run(web_store.list_runs()[0]["id"])
            self.assertFalse(web_row.get("stale"))
            self.assertEqual("r-managed-1", web_row.get("run_id"))
            self.assertEqual(3, web_row.get("generation"))

            done = ops.resume(root, "r-managed-1")
            self.assertEqual("succeeded", done.status)
            self.assertIn("skill_publish", fixture._attempts)

    def test_mounted_agent_and_native_workflow_execute_together(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            call_count = [0]

            def _sequenced_turn(messages, tools, kwargs):
                del messages, tools, kwargs
                call_count[0] += 1
                if call_count[0] == 1:
                    return ModelTurnResponse(
                        text="",
                        tool_calls=[
                            ToolCallRequest(
                                id="tc-1",
                                name="file_write",
                                arguments={
                                    "path": ".modport/out/skill-manifest.json",
                                    "content": '{"skill_id": "platform-skill", "rules": []}\n',
                                },
                            ),
                            ToolCallRequest(
                                id="tc-2",
                                name="file_write",
                                arguments={
                                    "path": ".modport/out/skill/SKILL.md",
                                    "content": "# Platform Skill\n",
                                },
                            ),
                        ],
                        input_tokens=15,
                        output_tokens=10,
                    )
                return ModelTurnResponse(
                    text='{"kind": "platform", "skill_id": "platform-skill", "rule_count": 0}',
                    tool_calls=[],
                    input_tokens=10,
                    output_tokens=5,
                )

            handlers = registry()
            handlers.pop("skill_diff", None)
            client = _SimpleModelClient(_sequenced_turn)
            ops = MigrationOperations(handlers=handlers, model_client=client, isolation_mode="thread")
            req = MigrationRequest(
                "mod", "https://example.invalid/mod.git", "1.21", "26.1",
                source_revision="a" * 40, workflow_mode="skill_generation", skill_kind="platform",
                budget=Budget(max_seconds=3600),
            )
            sub = ops.submit(req, run_dir=root, run_id="r-mounted-1")
            res = ops.execute(sub)
            self.assertEqual("succeeded", res.status)
            self.assertEqual("succeeded", res.snapshot["tasks"]["skill_diff.platform"]["attempts"][-1]["state"])
            self.assertGreaterEqual(call_count[0], 2)

    def test_modport_untracked_clean_checks_and_probe_java_home(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            repo = tmp_path / "repo"
            repo.mkdir()
            (tmp_path / "logs").mkdir()
            git_env = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "PATH": "/usr/bin:/bin"}
            subprocess.run(["git", "init", "-q", str(repo)], env=git_env, check=True)
            (repo / "src").mkdir()
            (repo / "src" / "Main.java").write_text("class Main {}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "src/Main.java"], env=git_env, check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=t@localhost", "commit", "-q", "--no-gpg-sign", "-m", "init"],
                env=git_env, check=True,
            )
            (repo / ".modport").mkdir()
            (repo / ".modport" / "background.md").write_text("# bg\n", encoding="utf-8")
            self.assertIsNotNone(_clean_candidate_revision(repo))
            (repo / "src" / "Extra.java").write_text("class Extra {}\n", encoding="utf-8")
            with self.assertRaises(CodemodConflictError):
                _clean_candidate_revision(repo)

            storage_root = tmp_path / "storage"
            jdk_bin = storage_root / "cache" / "gradle" / "8.10" / "toolchains" / "java-25" / "bin"
            jdk_bin.mkdir(parents=True, exist_ok=True)
            java_exe = jdk_bin / "java"
            java_exe.write_bytes(b"#!/bin/sh\nexit 0\n")
            req_probe = MigrationRequest(
                "mod",
                "https://example.invalid/mod.git",
                "1.21",
                "26.1",
                source_revision="a" * 40,
                budget=Budget(max_seconds=3600),
            )
            manifest = LockedManifest(
                request=req_probe,
                neoforge_version="26.1.0.19-beta",
                source_commit="a" * 40,
                minecraft_version="26.1",
                java_version="25",
                java_toolchain={"executable": "toolchains/java-25/bin/java"},
                gradle_version="8.10",
            )
            probe_run = tmp_path / "probe-run"
            (probe_run / "artifacts").mkdir(parents=True, exist_ok=True)
            (probe_run / "artifacts" / "locked-manifest.json").write_text(
                json.dumps(manifest.to_dict()), encoding="utf-8"
            )
            with patch.dict(os.environ, {"MODPORT_STORAGE_ROOT": str(storage_root)}):
                self.assertEqual(jdk_bin.parent.resolve(), probe_java_home(probe_run, manifest).resolve())

    def test_compile_probe_child_handler_unpacks_dict_properties(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "probe-run"
            probe = root / "workspaces" / "source-probes" / "candidate-test"
            ws = root / "workspaces" / "candidate-ws"
            probe.mkdir(parents=True)
            ws.mkdir(parents=True)
            (root / "logs").mkdir(parents=True)
            req = MigrationRequest(
                "mod", "https://example.invalid/mod.git", "1.20.1", "1.21.1",
                source_revision="a" * 40, budget=Budget(max_seconds=3600),
            )
            manifest = LockedManifest(request=req, neoforge_version="21.1.1")
            prep_ret = (
                probe,
                (("minecraft_version", "1.21.1"), ("neo_version", "21.1.1")),
                {"scope": "provisional_mdk_source_compile", "source_files": ["src/main/java/A.java"]},
            )
            with patch("modport.source_compile_probe.prepare_source_probe", return_value=prep_ret), \
                 patch("modport.source_compile_probe.probe_java_home", return_value=root / "java"), \
                 patch("modport.handlers._sandboxed_build_command", return_value=["true"]) as sb, \
                 patch("modport.handlers._exec", return_value=subprocess.CompletedProcess(["true"], 0, "BUILD SUCCESSFUL")):
                out = compile_source_probe(root, ws, manifest)
            self.assertEqual("completed", out["status"], out)
            self.assertIn("-Pminecraft_version=1.21.1", sb.call_args.args[2])
            self.assertIn("-Pneo_version=21.1.1", sb.call_args.args[2])

    def test_read_sdk_token_budget_schema2(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "budget-progress-run"
            root.mkdir()
            header = {
                "run_id": "r-bp-1",
                "run_dir": str(root),
                "deadline_epoch": 2_000_000_000.0,
                "request": {"budget": {"max_tokens": 1000}},
                "definition": {"workflow_version": 1},
                "watchdog_policy": {"enabled": True, "observation_interval_seconds": 600, "idle_windows_before_review": 3},
            }
            atomic_json(root / "run.json", header)

            tokens_seq = [350, 650, 10]

            def _metered_turn(messages, tools, kwargs):
                del messages, tools, kwargs
                tok = tokens_seq.pop(0) if tokens_seq else 10
                return ModelTurnResponse(
                    text='{"product_state": "empty_valid", "preparation_status": "verified_existing", "changed_paths": []}',
                    tool_calls=[],
                    input_tokens=tok,
                    output_tokens=0,
                )

            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.create_or_get_run("r-bp-1", "modport_migration_workflow", {"run_id": "r-bp-1"})
                eng.configure_run_budget("r-bp-1", BudgetSpec(tokens=1000))
            finally:
                eng.close()

            app = build_agent_app(root, model_client=_SimpleModelClient(_metered_turn), start_triggers=False)
            try:
                ws_agent = root / "workspaces" / "agent-bp"
                (ws_agent / ".modport").mkdir(parents=True, exist_ok=True)
                (ws_agent / ".modport/background.md").write_text("# Background\n", encoding="utf-8")
                (ws_agent / ".modport/env-prepare.md").write_text("# Env Prepare\n", encoding="utf-8")

                app.ask(
                    "architect",
                    {"source": {"source_commit": "a" * 40, "file_count": 1}},
                    request_id="r-bp-1:architect:1",
                    parent_budget_scope_id="run:r-bp-1",
                    root_run_id="r-bp-1",
                    workspace=ws_agent,
                    timeout=30.0,
                )
                snap1 = read_sdk_token_budget_readonly(root)
                self.assertTrue(snap1["usage_complete"])
                self.assertEqual(350, snap1["used_tokens"])
                self.assertFalse(snap1["exhausted"])

                app.ask(
                    "architect",
                    {"source": {"source_commit": "a" * 40, "file_count": 1}},
                    request_id="r-bp-1:architect:2",
                    parent_budget_scope_id="run:r-bp-1",
                    root_run_id="r-bp-1",
                    workspace=ws_agent,
                    timeout=30.0,
                )
                snap2 = read_sdk_token_budget_readonly(root)
                self.assertEqual(1000, snap2["used_tokens"])
                self.assertTrue(snap2["exhausted"])

                with self.assertRaisesRegex(Exception, r"tokens budget (exceeded|exhausted)"):
                    app.ask(
                        "architect",
                        {"source": {"source_commit": "a" * 40, "file_count": 1}},
                        request_id="r-bp-1:architect:3",
                        parent_budget_scope_id="run:r-bp-1",
                        root_run_id="r-bp-1",
                        workspace=ws_agent,
                        timeout=30.0,
                    )
            finally:
                app.close()

    def test_continue_rejects_mismatched_next_run_id_and_allows_omitting_it(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            ops = MigrationOperations(handlers={})
            req = MigrationRequest(
                "mod", "https://example.invalid/mod.git", "1.21", "26.1",
                source_revision="a" * 40, workflow_mode="skill_generation", skill_kind="platform",
                budget=Budget(max_seconds=3600),
            )
            ops.submit(req, run_dir=root, run_id="run-1")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.update_run_status("run-1", "failed", error={"message": "boom"})
            finally:
                eng.close()
            with self.assertRaisesRegex(ValueError, "in place"):
                continue_from_planner(ops, root, "run-1", next_run_id="run-2", reason="mismatch")
            cont = continue_from_planner(ops, root, "run-1", reason="in-place resume")
            self.assertEqual("run-1", cont.run_id)


if __name__ == '__main__':
    unittest.main()
