"""Runner, progress monitor, watchdog daemon/service, driver bootstrap, continuation, and worker cleanup tests."""
from __future__ import annotations

# --- Source: test_watchdog_service.py ---
import json

import os

from pathlib import Path

import subprocess

import sys

import tempfile

import time

import unittest

from types import SimpleNamespace

from unittest.mock import patch

from modport.desktop_driver import PersistentSupervisor

from modport.desktop_state import DesktopState, read_json

from modport.evidence import atomic_json

from modport.platform_runtime import process_birth

from modport.run_monitor import pid_namespace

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
        if (('enable' in argv or '/Run' in argv)
                and any('watchdog' in arg for arg in argv)):
            self.write_watchdog_marker()
        elif 'enable' in argv or '/Run' in argv:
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

    def test_driver_only_launch_requires_live_matching_watchdog(self):
        self.enable_watchdog()
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        with self.assertRaisesRegex(RuntimeError, 'readiness was not observed'):
            supervisor.launch_driver(self.instance)
        self.write_watchdog_marker()
        marker = read_json(self.root / 'desktop-watchdog-state.json')
        atomic_json(self.root / 'desktop-watchdog-state.json', {**marker, 'execution_run_id': 'another-run'})
        with self.assertRaisesRegex(RuntimeError, 'readiness was not observed'):
            supervisor.launch_driver(self.instance)
        atomic_json(self.root / 'desktop-watchdog-state.json', marker)
        with patch('modport.platform_runtime.process_birth', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'readiness was not observed'):
                supervisor.launch_driver(self.instance)
        self.assertEqual(self.calls, [])
        result = supervisor.launch_driver(self.instance)
        self.assertTrue(result['supervision_ready'])
        self.assertFalse(any('watchdog' in arg for command in self.calls for arg in command))

    def test_full_launch_restores_maintenance_suppression_and_proves_watchdog_readiness(self):
        header = self.enable_watchdog()
        atomic_json(self.root / 'desktop-watchdog-control.json',
                    {'instance': self.instance, 'suppressed': True, 'reason': 'authorized_host_bug_upgrade'})
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        result = supervisor.launch(self.instance)
        self.assertTrue(result['supervision_ready'])
        self.assertFalse(read_json(self.root / 'desktop-watchdog-control.json')['suppressed'])
        self.assertEqual(read_json(self.root / 'desktop-watchdog-state.json')['execution_run_id'], header['run_id'])
        self.assertEqual(read_json(self.root / 'run.json'), header)

    def test_disabled_policy_permits_driver_only_but_refuses_full_supervision(self):
        atomic_json(self.root / 'run.json', {'run_id': self.instance, 'watchdog_policy': {'enabled': False}})
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        with self.assertRaisesRegex(RuntimeError, 'policy is disabled'):
            supervisor.launch(self.instance)
        self.assertEqual(self.calls, [])
        self.assertFalse(supervisor.launch_driver(self.instance)['supervision_ready'])

    def test_linux_installs_independent_services_and_recovery_only_restarts_driver(self):
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        result = supervisor.launch(self.instance, environment={'OPENAI_API_KEY': 'service-test-key'})
        driver = (self.store.root / 'supervision' / result['unit']).read_text()
        watchdog = (self.store.root / 'supervision' / result['watchdog']['unit']).read_text()
        self.assertIn('modport.desktop_driver', driver)
        self.assertIn('RestartPreventExitStatus=78', driver)
        self.assertIn('RestartSec=30', driver)
        self.assertIn('modport.watchdog_process', watchdog)
        self.assertIn('Restart=on-failure', watchdog)
        self.assertIn('"-I"', watchdog)
        for unwanted in ('BindsTo=', 'PartOf=', 'Requires=', 'RestartPreventExitStatus=78', 'service-test-key'):
            self.assertNotIn(unwanted, watchdog)
        self.assertEqual(result['watchdog']['state'], 'running')
        control = self.root / 'desktop-watchdog-control.json'
        atomic_json(control, {'instance': self.instance, 'suppressed': True, 'reason': 'user_cancel'})
        credentials = self.store.root / 'host-runtime' / (self.instance + '.json')
        credentials_before = credentials.read_bytes()
        self.calls.clear()
        restarted = supervisor.launch_driver(self.instance)
        self.assertTrue(read_json(control)['suppressed'])
        self.assertEqual(credentials.read_bytes(), credentials_before)
        self.assertEqual(restarted['watchdog'], result['watchdog'])
        self.assertFalse(any('watchdog' in arg for command in self.calls for arg in command))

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

    def test_watchdog_start_failure_is_visible_and_preserves_driver_receipt(self):
        def execute(argv, **kwargs):
            if 'enable' in argv and any('watchdog' in item for item in argv):
                return subprocess.CompletedProcess(argv, 1, '', 'watchdog service admission failed')
            return self.execute(argv, **kwargs)
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=execute)
        with self.assertRaisesRegex(RuntimeError, 'watchdog service admission failed'):
            supervisor.launch(self.instance)
        record = self.store.get(self.instance)
        receipt = json.loads(record['supervisor'])
        self.assertIn(self.instance, receipt['unit'])
        self.assertEqual(receipt['watchdog']['state'], 'unconfirmed')
        self.assertFalse(receipt['supervision_ready'])
        self.assertIn('watchdog service admission failed', record['launch_error'])
        self.assertFalse(any('disable' in item for command in self.calls for item in command))

    def test_fast_terminal_handshake_uses_sdk_authority_instead_of_stale_projection(self):
        atomic_json(self.root / 'run.json', {'run_id': self.instance})
        marker = self.root / 'desktop-watchdog-state.json'
        atomic_json(marker, {'instance': self.instance, 'execution_run_id': self.instance,
                            'state': 'terminal', 'at': time.time()})
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        with patch.object(self.store, 'status', side_effect=AssertionError('cached projection is not lifecycle authority')), \
                patch('modport.desktop_driver.read_run_availability', return_value=SimpleNamespace(run_state='failed')) as inspect:
            value = supervisor._wait_entry(self.instance, 'watchdog', requested_at=time.time() - 1)
        self.assertEqual(value['state'], 'terminal')
        inspect.assert_called_once_with(self.root, self.instance, sample_limit=0, effect_scan_limit=0)

    def test_suppression_precedes_stop_and_leaves_driver_cleanup_running(self):
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        supervisor.launch(self.instance)
        self.calls.clear()
        def execute(argv, **kwargs):
            self.assertTrue(read_json(self.root / 'desktop-watchdog-control.json')['suppressed'])
            return self.execute(argv, **kwargs)
        supervisor.execute = execute
        supervisor.suppress_watchdog(self.instance, reason='user_cancel')
        self.assertEqual(read_json(self.root / 'desktop-watchdog-control.json')['reason'], 'user_cancel')
        self.assertEqual(
            [next(a for a in ('show', 'stop', 'disable') if a in command) for command in self.calls],
            ['show', 'disable'],
        )
        self.assertIn('--now', self.calls[1])
        self.assertTrue(all(any(arg.endswith('-watchdog.service') for arg in command) for command in self.calls))
        self.calls.clear()
        supervisor.stop_driver(self.instance)
        self.assertEqual(
            [next(a for a in ('show', 'stop', 'disable') if a in command) for command in self.calls],
            ['show', 'stop', 'disable'],
        )
        self.assertFalse(any('watchdog' in arg for command in self.calls for arg in command))

    def test_suppression_remains_durable_when_service_stop_fails(self):
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        supervisor.launch(self.instance)
        supervisor.execute = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1, '', 'manager unavailable')
        suppressed = supervisor.suppress_watchdog(self.instance, reason='user_cancel')
        self.assertTrue(read_json(self.root / 'desktop-watchdog-control.json')['suppressed'])
        receipt = json.loads(self.store.get(self.instance)['supervisor'])
        self.assertEqual(receipt['watchdog']['state'], 'suppressed')
        self.assertIn('manager unavailable', receipt['watchdog']['stop_error'])
        self.assertEqual(suppressed, receipt['watchdog'])

    def test_suppression_storage_failure_remains_visible_and_does_not_stop_service(self):
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=self.execute)
        with patch('modport.desktop_driver.atomic_json', side_effect=PermissionError('control write denied')):
            with self.assertRaisesRegex(PermissionError, 'control write denied'):
                supervisor.suppress_watchdog(self.instance, reason='user_cancel')
        self.assertEqual(self.calls, [])

    def test_windows_uses_distinct_tasks_and_locale_independent_stop(self):
        supervisor = PersistentSupervisor(self.store, platform_name='Windows', execute=self.execute)
        result = supervisor.launch(self.instance)
        self.assertNotEqual(result['task'], result['watchdog']['task'])
        self.assertEqual(result['watchdog']['native_acceptance'], 'pending')
        xml = (self.store.root / 'supervision' / (result['watchdog']['task'] + '.xml')).read_text(encoding='utf-16')
        self.assertIn('modport.watchdog_process', xml)
        self.assertIn('IgnoreNew', xml)
        self.assertIn('RestartOnFailure', xml)
        self.calls.clear()
        supervisor.suppress_watchdog(self.instance, reason='user_cancel')
        self.assertIn('/DISABLE', self.calls[0])
        self.assertEqual(self.calls[1][0], 'powershell.exe')
        self.assertIn('GetInstances(0).Count', self.calls[1][-1])
        self.assertIn(result['watchdog']['task'], self.calls[1][-1])
        self.assertFalse(any('/FO' in command for command in self.calls))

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
        value = supervisor._wait_entry(self.instance, 'watchdog', requested_at=time.time())
        self.assertEqual(value['pid'], process.pid)
        self.assertEqual(value['birth'], process_birth(process.pid))
        process.communicate(b'x', timeout=3)
        self.assertEqual(process.returncode, 0)
        with patch('modport.desktop_driver.time.monotonic', side_effect=[0, 0, 13]), \
                patch('modport.desktop_driver.time.sleep'):
            with self.assertRaisesRegex(RuntimeError, 'watchdog entry was not observed'):
                supervisor._wait_entry(self.instance, 'watchdog', requested_at=time.time())


# --- Source: test_launch_readiness.py ---
import json

import subprocess

import unittest

from unittest.mock import patch

from modport.desktop_driver import PersistentSupervisor

from modport.desktop_state import read_json

class PartialLaunchTests(unittest.TestCase):
    setUp = WatchdogServiceTests.setUp
    execute = WatchdogServiceTests.execute
    write_watchdog_marker = WatchdogServiceTests.write_watchdog_marker
    enable_watchdog = WatchdogServiceTests.enable_watchdog

    def test_driver_entry_timeout_still_starts_watchdog_and_retry_preserves_identity(self):
        for platform in ('Linux', 'Windows'):
            with self.subTest(platform=platform):
                header = self.enable_watchdog()
                self.calls.clear()
                supervisor = PersistentSupervisor(self.store, platform_name=platform, execute=self.execute)
                original = supervisor._wait_entry
                def wait(instance, component, *, requested_at):
                    if component == 'driver':
                        # Execute the actual bounded consumer against a silent
                        # admitted driver rather than supplying a ready result.
                        with patch('modport.desktop_driver.read_driver_observation_readonly', return_value={
                                'status': 'running', 'lease_held': False, 'driver_epoch': 0, 'driver_history': None}), \
                                patch('modport.desktop_driver.time.monotonic', side_effect=[0, 0, 13]), \
                                patch('modport.desktop_driver.time.sleep'):
                            return original(instance, component, requested_at=requested_at)
                    return original(instance, component, requested_at=requested_at)
                with patch.object(supervisor, '_wait_entry', side_effect=wait):
                    with self.assertRaisesRegex(RuntimeError, 'Driver launch was not confirmed.*entry was not observed'):
                        supervisor.launch(self.instance)
                driver = dict(self._driver_obs['driver_history'])
                watchdog = read_json(self.root / 'desktop-watchdog-state.json')
                receipt = json.loads(self.store.get(self.instance)['supervisor'])
                self.assertEqual(receipt['driver_state'], 'unconfirmed')
                self.assertEqual(receipt['watchdog']['state'], 'running')
                self.assertFalse(receipt['supervision_ready'])
                self.assertEqual(watchdog['execution_run_id'], header['run_id'])
                self.assertIn('entry was not observed', self.store.get(self.instance)['launch_error'])
                self.assertFalse(any(action in call for call in self.calls for action in ('stop', 'restart', 'disable', '/End')))
                ready = supervisor.launch(self.instance)
                current = dict(self._driver_obs['driver_history'])
                self.assertEqual((current['pid'], current['birth']), (driver['pid'], driver['birth']))
                self.assertTrue(ready['supervision_ready'])
                self.assertEqual(read_json(self.root / 'run.json'), header)

    def test_both_admission_errors_are_preserved_without_claiming_process_exit(self):
        self.enable_watchdog()
        def execute(argv, **kwargs):
            if 'enable' in argv:
                message = 'watchdog admission refused' if 'watchdog' in argv[-1] else 'driver admission refused'
                return subprocess.CompletedProcess(argv, 1, '', message)
            return self.execute(argv, **kwargs)
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=execute)
        with self.assertRaisesRegex(RuntimeError, 'driver admission refused.*watchdog admission refused'):
            supervisor.launch(self.instance)
        record = self.store.get(self.instance)
        receipt = json.loads(record['supervisor'])
        self.assertEqual(receipt['driver_state'], 'unconfirmed')
        self.assertEqual(receipt['watchdog']['state'], 'unconfirmed')
        self.assertIn('driver admission refused', receipt['error'])
        self.assertIn('watchdog admission refused', receipt['watchdog']['error'])
        self.assertFalse(receipt['supervision_ready'])


# --- Source: test_watchdog_process.py ---
import copy

import json

import os

from pathlib import Path

import subprocess

import tempfile

import time

import unittest

from unittest.mock import Mock, patch

from modport.desktop_driver import PersistentSupervisor

from modport.desktop_state import DesktopState, read_json

from modport.evidence import atomic_json

from modport.platform_runtime import process_birth

from modport.run_monitor import pid_namespace

from modport.sdk_compat import sdk_state_db_path

from modport.sdk_workflows import open_modport_workflow_engine

from modport.watchdog_events import accept_notification, notifications

from modport.watchdog_process import DesktopWatchdog, _ReadonlyWatchdogSDK, run_watchdog

from modport.workflow import WORKFLOW_VERSION

class WatchdogSDK:
    def __init__(self, run_id):
        self.summary = {'run_id': run_id, 'state': 'running', 'generation': 0}
        self.pending = []

    def get_run_summary(self, run_id):
        if run_id != self.summary['run_id']:
            raise ValueError('wrong Run')
        return copy.deepcopy(self.summary)

    def deliver_notifications(self, callback, **kwargs):
        delivered = 0
        for value in list(self.pending):
            callback(value)
            self.pending.remove(value)
            delivered += 1
        return delivered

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
        self.store.register(self.instance, 'Independent watchdog')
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
        with patch('modport.watchdog_process.read_driver_observation_readonly', side_effect=lambda *a, **kw: self._obs()), \
                patch('modport.watchdog_process.process_identity_state', return_value=identity):
            return self.watchdog.step()

    def test_notifications_are_durably_accepted_while_driver_lives(self):
        notification = {'notification_id': 'sdk-terminal-1', 'run_id': self.instance,
                        'generation': 0, 'kind': 'terminal', 'state': 'failed', 'task_id': 'coder.1'}
        self.sdk.pending.append(notification)
        value = self.step_with_driver(True)
        self.assertEqual(value['notifications_delivered'], 1)
        self.assertEqual(list(notifications(self.root, self.instance))[0][0], notification)
        self.operations.watchdog_recover.assert_not_called()
        self.supervisor.launch_driver.assert_not_called()

    def test_dead_driver_incident_is_durable_before_same_instance_restart(self):
        def launch(instance):
            self.assertEqual(instance, self.instance)
            incident = list(notifications(self.root, self.instance))[0][0]
            self.assertEqual(incident['kind'], 'driver_lost')
            self.assertEqual(incident['payload']['driver']['birth'], 'boot:worker')
        self.supervisor.launch_driver.side_effect = launch
        result = self.step_with_driver(False)
        self.assertEqual(result['reason'], 'dead_driver_restarted')
        self.supervisor.launch_driver.assert_called_once_with(self.instance)
        again = self.step_with_driver(False)
        self.assertEqual(again['reason'], 'driver_restart_already_requested')
        restored = DesktopWatchdog(self.store, self.instance, self.sdk,
            operations=self.operations, supervisor=self.supervisor)
        self.assertEqual(restored.last_restart, result['last_driver_restart'])
        self.assertEqual(len(list(notifications(self.root, self.instance))), 1)

    def test_watchdog_publishes_live_identity_before_guarded_driver_restart(self):
        self.header['watchdog_policy'] = {'enabled': True}
        atomic_json(self.root / 'run.json', self.header)
        supervisor = PersistentSupervisor(self.store, platform_name='Linux')
        self.watchdog.supervisor = supervisor
        with patch.object(supervisor, '_launch_component', return_value={'kind': 'test'}) as launch:
            result = self.step_with_driver(False)
        launch.assert_called_once_with(self.instance, 'driver')
        self.assertEqual(result['reason'], 'dead_driver_restarted')
        self.assertTrue(json.loads(self.store.get(self.instance)['supervisor'])['supervision_ready'])

    def _seed_native_run_and_mailbox(self):
        import sqlalchemy as sa
        from dispatcher_sdk.core.db import sdk_mailbox, upsert_row

        eng = open_modport_workflow_engine(self.root, enable_dbos=False)
        self.addCleanup(eng.close)
        eng.store.create_or_get_run(self.instance, 'modport_migration_workflow', {'run_id': self.instance})
        ro_sdk = _ReadonlyWatchdogSDK(self.root)

        def enqueue(notice):
            with eng.store.transaction() as conn:
                upsert_row(
                    conn,
                    sdk_mailbox,
                    values={
                        'msg_id': str(notice['notification_id']),
                        'target_key': 'stall_notification',
                        'run_id': self.instance,
                        'invocation_id': f"stall:{notice['notification_id']}",
                        'payload_json': json.dumps(notice),
                        'state': 'pending',
                        'created_at': time.time(),
                    },
                    conflict_cols=('msg_id',),
                    update_cols=('payload_json', 'state'),
                )

        def load_notice(nid):
            with eng.store.transaction(read_only=True) as conn:
                row = conn.execute(sa.select(sdk_mailbox).where(sdk_mailbox.c.msg_id == nid)).mappings().one()
                return {'state': str(row['state'])}

        return ro_sdk, enqueue, load_notice

    def test_actual_sdk_launch_failure_keeps_notifications_alive_and_retries_after_restart(self):
        sdk, enqueue, load_notice = self._seed_native_run_and_mailbox()
        current_time = [time.time()]
        watchdog = DesktopWatchdog(self.store, self.instance, sdk, supervisor=self.supervisor,
                                   clock=lambda: current_time[0])
        self.supervisor.launch_driver.side_effect = [RuntimeError('Start request repeated too quickly'), {}]
        with patch('modport.watchdog_process.read_driver_observation_readonly', side_effect=lambda *a, **kw: self._obs()), \
                patch('modport.watchdog_process.process_identity_state', return_value=False):
            failed = watchdog.step()
            self.assertEqual(failed['state'], 'running')
            self.assertEqual(failed['driver_restart_retry']['error'], 'Start request repeated too quickly')
            self.assertIsNone(failed['last_driver_restart'])
            restored = DesktopWatchdog(self.store, self.instance, sdk, supervisor=self.supervisor,
                                      clock=lambda: current_time[0])
            enqueue({'notification_id': 'during-launch-cooldown', 'kind': 'stalled',
                'run_id': self.instance, 'target': {'run_id': self.instance, 'task_id': 'coder.1'}})
            self.assertEqual(restored.step()['reason'], 'driver_restart_deferred')
            self.assertEqual(load_notice('during-launch-cooldown')['state'], 'delivered')
            self.supervisor.launch_driver.assert_called_once_with(self.instance)
            current_time[0] += 31
            succeeded = restored.step()
        self.assertEqual(succeeded['reason'], 'dead_driver_restarted')
        self.assertEqual(succeeded['driver_restart_retry']['status'], 'resolved')
        self.assertEqual(succeeded['driver_restart_retry']['error'], 'Start request repeated too quickly')
        self.assertEqual(self.supervisor.launch_driver.call_count, 2)
        self.assertEqual(sdk.get_run_summary(self.instance)['generation'], 1)
        self.assertEqual(read_json(self.root / 'run.json'), self.header)
        atomic_json(self.root / 'desktop-watchdog-state.json', {**succeeded, 'execution_run_id': 'old-run'})
        self.assertIsNone(DesktopWatchdog(self.store, self.instance, sdk).driver_restart_retry)

    def test_another_driver_identity_does_not_resolve_failed_launch_diagnostic(self):
        self.supervisor.launch_driver.side_effect = [RuntimeError('driver admission refused'), {}]
        failed = self.step_with_driver(False)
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
        self.watchdog.header['deadline_epoch'] = current_time[0] - 1
        self.assertEqual(self.step_with_driver(False)['reason'], 'original_budget_exhausted')
        self.supervisor.launch_driver.assert_called_once_with(self.instance)
        atomic_json(self.root / 'desktop-watchdog-control.json',
                    {'instance': self.instance, 'suppressed': True, 'reason': 'user_cancel'})
        self.assertEqual(self.step_with_driver(False)['reason'], 'user_suppressed')
        self.supervisor.launch_driver.assert_called_once_with(self.instance)

    def test_startup_does_not_publish_ready_before_sdk_delivery_path_succeeds(self):
        self._seed_native_run_and_mailbox()
        with patch.object(_ReadonlyWatchdogSDK, 'deliver_notifications', side_effect=RuntimeError('SDK notification failure')), \
                patch('modport.watchdog_process.atomic_json', wraps=atomic_json) as publish:
            with self.assertRaisesRegex(RuntimeError, 'SDK notification failure'):
                run_watchdog(self.store.root, self.instance, sdk_factory=_ReadonlyWatchdogSDK)
        self.assertEqual([call.args[1]['state'] for call in publish.call_args_list], ['failed'])
        self.assertEqual(read_json(self.root / 'desktop-watchdog-state.json')['error'], 'SDK notification failure')

    def test_unknown_and_other_namespace_never_restart(self):
        self.assertEqual(self.step_with_driver(None)['driver_identity'], 'unknown')
        self.health['pid_namespace'] = 'pid:[another]'
        self.assertEqual(self.step_with_driver(False)['driver_identity'], 'unknown')
        self.supervisor.launch_driver.assert_not_called()
        self.operations.watchdog_recover.assert_not_called()
        self.assertEqual(list(notifications(self.root, self.instance)), [])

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
        self.sdk.pending.append({'notification_id': 'cleanup-arrived', 'run_id': self.instance,
                                 'generation': 0, 'kind': 'recovery_required'})
        self.step_with_driver(False)
        self.assertEqual(self.operations.watchdog_recover.call_count, 2)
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

    def test_existing_sdk_notification_is_acknowledged_only_after_mailbox_write(self):
        sdk, enqueue, load_notice = self._seed_native_run_and_mailbox()
        notification = {'notification_id': 'actual-sdk-stall', 'kind': 'stalled',
                        'run_id': self.instance, 'target': {'run_id': self.instance, 'task_id': 'coder.1'}}
        enqueue(notification)
        watchdog = DesktopWatchdog(self.store, self.instance, sdk,
                                    operations=self.operations, supervisor=self.supervisor)
        watchdog.accept_notification = Mock(side_effect=PermissionError('raw mailbox permission failure'))
        with patch('modport.watchdog_process.read_driver_observation_readonly', side_effect=lambda *a, **kw: self._obs()), \
                patch('modport.watchdog_process.process_identity_state', return_value=True):
            refused = watchdog.step()
            self.assertEqual(load_notice('actual-sdk-stall')['state'], 'pending')
            self.assertIn('raw mailbox permission failure', refused['notification_error']['detail'])
            self.assertEqual(list(notifications(self.root, self.instance)), [])
            watchdog.accept_notification = accept_notification
            watchdog.step()
        accepted = list(notifications(self.root, self.instance))
        self.assertEqual(accepted[0][0]['notification_id'], 'actual-sdk-stall')
        self.assertEqual(load_notice('actual-sdk-stall')['state'], 'delivered')

    def test_startup_admission_failure_records_raw_error_without_creating_sdk_stores(self):
        with self.assertRaisesRegex(ValueError, r'existing SDK store: \.modport/sdk/state\.sqlite3'):
            run_watchdog(self.store.root, self.instance)
        marker = read_json(self.root / 'desktop-watchdog-state.json')
        self.assertEqual(marker['state'], 'failed')
        self.assertIn('state.sqlite3', marker['error'])
        self.assertIn('state.sqlite3', self.store.get(self.instance)['launch_error'])
        self.assertFalse(sdk_state_db_path(self.root).exists())

    def test_actual_independent_process_survives_driver_exit_and_honors_suppression(self):
        import sys
        from dispatcher_sdk.core.db import sdk_kv_meta, upsert_row

        self.header['deadline_epoch'] = time.time() - 1
        atomic_json(self.root / 'run.json', self.header)
        sdk, _, _ = self._seed_native_run_and_mailbox()
        driver = subprocess.Popen([sys.executable, '-I', '-c', 'import sys; sys.stdin.buffer.read(1)'],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def cleanup(process):
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=3)
        self.addCleanup(cleanup, driver)
        drv_birth = process_birth(driver.pid)
        boot, ticks = (drv_birth.rsplit(':', 1) if ':' in str(drv_birth) else ('', '0'))
        health = {
            'run_id': self.instance,
            'pid': driver.pid,
            'birth': drv_birth,
            'boot_id': boot,
            'start_ticks': int(ticks) if str(ticks).isdigit() else 0,
            'pid_namespace': pid_namespace(),
            'driver_epoch': 1,
            'acquired_at': time.time(),
            'released_at': None,
        }
        eng = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            with eng.store.transaction() as conn:
                upsert_row(
                    conn,
                    sdk_kv_meta,
                    values={'namespace': 'wf_driver_history', 'k': self.instance, 'v': json.dumps(health), 'updated_at': time.time()},
                    conflict_cols=('namespace', 'k'),
                    update_cols=('v', 'updated_at'),
                )
        finally:
            eng.close()
        command = PersistentSupervisor(self.store).watchdog_command(self.instance)
        # Exercise the production isolated bootstrap and watchdog loop while
        # replacing the native service-manager boundary; no live service is installed.
        command[3] = command[3].replace('from modport.watchdog_process import main;',
            'from modport.desktop_driver import PersistentSupervisor; '
            'PersistentSupervisor.launch_driver=lambda self,instance: {"kind":"test-settlement"}; '
            'from modport.watchdog_process import main;')
        watcher = subprocess.Popen(command + ['--poll-seconds', '0.05'],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(cleanup, watcher)
        marker = self.root / 'desktop-watchdog-state.json'
        until = time.monotonic() + 5
        while time.monotonic() < until:
            if marker.exists() and read_json(marker).get('pid') == watcher.pid:
                break
            if watcher.poll() is not None:
                self.fail('watchdog exited before handshake: ' + watcher.communicate()[1].decode())
            time.sleep(.02)
        self.assertEqual(read_json(marker)['pid'], watcher.pid)
        driver.communicate(b'x', timeout=3)
        until = time.monotonic() + 5
        while time.monotonic() < until and not list(notifications(self.root, self.instance)):
            time.sleep(.02)
        self.assertIsNone(watcher.poll())
        self.assertEqual(list(notifications(self.root, self.instance))[0][0]['kind'], 'driver_lost')
        atomic_json(self.root / 'desktop-watchdog-control.json',
                    {'instance': self.instance, 'suppressed': True, 'reason': 'user_cancel'})
        _, error = watcher.communicate(timeout=3)
        self.assertEqual(watcher.returncode, 0, error.decode())
        self.assertEqual(read_json(marker)['reason'], 'user_suppressed')
        self.assertEqual(sdk.get_run_summary(self.instance)['state'], 'running')
        self.assertEqual(read_json(self.root / 'run.json'), self.header)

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
            with patch('modport.watchdog_process.read_driver_observation_readonly', side_effect=lambda *a, **kw: self._obs()), \
                    patch('modport.watchdog_process.process_identity_state', return_value=identity):
                return wd.step()

        # Crash 1 at empty business_progress restarts immediately (restarts -> 1).
        r1 = step(False)
        self.assertEqual(r1['reason'], 'dead_driver_restarted')
        self.assertEqual(self.supervisor.launch_driver.call_count, 1)

        # Crash 2 (new dead PID) at same business_progress enters 30s backoff first.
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

        # Crash 3 at same business_progress enters 60s backoff before restart -> 3.
        fake_now[0] += 1.0
        self.health['pid'] = 102
        self.health['birth'] = 'boot:102'
        r3 = step(False)
        self.assertEqual(r3['reason'], 'driver_restart_deferred')
        self.assertEqual(r3['zero_progress_crashes'], 2)
        fake_now[0] += 61.0
        self.assertEqual(step(False)['reason'], 'dead_driver_restarted')
        self.assertEqual(self.supervisor.launch_driver.call_count, 3)

        # Crash 4 (crashes >= 3) at same business_progress triggers 1800s cooldown.
        fake_now[0] += 1.0
        self.health['pid'] = 103
        self.health['birth'] = 'boot:103'
        r4 = step(False)
        self.assertEqual(r4['reason'], 'zero_progress_crash_cooldown')
        self.assertGreaterEqual(r4['cooldown_until'], fake_now[0] + 1799.0)
        self.assertEqual(self.supervisor.launch_driver.call_count, 3)

        # Advancing generation/revision alone MUST NOT reset crash_tracker (stays in cooldown).
        self.sdk.summary['generation'] = 2
        self.sdk.summary['revision'] = 5
        fake_now[0] += 1.0
        self.assertEqual(step(False)['reason'], 'zero_progress_crash_cooldown')
        self.assertEqual(self.supervisor.launch_driver.call_count, 3)

        # Advancing settled (ticket_id, settled_rev) business_progress resets crash_tracker cleanly.
        self.sdk.summary['business_progress'] = [['root/source', 1]]
        fake_now[0] += 1.0
        self.health['pid'] = 104
        self.health['birth'] = 'boot:104'
        self.assertEqual(step(False)['reason'], 'dead_driver_restarted')
        self.assertEqual(self.supervisor.launch_driver.call_count, 4)

        # Exhausted deadline permits at most one budget_settlement_requested restart.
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
        with patch('modport.watchdog_process.read_driver_observation_readonly', side_effect=lambda *a, **kw: self._obs()), \
                patch('modport.watchdog_process.process_identity_state', return_value=False):
            first = wd2.step()
        self.assertEqual(first['reason'], 'original_budget_settlement_requested')
        self.assertEqual(sup2.launch_driver.call_count, 1)

        self.health['pid'] = 201
        self.health['birth'] = 'boot:201'
        with patch('modport.watchdog_process.read_driver_observation_readonly', side_effect=lambda *a, **kw: self._obs()), \
                patch('modport.watchdog_process.process_identity_state', return_value=False):
            second = wd2.step()
        self.assertEqual(second['state'], 'terminal')
        self.assertEqual(second['reason'], 'original_budget_exhausted')
        self.assertEqual(sup2.launch_driver.call_count, 1)

    def test_readonly_watchdog_sdk_skips_write_coordinator_when_no_pending_notifications(self):
        ro, _, _ = self._seed_native_run_and_mailbox()
        with patch('modport.watchdog_process.open_modport_workflow_engine') as open_eng:
            delivered = ro.deliver_notifications(lambda _n: None, owner='wd-test')
        self.assertEqual(delivered, 0)
        open_eng.assert_not_called()

    def test_readonly_watchdog_sdk_never_mutates_sdk_mailbox_during_standby(self):
        import sqlalchemy as sa
        from dispatcher_sdk.core.db import sdk_mailbox
        from modport.sdk_compat import open_sdk_state_readonly, sdk_state_db_path
        from modport.sdk_workflows import open_modport_workflow_engine

        ro, _, _ = self._seed_native_run_and_mailbox()
        eng = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            with eng.store.transaction() as wconn:
                wconn.execute(sa.insert(sdk_mailbox).values(
                    msg_id="agent-msg-1",
                    target_key="agent:coder__slot_0",
                    run_id="other-run-id",
                    invocation_id="inv-1",
                    payload_json=json.dumps({"hello": "agent_mailbox_message"}),
                    state="pending",
                    created_at=time.time(),
                ))
        finally:
            eng.close()

        conn = open_sdk_state_readonly(sdk_state_db_path(self.root))
        try:
            v_before = conn.execute("PRAGMA data_version").fetchone()[0]
            with patch('modport.watchdog_process.open_modport_workflow_engine') as open_eng:
                delivered = ro.deliver_notifications(lambda _n: None, owner='wd-test')
            v_after = conn.execute("PRAGMA data_version").fetchone()[0]
            mb_row = dict(conn.execute(
                "SELECT msg_id, target_key, run_id, state FROM sdk_mailbox WHERE msg_id = ?",
                ("agent-msg-1",),
            ).fetchone())
        finally:
            conn.close()
        open_eng.assert_not_called()
        self.assertEqual(0, delivered)
        self.assertEqual(v_before, v_after)
        self.assertEqual("pending", mb_row["state"])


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

from modport.run_monitor import pid_namespace, process_alive, process_birth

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


# --- Source: test_run_monitor.py ---
import json

import os

import fcntl

from pathlib import Path

import threading

import tempfile

import time

import unittest

from unittest.mock import patch

from modport.run_monitor import (
    MAX_EVENTS, RunMonitor, _execution_progress_projection, process_alive,
    project_status, read_run_availability, start_monitor,
)

from modport.execution_progress import write_execution_progress

from modport.runner import DriverLease

class Availability:
    def __init__(self, **changes):
        self.rows = {
            "run_id": "run", "run_revision": 1, "run_state": "running",
            "task_count": 2, "active_leases": 0, "queued_ready": 0,
            "expired_leases": 0, "future_retries": 0, "pending_commands": 0,
            "pending_result_sync": 0, "pending_result_delivery": 0,
            "open_waits": 0, "recovery_required": 0, "unknown_effects": 0,
            "missing_executions": 0, "summaries": [], "summaries_truncated": False,
            "complete": True, "snapshot_consistency": "non_atomic",
            "reason_codes": (),
        }
        self.rows.update(changes)

    def to_dict(self):
        return self.rows

class RunMonitorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "monitor"

    def test_execution_wait_and_driver_exit_are_distinct(self):
        for report, alive, expected in (
            (Availability(active_leases=1), True, "executing"),
            (Availability(active_leases=1), False, "executing"),
            (Availability(recovery_required=1), False, "recovery_wait"),
            (Availability(open_waits=1), False, "application_wait"),
            (Availability(), False, "driver_exited"),
            (Availability(run_state="succeeded"), False, "terminal"),
        ):
            with self.subTest(expected=expected):
                status = project_status(report, driver_alive=alive, coder_seen=False, now=3)
                self.assertEqual(expected, status["phase"])
                self.assertEqual(alive, status["driver_alive"])

    def test_sdk_runner_and_acceptance_are_independent_projections(self):
        status = project_status(
            Availability(active_leases=1), driver_alive=False,
            coder_seen=False, now=3,
            progress={"verification": {
                "authenticated_test_count": 4, "successful_runs": 1,
                "failed_runs": 0, "evidence_sha256": "a" * 64,
            }},
        )
        self.assertEqual("running", status["execution"]["state"])
        self.assertEqual("executing", status["execution"]["phase"])
        self.assertEqual("execution_interrupted", status["overall_status"])
        self.assertEqual("interrupted", status["runner_health"]["status"])
        self.assertTrue(status["runner_health"]["worker_activity_observed"])
        self.assertEqual("unverified", status["acceptance"]["status"])
        self.assertEqual(4, status["acceptance"]["authenticated_test_count"])

        terminal = project_status(
            Availability(run_state="succeeded"), driver_alive=False,
            coder_seen=False, now=4,
        )
        self.assertEqual("succeeded", terminal["execution"]["state"])
        self.assertEqual("stopped", terminal["runner_health"]["status"])
        self.assertEqual("unverified", terminal["acceptance"]["status"])

    def test_live_process_with_stale_heartbeat_is_not_healthy(self):
        status = project_status(
            Availability(active_leases=1), driver_alive=True,
            coder_seen=False, now=100,
            driver_snapshot={"status": "running", "timestamp": 60},
        )
        self.assertEqual("executing", status["execution"]["phase"])
        self.assertEqual("unresponsive", status["runner_health"]["status"])
        self.assertEqual("driver_heartbeat_stale", status["runner_health"]["reason"])
        self.assertEqual("execution_interrupted", status["overall_status"])

    def test_recent_heartbeat_keeps_invisible_driver_uncertain(self):
        status = project_status(
            Availability(), driver_alive=False, coder_seen=False, now=100,
            driver_snapshot={"status": "running", "timestamp": 95},
        )
        self.assertEqual("running", status["execution"]["state"])
        self.assertEqual("uncertain", status["runner_health"]["status"])
        self.assertEqual("recent_heartbeat_process_not_visible",
                         status["runner_health"]["reason"])
        self.assertEqual("idle", status["phase"])
        self.assertEqual("idle", status["overall_status"])
        stale = project_status(
            Availability(), driver_alive=False, coder_seen=False, now=140,
            driver_snapshot={"status": "running", "timestamp": 95},
        )
        self.assertEqual("interrupted", stale["runner_health"]["status"])
        self.assertEqual("execution_interrupted", stale["overall_status"])

    def test_other_pid_namespace_uses_heartbeat_without_claiming_driver_exit(self):
        snapshot = {"status": "running", "timestamp": 95,
                    "pid_namespace": "pid:[another-namespace]"}
        with patch("modport.run_monitor.pid_namespace", return_value="pid:[observer]"):
            recent = project_status(
                Availability(), driver_alive=True, coder_seen=False, now=100,
                driver_snapshot=snapshot)
            stale = project_status(
                Availability(), driver_alive=False, coder_seen=False, now=140,
                driver_snapshot=snapshot)
        self.assertFalse(recent["driver_alive"])
        self.assertEqual("uncertain", recent["runner_health"]["status"])
        self.assertEqual("driver_pid_namespace_unverified", recent["runner_health"]["reason"])
        self.assertEqual("idle", recent["overall_status"])
        self.assertEqual("unresponsive", stale["runner_health"]["status"])
        self.assertEqual("driver_heartbeat_stale_pid_namespace_unverified",
                         stale["runner_health"]["reason"])

    def test_present_unreadable_namespace_never_authenticates_local_pid(self):
        with patch("modport.run_monitor.pid_namespace", return_value="pid:[observer]"):
            status = project_status(
                Availability(), driver_alive=True, coder_seen=False, now=100,
                driver_snapshot={"status": "running", "timestamp": 95,
                                 "pid_namespace": None})
        self.assertFalse(status["driver_alive"])
        self.assertEqual("uncertain", status["runner_health"]["status"])

    def test_lightweight_polling_is_frequent_for_coder_and_waits(self):
        active = Availability(active_leases=1, summaries=[
            {"task_id": "coder.g1.task", "state": "running", "execution_id": "x"}])
        status = project_status(active, driver_alive=True, coder_seen=False, now=3)
        self.assertTrue(status["coder_seen"])
        self.assertEqual(10, status["next_poll_seconds"])
        wait = project_status(Availability(recovery_required=1), driver_alive=False,
                              coder_seen=status["coder_seen"], now=4)
        self.assertEqual(10, wait["next_poll_seconds"])
        self.assertTrue(wait["coder_seen"])

    def test_execution_stage_telemetry_applies_only_to_v22_runs(self):
        (self.root / "run.json").write_text(json.dumps({
            "definition": {"workflow_version": 0},
        }))
        report = Availability(active_leases=1, summaries=[{
            "task_id": "coder-1", "execution_id": "run:coder-1:1", "state": "running",
        }])
        old_run = RunMonitor(self.root, "run", self.output / "v0",
                             inspect=lambda *_: report, clock=lambda: 100)
        with patch("modport.run_monitor.process_alive", return_value=True):
            self.assertEqual([], old_run.poll()["execution_progress"])

        (self.root / "run.json").write_text(json.dumps({
            "definition": {"workflow_version": 1},
        }))
        new_run = RunMonitor(self.root, "run", self.output / "v1",
                             inspect=lambda *_: report, clock=lambda: 100)
        with patch("modport.run_monitor.process_alive", return_value=True):
            progress = new_run.poll()["execution_progress"]
        self.assertEqual("startup_unconfirmed", progress[0]["phase"])
        self.assertEqual("unconfirmed", progress[0]["state"])

    def test_sdk_availability_without_kernel_attempt_keeps_valid_fence_progress(self):
        execution_id = "run:coder:1"
        identity = {"command_id": execution_id, "run_id": "run", "task_id": "coder",
                    "stage_id": "coder", "attempt": 1}
        self.assertTrue(write_execution_progress(
            self.root, identity, "model_started", kernel_attempt=1,
            fence=7, now=100))
        row = {"execution_id": execution_id, "task_id": "coder",
               "application_attempt": 0, "state": "running", "fence": 7}
        current = _execution_progress_projection(self.root, {"summaries": [row]}, 105)
        self.assertEqual("model_started", current[0]["phase"])
        self.assertEqual("current", current[0]["state"])
        mismatch = _execution_progress_projection(
            self.root, {"summaries": [{**row, "fence": 8}]}, 105)
        self.assertEqual("progress_fence_mismatch", mismatch[0]["phase"])
        known_attempt_mismatch = _execution_progress_projection(
            self.root, {"summaries": [{**row, "attempt": 2}]}, 105)
        self.assertEqual("progress_fence_mismatch", known_attempt_mismatch[0]["phase"])

    def test_recent_shell_receipt_distinguishes_tool_activity_from_stale_marker(self):
        execution_id = "run:coder:1"
        identity = {"command_id": execution_id, "run_id": "run", "task_id": "coder",
                    "stage_id": "coder", "attempt": 1}
        self.assertTrue(write_execution_progress(
            self.root, identity, "handler_entered", kernel_attempt=1,
            fence=7, now=100))
        row = {"execution_id": execution_id, "task_id": "coder",
               "application_attempt": 0, "state": "running", "fence": 7}
        directory = (self.root / "artifacts" / "executions" / execution_id / "opencode-shell")
        directory.mkdir(parents=True)
        (directory / "session.json").write_text(json.dumps({"command_id": execution_id}))
        receipt = directory / ("a" * 32 + ".json")
        receipt.write_text("{}")
        os.utime(receipt, (190, 190))
        os.utime(directory, (190, 190))

        recent = _execution_progress_projection(self.root, {"summaries": [row]}, 200)[0]
        self.assertEqual("handler_entered", recent["phase"])
        self.assertEqual("tool_activity_observed", recent["state"])
        self.assertEqual(190, recent["last_shell_receipt_at"])
        stale = _execution_progress_projection(self.root, {"summaries": [row]}, 251)[0]
        self.assertEqual("no_observed_progress", stale["state"])
        (directory / "session.json").write_text(json.dumps({"command_id": "another-task"}))
        mismatched = _execution_progress_projection(self.root, {"summaries": [row]}, 200)[0]
        self.assertEqual("no_observed_progress", mismatched["state"])

    def test_latest_receipt_pointer_avoids_bounded_scan_overflow(self):
        execution_id = "run:coder:1"
        identity = {"command_id": execution_id, "run_id": "run", "task_id": "coder",
                    "stage_id": "coder", "attempt": 1}
        self.assertTrue(write_execution_progress(
            self.root, identity, "handler_entered", kernel_attempt=1,
            fence=7, now=100))
        row = {"execution_id": execution_id, "task_id": "coder",
               "application_attempt": 0, "state": "running", "fence": 7}
        directory = self.root / "artifacts" / "executions" / execution_id / "opencode-shell"
        directory.mkdir(parents=True)
        (directory / "session.json").write_text(json.dumps({"command_id": execution_id}))
        for index in range(260):
            receipt = directory / (f"{index:032x}.json")
            receipt.write_text("{}")
            os.utime(receipt, (100, 100))
        latest = directory / ("f" * 32 + ".json")
        latest.write_text("{}")
        os.utime(latest, (190, 190))
        (directory / "latest-receipt.json").write_text(json.dumps({
            "schema_version": 1, "command_id": execution_id,
            "receipt": latest.name,
        }))
        os.utime(directory, (190, 190))

        with patch("modport.run_monitor.os.scandir", side_effect=AssertionError("scan not bounded")):
            current = _execution_progress_projection(self.root, {"summaries": [row]}, 200)[0]
        self.assertEqual("tool_activity_observed", current["state"])
        self.assertEqual(190, current["last_shell_receipt_at"])

    def test_stale_execution_stage_requests_one_bounded_diagnostic(self):
        monitor = RunMonitor(self.root, "run", self.output,
                             inspect=lambda *_: Availability(active_leases=1),
                             clock=lambda: 31)
        monitor._last_diagnostic_at = 1
        report = Availability(active_leases=1)
        startup = [{"phase": "startup_unconfirmed", "state": "unconfirmed"}]
        reason = monitor._diagnostic_reason(
            report, alive=True, driver_snapshot=None, now=31, force=False,
            execution_progress=startup)
        self.assertEqual("execution_startup_unconfirmed", reason)
        monitor._last_diagnostic_reason = reason
        self.assertIsNone(monitor._diagnostic_reason(
            report, alive=True, driver_snapshot=None, now=40, force=False,
            execution_progress=startup))

        stale = [{"phase": "waiting_memory", "state": "no_observed_progress"}]
        self.assertEqual("execution_no_observed_progress", monitor._diagnostic_reason(
            report, alive=True, driver_snapshot=None, now=61, force=False,
            execution_progress=stale))

    def test_progress_diagnostics_are_not_repeated_on_ordinary_polls(self):
        calls = []
        monitor = RunMonitor(
            self.root, "run", self.output,
            inspect=lambda *_: Availability(active_leases=1),
            clock=iter((1, 2)).__next__,
        )
        with patch("modport.run_monitor.process_alive", return_value=True), \
             patch("modport.run_monitor.collect_progress_evidence",
                   side_effect=lambda root: calls.append(root) or {"public": {}}):
            monitor.poll()
            monitor.poll()
        self.assertEqual(1, len(calls))

    def test_driver_anomaly_triggers_one_diagnostic_then_quiet_polls(self):
        calls = []
        monitor = RunMonitor(
            self.root, "run", self.output,
            inspect=lambda *_: Availability(active_leases=1),
            clock=iter((1, 2, 3)).__next__,
        )
        alive = iter((True, False, False))
        with patch("modport.run_monitor.process_alive", side_effect=lambda *_: next(alive)), \
             patch("modport.run_monitor.collect_progress_evidence",
                   side_effect=lambda root: calls.append(root) or {"public": {}}):
            monitor.poll()
            monitor.poll()
            monitor.poll()
        self.assertEqual(2, len(calls))

    def test_diagnostic_reason_preserves_sdk_wait_when_driver_is_unhealthy(self):
        states = iter((Availability(active_leases=1), Availability(recovery_required=1)))
        alive = iter((True, False))
        monitor = RunMonitor(
            self.root, "run", self.output,
            inspect=lambda *_: next(states),
            clock=iter((1, 2)).__next__,
        )
        with patch("modport.run_monitor.process_alive", side_effect=lambda *_: next(alive)), \
             patch("modport.run_monitor.collect_progress_evidence",
                   return_value={"public": {}}):
            monitor.poll()
            monitor._diagnostic_thread.join(1)
            status = monitor.poll()
        self.assertIn("runner_interrupted", status["diagnostic_request"])
        self.assertIn("sdk_recovery_or_wait", status["diagnostic_request"])

    def test_blocking_diagnostic_does_not_delay_lightweight_status(self):
        started = threading.Event()
        release = threading.Event()

        def blocked_scan(root):
            started.set()
            release.wait(2)
            return {"public": {}}

        monitor = RunMonitor(
            self.root, "run", self.output,
            inspect=lambda *_: Availability(active_leases=1),
            clock=lambda: 1,
        )
        try:
            with patch("modport.run_monitor.process_alive", return_value=True), \
                 patch("modport.run_monitor.collect_progress_evidence", side_effect=blocked_scan):
                begin = time.monotonic()
                status = monitor.poll()
                elapsed = time.monotonic() - begin
                self.assertTrue(started.wait(1))
                self.assertLess(elapsed, 1)
                self.assertTrue(status["diagnostic_pending"])
                release.set()
                monitor._diagnostic_thread.join(1)
                status = monitor.poll()
                self.assertFalse(status["diagnostic_pending"])
        finally:
            release.set()

    def test_scheduled_diagnostics_are_opt_in(self):
        calls = []
        monitor = RunMonitor(
            self.root, "run", self.output,
            inspect=lambda *_: Availability(active_leases=1),
            clock=iter((1, 2, 11)).__next__,
            diagnostic_interval_seconds=10,
        )
        with patch("modport.run_monitor.process_alive", return_value=True), \
             patch("modport.run_monitor.collect_progress_evidence",
                   side_effect=lambda root: calls.append(root) or {"public": {}}):
            monitor.poll()
            monitor.poll()
            monitor.poll()
        self.assertEqual(2, len(calls))

    def test_restart_restores_last_diagnostic_projection_without_rescanning(self):
        self.output.mkdir()
        (self.output / "monitor-status.json").write_text(json.dumps({
            "run_id": "run", "coder_seen": True,
            "diagnostic_at": 100, "diagnostic_reason": "initial_baseline",
            "progress_evidence": {"verification": {"tests": 3}},
            "progress_delta": {"signature": "delta"},
            "budget_extension": {"eligible": False, "reason": "initial_budget_not_exhausted"},
        }))
        monitor = RunMonitor(
            self.root, "run", self.output,
            inspect=lambda *_: Availability(active_leases=1),
            clock=lambda: 101,
        )
        monitor._restore()
        with patch("modport.run_monitor.process_alive", return_value=True), \
             patch("modport.run_monitor.collect_progress_evidence",
                   side_effect=AssertionError("diagnostic should not run")):
            status = monitor.poll()
        self.assertEqual({"verification": {"tests": 3}}, status["progress_evidence"])
        self.assertEqual({"signature": "delta"}, status["progress_delta"])

    def test_deceased_process_and_recycled_pid_are_not_marked_alive(self):
        self.assertFalse(process_alive(None, None))
        with patch("modport.run_monitor.process_birth", return_value="boot:5"):
            self.assertTrue(process_alive(42, "boot:5"))
            self.assertFalse(process_alive(42, "boot:4"))
            self.assertFalse(process_alive(42, None))

    def test_monitor_continues_after_driver_exit_and_stops_on_sdk_terminal(self):
        states = iter((Availability(active_leases=1, run_revision=1),
                       Availability(open_waits=1, recovery_required=1, run_revision=2),
                       Availability(run_state="failed", run_revision=3)))
        monitor = RunMonitor(self.root, "run", self.output,
                             inspect=lambda root, run_id: next(states),
                             clock=iter((1, 2, 3)).__next__)
        intervals = []
        with patch("modport.run_monitor.process_alive", return_value=False):
            completed = monitor.run(sleep=intervals.append)
        self.assertEqual("failed", completed["run_state"])
        self.assertEqual([10, 10], intervals)
        self.assertEqual("terminal", json.loads((self.output / "monitor-status.json").read_text())["phase"])
        events = json.loads((self.output / "monitor-events.json").read_text())
        self.assertEqual(["executing", "recovery_wait", "terminal"],
                         [event["phase"] for event in events])

    def test_driver_loss_interrupts_long_coder_observation_interval(self):
        states = iter((Availability(active_leases=1), Availability(run_state='failed')))
        alive = {'value': True}
        monitor = RunMonitor(self.root, 'run', self.output, driver_pid=42,
            driver_birth='fixture', coder_seen=True, inspect=lambda *_: next(states), clock=lambda: 100)
        sleeps = []
        def sleep(seconds):
            sleeps.append(seconds)
            alive['value'] = False
        with patch('modport.run_monitor.process_alive', side_effect=lambda *_: alive['value']):
            result = monitor.run(sleep=sleep)
        self.assertEqual('failed', result['run_state'])
        self.assertEqual([10], sleeps)

    def test_events_and_samples_remain_bounded(self):
        monitor = RunMonitor(self.root, "run", self.output,
                             inspect=lambda root, run_id: Availability(
                                 run_revision=monitor.n,
                                 summaries=[{"task_id": str(index), "state": "running",
                                             "execution_id": str(index)} for index in range(300)]),
                             clock=lambda: monitor.n)
        self.output.mkdir()
        for index in range(MAX_EVENTS + 15):
            monitor.n = index
            status = monitor.poll()
        self.assertEqual(100, len(status["active_samples"]))
        events = json.loads((self.output / "monitor-events.json").read_text())
        self.assertEqual(MAX_EVENTS, len(events))
        self.assertNotIn("active_samples", events[-1])

    def test_observation_failure_is_bounded_and_retry_is_possible(self):
        monitor = RunMonitor(self.root, "run", self.output,
                             inspect=lambda root, run_id: (_ for _ in ()).throw(
                                 ValueError("x" * 1000)), clock=lambda: 1)
        self.output.mkdir()
        status = monitor.poll()
        self.assertEqual("observation_error", status["phase"])
        self.assertLessEqual(len(status["error"]), 300)
        self.assertEqual(10, status["next_poll_seconds"])
        self.assertNotIn("error", json.loads((self.output / "monitor-events.json").read_text())[0])

    def test_public_sdk_reader_observes_real_run_without_opening_writers(self):
        from dispatcher_sdk import WorkflowEngine
        from modport.sdk_workflows import open_modport_workflow_engine

        eng = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            eng.store.create_or_get_run("run", "modport_migration_workflow", {"run_id": "run"})
            eng.store.open_wait("run", "repair", payload={"reason": "repair"})
        finally:
            eng.close()
        with patch.object(WorkflowEngine, "__init__", side_effect=AssertionError("writer initialized")):
            report = read_run_availability(self.root, "run")
        self.assertEqual("run", report.run_id)
        self.assertEqual(1, report.open_waits)
        self.assertGreaterEqual(report.run_revision, 0)

    def test_resumed_driver_rebinds_existing_monitor_without_duplicate_process(self):
        output = self.root / 'artifacts/monitor'
        output.mkdir(parents=True)
        monitor = RunMonitor(self.root, 'run', output, driver_pid=1, driver_birth='old',
                             inspect=lambda *_: Availability())
        with (output / 'monitor.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch('modport.run_monitor.subprocess.Popen') as spawn:
                start_monitor(self.root, 'run')
                spawn.assert_not_called()
        obs = {
            'run_id': 'run',
            'status': 'running',
            'lease_held': True,
            'driver_history': {
                'pid': os.getpid(),
                'birth': process_birth(os.getpid()),
                'pid_namespace': pid_namespace(),
            },
        }
        with patch('modport.run_monitor.read_driver_observation_readonly', return_value=obs):
            status = monitor.poll()
        self.assertEqual(os.getpid(), monitor.driver_pid)
        self.assertTrue(status['driver_alive'])

    def test_monitor_launch_is_detached(self):
        with patch('modport.run_monitor.subprocess.Popen') as spawn:
            start_monitor(self.root, 'run')
        self.assertTrue(spawn.call_args.kwargs['start_new_session'])
        argv = spawn.call_args.args[0]
        self.assertIn('modport.run_monitor', argv)
        self.assertIn('--driver-pid', argv)
        self.assertIn('--driver-birth', argv)
        self.assertFalse((self.root / 'artifacts/monitor/monitor-driver.json').exists())

    def test_monitor_launch_can_pass_optional_diagnostic_interval(self):
        with patch("modport.run_monitor.subprocess.Popen") as spawn:
            start_monitor(self.root, "run", diagnostic_interval_seconds=1800)
        command = spawn.call_args.args[0]
        self.assertEqual(
            ["--diagnostic-interval", "1800.0"],
            command[-2:],
        )

    def test_monitor_observes_live_driver_lease_without_monitor_driver_file(self):
        monitor = RunMonitor(self.root, 'run', self.output, inspect=lambda *_: Availability())
        with DriverLease(self.root, 'run', heartbeat_interval=60):
            status = monitor.poll()
            self.assertTrue(status['driver_alive'])
        self.assertFalse((self.root / 'artifacts/monitor/monitor-driver.json').exists())


# --- Source: test_monitor_progress.py ---
import json

from pathlib import Path

import tempfile

import unittest

from modport.monitor_progress import (
    budget_extension_decision,
    collect_progress_evidence,
    compare_progress_evidence,
)

from modport.run_monitor import RunMonitor

class MonitorProgressTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "artifacts").mkdir()

    def write_json(self, relative, value):
        path = self.root / "artifacts" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    @staticmethod
    def inventory(issue_ids):
        return {
            "kind": "repair_inventory",
            "coverage": {"complete": True, "scan_complete": True,
                          "source_complete": True},
            "scan_scope": {"ruleset": "rules-1", "rule_ids": ["forge"]},
            "issues": [{"issue_id": value, "status": "open"} for value in issue_ids],
        }

    def test_only_complete_inventory_closures_are_progress(self):
        self.write_json("repair-diagnostics/a/review-inventory.json",
                        self.inventory(["a", "b"]))
        before = collect_progress_evidence(self.root)
        self.write_json("repair-diagnostics/z/review-inventory.json",
                        self.inventory(["b"]))
        after = collect_progress_evidence(self.root)
        delta = compare_progress_evidence(before, after)
        self.assertEqual(1, delta["inventory"]["closed"])
        self.assertTrue(delta["tangible_progress"])

    def test_verification_delta_uses_authenticated_host_records(self):
        self.write_json("baseline-contract-tests.json", {
            "execution_id": "verify:1",
            "diagnostics": {"authenticated_test_ids": ["one"],
                             "error_code": "assertion_failed"},
        })
        before = collect_progress_evidence(self.root)
        self.write_json("executions/verify:2/characterization-diagnostic.json", {
            "kind": "characterization_diagnostic",
            "execution_id": "verify:2",
            "authenticated_test_ids": ["two"],
        })
        after = collect_progress_evidence(self.root)
        delta = compare_progress_evidence(before, after)
        self.assertEqual(1, delta["verification"]["new_runs"])
        self.assertEqual(1, delta["verification"]["new_tests"])
        self.assertTrue(delta["tangible_progress"])

    def test_repeated_failed_verification_is_reported_without_counting_progress(self):
        diagnostic = {
            "kind": "characterization_diagnostic",
            "execution_id": "verify:1",
            "authenticated_test_ids": ["same"],
            "error_code": "assertion_failed",
            "failure_signature": "same-failure",
        }
        self.write_json("executions/verify:1/characterization-diagnostic.json", diagnostic)
        before = collect_progress_evidence(self.root)
        diagnostic["execution_id"] = "verify:2"
        self.write_json("executions/verify:2/characterization-diagnostic.json", diagnostic)
        after = collect_progress_evidence(self.root)
        delta = compare_progress_evidence(before, after)
        self.assertEqual(1, delta["verification"]["new_runs"])
        self.assertFalse(delta["verification"]["tangible"])
        self.assertFalse(delta["tangible_progress"])

    def test_unverified_pass_claim_is_not_verification_evidence(self):
        self.write_json("verification.json", {
            "execution_id": "untrusted:1", "status": "passed",
        })
        evidence = collect_progress_evidence(self.root)
        self.assertEqual(0, evidence["public"]["verification"]["run_count"])
        delta = compare_progress_evidence(None, evidence)
        self.assertFalse(delta["tangible_progress"])

    def test_candidate_docs_do_not_count_but_product_bytes_do(self):
        self.write_json("goal-checks/a/candidate-files.json", {
            "README.md": {"sha256": "docs-1"},
            "src/main/java/A.java": {"sha256": "source-1"},
        })
        before = collect_progress_evidence(self.root)
        self.write_json("goal-checks/z/candidate-files.json", {
            "README.md": {"sha256": "docs-2"},
            "src/main/java/A.java": {"sha256": "source-2"},
        })
        after = collect_progress_evidence(self.root)
        delta = compare_progress_evidence(before, after)
        self.assertEqual(1, delta["patch_bytes"]["candidate_changed_files"])
        self.assertEqual(1, delta["patch_bytes"]["source_changed_files"])
        self.assertTrue(delta["tangible_progress"])
        unchanged = collect_progress_evidence(self.root)
        delta = compare_progress_evidence(after, unchanged)
        self.assertEqual(0, delta["patch_bytes"]["candidate_changed_files"])
        self.assertEqual(0, delta["patch_bytes"]["source_changed_files"])
        self.assertFalse(delta["tangible_progress"])

    def test_xvfb_keysym_warning_is_not_a_dependency_failure(self):
        log = self.root / "artifacts" / "repair-diagnostics" / "verify" / "log.txt"
        log.parent.mkdir(parents=True)
        log.write_text("> Warning:          Could not resolve keysym XF86CameraAccessEnable\n",
                       encoding="utf-8")
        evidence = collect_progress_evidence(self.root)
        self.assertEqual(0, evidence["public"]["dependency_failures"]["count"])

        log.write_text(log.read_text(encoding="utf-8")
                       + "> Could not resolve net.neoforged:neoforge:26.1.2\n",
                       encoding="utf-8")
        evidence = collect_progress_evidence(self.root)
        self.assertEqual(1, evidence["public"]["dependency_failures"]["count"])

    def test_budget_extension_is_evidence_bound_and_absolutely_capped(self):
        progress = {"tangible_progress": True, "inventory": {"closed": 1},
                    "verification": {"new_runs": 0, "new_tests": 0}}
        decision = budget_extension_decision(
            progress, now=9 * 3600, started_at=0,
            current_deadline=8 * 3600)
        self.assertTrue(decision["eligible"])
        self.assertEqual(3 * 3600, decision["additional_seconds"])

        no_progress = dict(progress, tangible_progress=False)
        decision = budget_extension_decision(
            no_progress, now=9 * 3600, started_at=0,
            current_deadline=8 * 3600)
        self.assertFalse(decision["eligible"])
        self.assertEqual("no_authenticated_progress", decision["reason"])

        decision = budget_extension_decision(
            progress, now=7 * 3600, started_at=0,
            current_deadline=8 * 3600)
        self.assertFalse(decision["eligible"])
        self.assertEqual("initial_budget_not_exhausted", decision["reason"])

    def test_monitor_uses_original_progress_policy_cap_for_successor_segment(self):
        (self.root / "run.json").write_text(json.dumps({
            "started_at": 10, "deadline_epoch": 20,
        }), encoding="utf-8")
        monitor = RunMonitor(self.root, "segment", self.root / "monitor")
        self.assertEqual((10.0, 20.0, 28800, 43200, "run_header"),
                         monitor._run_budget())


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
        sample = storage_budget.sample_storage_footprint

        def slow_scan(root):
            scan_entered.set()
            release_scan.wait()
            return sample(root)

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
        with patch.object(storage_budget, 'sample_storage_footprint', side_effect=slow_scan) as scan, \
                patch.object(self.operations, '_execute_owned', return_value=self.run) as owned, \
                patch('modport.desktop_driver.read_driver_observation_readonly', side_effect=fake_obs):
            worker = threading.Thread(target=execute, daemon=True)
            worker.start()
            try:
                self.assertTrue(scan_entered.wait(5), 'execute did not reach storage admission')
                self.assertTrue(is_driver_lease_held(self.root), 'slow admission hid the driver lease')
                marker = PersistentSupervisor(self.store)._wait_entry(
                    self.instance, 'driver', requested_at=requested_at)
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
        def rejected_scan(root):
            self.assertTrue(is_driver_lease_held(root))
            raise storage_budget.StorageBudgetError('footprint rejected')

        with patch.object(storage_budget, 'sample_storage_footprint', side_effect=rejected_scan), \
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

from modport.platform_runtime import process_birth

from modport.run_monitor import pid_namespace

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

from modport.watchdog_events import notifications, observe_useful_progress_windows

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
                                    "path": ".modport/out/platform-manifest.json",
                                    "content": '{"skill_id": "platform-skill", "rules": []}\n',
                                },
                            ),
                            ToolCallRequest(
                                id="tc-2",
                                name="file_write",
                                arguments={
                                    "path": ".modport/out/platform-skill/SKILL.md",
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
            handlers.pop("platform_diff", None)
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
            self.assertEqual("succeeded", res.snapshot["tasks"]["platform_diff"]["attempts"][-1]["state"])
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

    def test_read_sdk_token_budget_schema2_and_useful_progress_windows(self):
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
                    text='{"summary_written": true}',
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

                app.ask(
                    "background",
                    {"source": {"source_commit": "a" * 40, "file_count": 1}},
                    request_id="r-bp-1:background:1",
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
                    "background",
                    {"source": {"source_commit": "a" * 40, "file_count": 1}},
                    request_id="r-bp-1:background:2",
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
                        "background",
                        {"source": {"source_commit": "a" * 40, "file_count": 1}},
                        request_id="r-bp-1:background:3",
                        parent_budget_scope_id="run:r-bp-1",
                        root_run_id="r-bp-1",
                        workspace=ws_agent,
                        timeout=30.0,
                    )
            finally:
                app.close()

            ephem_ws = root / ".modport/sdk/.sdk/workspaces/w1/workspace"
            ephem_ws.mkdir(parents=True, exist_ok=True)
            (ephem_ws / "File.java").write_text("class File {}\n", encoding="utf-8")
            exec_id = "r-bp-1:coder.main:1"
            snap = {
                "generation": 1,
                "tasks": {
                    "coder.main": {
                        "attempts": [{
                            "generation": 1,
                            "state": "running",
                            "command": {
                                "execution_id": exec_id,
                                "payload": {
                                    "run_id": "r-bp-1",
                                    "task_id": "coder.main",
                                    "stage_id": "coder",
                                    "command_id": exec_id,
                                    "run_dir": str(root),
                                },
                            },
                        }],
                    },
                },
            }
            t0 = 1_800_000_000.0
            self.assertEqual([], observe_useful_progress_windows(root, header, snap, now=t0))
            self.assertEqual([], observe_useful_progress_windows(root, header, snap, now=t0 + 601.0))
            self.assertEqual([], observe_useful_progress_windows(root, header, snap, now=t0 + 1202.0))
            emitted = observe_useful_progress_windows(root, header, snap, now=t0 + 1803.0)
            self.assertEqual(1, len(emitted))
            self.assertEqual("no_useful_progress", emitted[0]["kind"])
            self.assertEqual(1, len(list(notifications(root, "r-bp-1"))))

            (ephem_ws / "File.java").write_text("class File { int progressed = 1; }\n", encoding="utf-8")
            self.assertEqual([], observe_useful_progress_windows(root, header, snap, now=t0 + 2404.0))
            state_doc = json.loads((root / "artifacts" / "watchdog" / "r-bp-1" / "progress-windows.json").read_text(encoding="utf-8"))
            self.assertEqual(0, state_doc["executions"][exec_id]["stagnant_windows"])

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


# --- Source: test_missing_worker_cleanup.py ---
import copy

import errno

import json

import math

import os

from pathlib import Path

import subprocess

import sys

import tempfile

import time

from types import SimpleNamespace

import unittest

from unittest.mock import patch

from modport import interrupted_execution

from modport.evidence import atomic_json

from modport.execution_budget import BudgetEnvelope, sample_clock

from modport.run_monitor import pid_namespace

class MissingWorkerCleanupTests(unittest.TestCase):
    def setUp(self):
        self.namespace = pid_namespace()
        if not interrupted_execution._proc_mount_matches_namespace(self.namespace):
            self.skipTest('Current procfs does not expose the launch PID namespace')
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'runs' / ('desktop-' + 'b' * 32)
        self.root.mkdir(parents=True)
        self.header = {'run_id': 'current-cancelled-run'}
        self.execution = SimpleNamespace(execution_id='exact-author', attempt=1, fence=1)
        self.identity = {'execution_id': self.execution.execution_id, 'attempt': 1, 'fence': 1}
        self.boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        self.ticks = os.sysconf('SC_CLK_TCK')
        self.unit = 'modport-' + self.root.name + '.service'
        registrations = {}
        for role in ('driver', 'supervisor', 'worker'):
            process = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'],
                                       stdin=subprocess.PIPE)
            try:
                fields = Path(f'/proc/{process.pid}/stat').read_bytes().rsplit(b')', 1)[1].split()
                registrations[role] = {'pid': process.pid, 'role': role,
                    'namespace': self.namespace, 'source': 'same-sdk-driver-source',
                    'birth_identity': {'pid': process.pid, 'namespace': self.namespace,
                                       'start_ticks': int(fields[19])}}
                if role == 'driver':
                    registration = registrations[role]
                    birth = f"{self.boot}:{registration['birth_identity']['start_ticks']}"
                    self.start_path = interrupted_execution.host_start_receipt_path(
                        self.root, self.header['run_id'], self.boot, process.pid, int(fields[19]))
                    atomic_json(self.start_path, {
                        'schema': 'modport.host-driver-start.v1', 'run_id': self.header['run_id'],
                        'instance': self.root.name, 'unit': self.unit, 'boot_id': self.boot,
                        'registration': registration, 'observed_birth': birth,
                        'driver_marker': {'instance': self.root.name,
                            'execution_run_id': self.header['run_id'], 'pid': process.pid,
                            'pid_namespace': self.namespace, 'birth': birth},
                        'facts': {'MainPID': str(process.pid), 'ExecMainPID': str(process.pid),
                            'ActiveState': 'active', 'SubState': 'running', 'KillMode': 'control-group',
                            'ControlGroup': '/system.slice/' + self.unit,
                            'InvocationID': 'exact-service-invocation',
                            'ExecMainStartTimestampMonotonic': str(int(fields[19]) * 1_000_000 // self.ticks)},
                        'captured_monotonic_us': time.monotonic_ns() // 1000,
                        'captured_at': time.time()})
            finally:
                process.stdin.close()
                process.wait(timeout=5)
        self.registration = registrations['driver']
        self.worker = registrations['worker']
        self.processes = [{**self.identity, 'process_id': role, 'registration': registrations[role],
                           'state': 'unknown', 'unknown_reason': 'observation_stale'}
                          for role in ('driver', 'supervisor')]
        checkpoint = sample_clock()
        self.assertEqual('linux-boot:' + self.boot, checkpoint.domain_id)
        self.observation = {'identity': dict(self.identity), 'current': True,
            'complete': False, 'collection_gaps': 16, 'processes': self.processes,
            'diagnostics': {'notes': [{'identity': dict(self.identity), 'phase': 'worker_ready',
                'evidence': {'worker_pid': self.worker['pid'],
                    'observed_budget_envelope': BudgetEnvelope((), checkpoint).to_dict()}}]}}
        self.unit = 'modport-' + self.root.name + '.service'
        archive = self.root.parent.parent / 'supervision' / self.unit
        archive.parent.mkdir()
        archive.write_text('[Service]\nKillMode=control-group\n'
            f'ExecStart=python3 -m modport.desktop_driver --data-root "{self.root.parent.parent}" '
            f'--instance {self.root.name}\n')
        self.facts = {'ActiveState': 'inactive', 'SubState': 'dead', 'ControlGroup': '',
                      'MainPID': '0', 'ExecMainPID': '0', 'KillMode': '',
                      'ExecMainStartTimestampMonotonic': '0',
                      'ExecMainExitTimestampMonotonic': '0', 'InvocationID': ''}
        started = self.registration['birth_identity']['start_ticks'] * 1_000_000 // self.ticks + 1
        stopped = math.ceil(checkpoint.elapsed_at * 1_000_000) + 1_000_000
        self.events = [{'_BOOT_ID': self.boot.replace('-', ''), '_PID': '1', 'UNIT': self.unit,
            'INVOCATION_ID': 'exact-service-invocation', 'JOB_RESULT': 'done', 'JOB_TYPE': kind,
            '__MONOTONIC_TIMESTAMP': str(stamp), 'JOB_ID': str(index)}
            for index, (kind, stamp) in enumerate((('start', started), ('stop', stopped)))]

    def inspect(self, observation=None, events=None):
        observation = self.observation if observation is None else observation
        events = self.events if events is None else events
        def execute(argv, **kwargs):
            self.assertIn(argv[0], ('systemctl', 'journalctl'))
            output = ('\n'.join(json.dumps(event) for event in events) if argv[0] == 'journalctl'
                      else '\n'.join(f'{key}={value}' for key, value in self.facts.items()))
            return subprocess.CompletedProcess(argv, 0, output, '')
        with patch.object(interrupted_execution.subprocess, 'run', side_effect=execute):
            return interrupted_execution._stopped_host_cleanup(self.root, self.header,
                self.registration, processes=observation['processes'], execution=self.execution,
                observation=observation)

    def test_exact_observed_ready_and_later_journal_stop_prove_only_host_cleanup(self):
        self.assertFalse(interrupted_execution._registered_tree_dead(self.processes, self.execution))
        proof = self.inspect()
        self.assertIsNotNone(proof)
        self.assertEqual('persistent_host_supervisor_journal_stop_job_done', proof['source'])
        self.assertEqual('confirmed', proof['state'])
        self.assertEqual('unknown', proof['sdk_cleanup_status'])
        self.assertEqual(self.worker['pid'], proof['missing_worker_ready']['worker_pid'])
        self.assertEqual({'driver', 'supervisor'},
                         set(proof['missing_worker_ready']['registered_processes']))
        self.assertEqual({'driver', 'supervisor'},
                         {row['process_id'] for row in proof['registered_processes']})
        duplicate = copy.deepcopy(self.observation)
        duplicate['diagnostics']['notes'].append(copy.deepcopy(duplicate['diagnostics']['notes'][0]))
        self.assertIsNotNone(self.inspect(duplicate))
        for field in ('worker_pid', 'checkpoint', 'missing_checkpoint'):
            with self.subTest(conflicting_ready=field):
                conflicting = copy.deepcopy(duplicate)
                later = conflicting['diagnostics']['notes'][1]['evidence']
                if field == 'worker_pid':
                    later['worker_pid'] = os.getpid()
                elif field == 'checkpoint':
                    later['observed_budget_envelope']['checkpoint']['elapsed_at'] += .001
                else:
                    later.pop('observed_budget_envelope')
                self.assertIsNone(self.inspect(conflicting))

    def test_identity_boot_namespace_ready_and_worker_registration_boundaries(self):
        def note(value):
            return value['diagnostics']['notes'][0]
        def checkpoint(value):
            return note(value)['evidence']['observed_budget_envelope']['checkpoint']
        def supervisor(value):
            return next(row['registration'] for row in value['processes']
                        if row['process_id'] == 'supervisor')
        mutations = {
            'wrong_execution': lambda value: note(value)['identity'].update(execution_id='other-author'),
            'wrong_attempt': lambda value: note(value)['identity'].update(attempt=2),
            'wrong_fence': lambda value: note(value)['identity'].update(fence=2),
            'wrong_boot': lambda value: checkpoint(value).update(
                domain_id='linux-boot:11111111-1111-1111-1111-111111111111'),
            'wrong_namespace': lambda value: supervisor(value).update(namespace='pid:[other]'),
            'different_source': lambda value: supervisor(value).update(source='other-sdk-driver'),
            'no_ready': lambda value: value['diagnostics'].update(notes=[]),
            'truncated_ready': lambda value: note(value).update(truncated=True),
            'live_worker_pid': lambda value: note(value)['evidence'].update(worker_pid=os.getpid()),
            'registered_worker': lambda value: value['processes'].append({**self.identity,
                'process_id': 'worker', 'registration': copy.deepcopy(self.worker)}),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                observation = copy.deepcopy(self.observation)
                mutate(observation)
                # Existing complete registered-tree proof remains independent;
                # the missing-registration supplement must reject this case.
                if label == 'registered_worker':
                    self.assertIsNone(interrupted_execution._missing_worker_ready_cleanup(
                        observation, self.execution))
                else:
                    self.assertIsNone(self.inspect(observation))

    def test_prior_stop_or_different_invocation_does_not_contain_later_worker(self):
        events = copy.deepcopy(self.events)
        checkpoint = self.observation['diagnostics']['notes'][0]['evidence'][
            'observed_budget_envelope']['checkpoint']
        events[1]['__MONOTONIC_TIMESTAMP'] = str(math.floor(checkpoint['elapsed_at'] * 1_000_000) - 1)
        self.assertIsNone(self.inspect(events=events))
        events = copy.deepcopy(self.events)
        events[1]['INVOCATION_ID'] = 'other-invocation'
        self.assertIsNone(self.inspect(events=events))

    def test_inaccessible_worker_and_missing_journal_leave_cleanup_unknown(self):
        with patch.object(interrupted_execution.os, 'kill',
                          side_effect=PermissionError(errno.EPERM, 'inaccessible')):
            self.assertIsNone(self.inspect())
        self.assertIsNone(self.inspect(events=[]))
        self.start_path.unlink()
        self.assertIsNone(self.inspect(), 'journal timing without a direct native binding is insufficient')

if __name__ == '__main__':
    unittest.main()
