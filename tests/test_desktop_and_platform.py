"""Desktop driver, i18n, workspace preparation/backend, host candidate, and platform runtime tests."""
# --- Source: test_desktop_driver.py ---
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
import uuid

from unittest.mock import patch

from modport.desktop_driver import (PersistentSupervisor, _result_marker, _scheduler_exit_code,
                                    restore_host_environment, save_host_environment)

from modport.desktop_state import DesktopState

from modport.evidence import atomic_json

from modport.interrupted_execution import host_stop_receipt_proof

from modport.platform_runtime import pid_namespace, process_birth

from modport.storage_budget import MIB, StoragePolicy

class DesktopDriverResultTests(unittest.TestCase):
    def test_sdk_recovery_wait_cannot_disable_persistent_restart(self):
        for wait_id, payload in (
                ('recovery:execution-1:4', {'execution_id': 'execution-1'}),
                ('startup-recovery:execution-1', {'kind': 'startup_recovery_required'})):
            with self.subTest(wait_id=wait_id):
                marker = _result_marker({'state': 'running', 'waits': {
                    wait_id: {'state': 'open', 'payload': payload}}})
                self.assertEqual(marker['state'], 'waiting')
                self.assertEqual(marker['exit_classification'], 'recovery_required')
                self.assertEqual(marker['exit_code'], 1)
                self.assertEqual(_scheduler_exit_code(marker['exit_code'], platform_name='Windows'), 1)

    def test_external_prerequisite_wait_does_not_request_restart(self):
        marker = _result_marker({'state': 'running', 'waits': {
            'prerequisite': {'state': 'open', 'payload': {'kind': 'external_prerequisite'}}}})
        self.assertEqual(marker['exit_classification'], 'coordination')
        self.assertEqual(marker['exit_code'], 78)
        self.assertEqual(_scheduler_exit_code(marker['exit_code'], platform_name='Windows'), 0)

    def test_terminal_outcome_overrides_historical_recovery_wait(self):
        marker = _result_marker({'state': 'cancelled', 'waits': {
            'recovery:execution-1': {'state': 'open'}}})
        self.assertEqual(marker['state'], 'terminal')
        self.assertEqual(marker['exit_code'], 78)

class DesktopDriverLaunchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = DesktopState(temporary.name)
        self.instance = 'desktop-' + 'c' * 32
        self.root = self.store.run_dir(self.instance)
        self.root.mkdir()
        self.store.register(self.instance, 'driver-entry')
        atomic_json(self.root / 'run.json', {'run_id': 'current-run'})
        self.marker = {'instance': self.instance, 'execution_run_id': 'current-run',
            'pid': os.getpid(), 'birth': process_birth(os.getpid()), 'state': 'running', 'at': 1}
        self.obs = {
            'run_id': 'current-run', 'status': 'running', 'lease_held': True,
            'driver_history': {'pid': os.getpid(), 'birth': self.marker['birth'], 'acquired_at': 0.0, 'driver_epoch': 1},
        }

    def test_linux_launch_waits_for_fresh_driver_health_before_service_state(self):
        calls = []
        def refresh(_):
            self.obs['driver_history']['acquired_at'] = time.time()
        def execute(argv, **kwargs):
            calls.append(argv)
            if 'is-active' in argv:
                self.assertGreater(self.obs['driver_history']['acquired_at'], 1)
            return subprocess.CompletedProcess(argv, 0, 'active\n' if 'is-active' in argv else '', '')
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=execute)
        with patch('modport.desktop_driver.read_driver_observation_readonly', side_effect=lambda *_: dict(self.obs, driver_history=dict(self.obs['driver_history']))), \
                patch('modport.desktop_driver.time.sleep', side_effect=refresh):
            result = supervisor._launch_service(self.instance, supervised=False)
        self.assertEqual(result['driver_state'], 'running')
        self.assertEqual(sum('is-active' in call for call in calls), 1)

    def test_launch_does_not_accept_stale_health_or_another_run_marker(self):
        supervisor = PersistentSupervisor(self.store, platform_name='Linux')
        stale_obs = {
            'run_id': 'current-run', 'status': 'running', 'lease_held': True,
            'driver_history': {'pid': os.getpid(), 'birth': self.marker['birth'], 'acquired_at': 1.0, 'driver_epoch': 1},
        }
        unheld_obs = {
            'run_id': 'current-run', 'status': 'running', 'lease_held': False,
            'driver_history': {'pid': os.getpid(), 'birth': self.marker['birth'], 'acquired_at': 100.0, 'driver_epoch': 1},
        }
        for obs in (stale_obs, unheld_obs):
            with self.subTest(obs=obs):
                with patch('modport.desktop_driver.read_driver_observation_readonly', return_value=obs), \
                        patch('modport.desktop_driver.time.monotonic', side_effect=[0, 0, 13]), \
                        patch('modport.desktop_driver.time.sleep'):
                    with self.assertRaisesRegex(RuntimeError, 'entry was not observed'):
                        supervisor._wait_entry(self.instance, requested_at=50)

    def test_storage_policy_survives_private_service_environment_handoff(self):
        settings = {
            'MODPORT_SDK_STORAGE_LIMIT_MIB': '2048',
            'MODPORT_SDK_STORAGE_SAFETY_MIB': '128',
            'MODPORT_RUN_STORAGE_LIMIT_MIB': '131072',
            'MODPORT_STORAGE_MIN_FREE_MIB': '3072',
        }
        with patch.dict(os.environ, {}, clear=True):
            snapshot = save_host_environment(self.store, self.instance,
                {**settings, 'AWS_SECRET_ACCESS_KEY': 'unrelated-private-value'})
            saved = json.loads(snapshot.read_text())
            self.assertEqual(settings, saved)
            self.assertNotIn('AWS_SECRET_ACCESS_KEY', saved)
            # A durable service starts with its own environment. Restoration
            # must use the serialized host snapshot, not inherited settings.
            os.environ.update({key: '1' for key in settings})
            restore_host_environment(self.store, self.instance)
            policy = StoragePolicy.from_env()
            self.assertEqual(2048 * MIB, policy.sdk_limit_bytes)
            self.assertEqual(128 * MIB, policy.sdk_safety_bytes)
            self.assertEqual(131072 * MIB, policy.run_soft_limit_bytes)
            self.assertEqual(3072 * MIB, policy.min_free_bytes)
            os.environ['MODPORT_SDK_STORAGE_LIMIT_MIB'] = 'unlimited'
            with self.assertRaisesRegex(ValueError, 'positive decimal MiB'):
                StoragePolicy.from_env()

@unittest.skipUnless(os.name == 'posix' and Path('/proc/sys/kernel/random/boot_id').exists(), 'Linux birth-time identity check')
class HostDriverStopTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = DesktopState(Path(temporary.name))
        self.instance = 'desktop-' + 'a' * 32
        self.root = self.store.run_dir(self.instance)
        self.root.mkdir()
        self.store.register(self.instance, 'host-stop-fixture')
        self.header = {'run_id': 'frozen-run'}
        atomic_json(self.root / 'run.json', self.header)
        self.boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        self.child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        def cleanup_child():
            if self.child.poll() is None:
                self.child.terminate()
            self.child.wait(timeout=5)
        self.addCleanup(cleanup_child)
        birth = process_birth(self.child.pid)
        self.assertIsNotNone(birth)
        self.ticks = int(birth.rsplit(':', 1)[1])
        self.started = self.ticks * 1_000_000 // os.sysconf('SC_CLK_TCK') + 21000
        time.sleep(max(0, (self.started - time.monotonic_ns() // 1000) / 1_000_000))
        self.registration = {'pid': self.child.pid, 'namespace': pid_namespace(),
            'birth_identity': {'pid': self.child.pid, 'namespace': pid_namespace(), 'start_ticks': self.ticks}}
        self.execution = SimpleNamespace(execution_id='execution', attempt=1, fence=1)
        self.processes = [{'execution_id': 'execution', 'attempt': 1, 'fence': 1, 'process_id': role,
                           'registration': copy.deepcopy(self.registration)}
                          for role in ('driver', 'supervisor', 'worker')]
        self.marker = {'instance': self.instance, 'execution_run_id': self.header['run_id'],
            'pid': self.child.pid, 'pid_namespace': pid_namespace(), 'birth': birth}
        self._active_driver_history = {
            'pid': self.child.pid, 'start_ticks': self.ticks, 'boot_id': self.boot,
            'pid_namespace': pid_namespace(), 'birth': birth, 'driver_epoch': 1, 'acquired_at': time.time(),
        }
        obs_patcher = patch(
            'modport.desktop_driver.read_driver_observation_readonly',
            side_effect=lambda *_: {
                'run_id': self.header['run_id'], 'status': 'running', 'lease_held': True,
                'driver_history': dict(self._active_driver_history),
            },
        )
        obs_patcher.start()
        self.addCleanup(obs_patcher.stop)
        self.unit = f'modport-{self.instance}.service'
        archive = self.store.root / 'supervision' / self.unit
        archive.parent.mkdir()
        archive.write_text('[Service]\nKillMode=control-group\n'
            f'ExecStart=python3 -m modport.desktop_driver --data-root "{self.store.root}" --instance {self.instance}\n')
        self.before = {'LoadState': 'loaded', 'ControlPID': '0',
            'MainPID': str(self.child.pid), 'ExecMainPID': str(self.child.pid), 'ActiveState': 'active',
            'SubState': 'running', 'KillMode': 'control-group',
            'ControlGroup': '/system.slice/' + self.unit,
            'ExecMainStartTimestampMonotonic': str(self.started), 'ExecMainExitTimestampMonotonic': '0',
            'InvocationID': 'exact-invocation'}
        self.after = {**self.before, 'MainPID': '0', 'ActiveState': 'inactive', 'SubState': 'dead',
            'ControlGroup': '', 'ExecMainExitTimestampMonotonic': str(self.started + 1000000)}

    def test_stop_retains_bound_containment_before_unlink_and_reader_survives_unload(self):
        calls = []
        unloaded = False
        def execute(argv, **kwargs):
            nonlocal unloaded
            calls.append(argv)
            if 'show' in argv:
                facts = ({'LoadState': 'not-found', 'ActiveState': 'inactive',
                    'SubState': 'dead', 'MainPID': '0', 'ControlPID': '0'} if unloaded else
                    self.after if any('stop' in call for call in calls) else self.before)
                output = '\n'.join(f'{key}={value}' for key, value in facts.items())
            else:
                output = ''
            if 'disable' in argv:
                self.assertTrue(list((self.root / 'artifacts/monitor/host-driver-stops').rglob('*.json')))
                unloaded = True
            if unloaded and 'stop' in argv:
                return subprocess.CompletedProcess(argv, 5, '', f'Unit {self.unit} not loaded.')
            return subprocess.CompletedProcess(argv, 0, output, '')
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=execute)
        result = supervisor.stop_driver(self.instance)
        self.assertEqual(result['host_cleanup']['status'], 'confirmed')
        stop_record = json.loads(next((self.root / 'artifacts/monitor/host-driver-stops').rglob('*.json')).read_text())
        self.assertEqual(self.marker['birth'], stop_record['observed_birth'])
        self.assertGreaterEqual(stop_record['captured_monotonic_us'], self.started)
        for field, replacement in (('observed_birth', None), ('observed_birth', 'other-birth'),
                                   ('captured_monotonic_us', self.started - 1)):
            with self.subTest(field=field, replacement=replacement):
                invalid = {**stop_record, field: replacement}
                self.assertIsNone(host_stop_receipt_proof(self.root, self.header, self.registration, invalid))
        actions = [next(action for action in ('show', 'stop', 'disable') if action in call) for call in calls]
        self.assertEqual(actions, ['show', 'show', 'stop', 'show', 'disable'])
        path = next((self.root / 'artifacts/monitor/host-driver-stops').rglob('*.json'))
        original_record = path.read_bytes()
        calls.clear()
        repeated = supervisor.stop_driver(self.instance)
        self.assertEqual(result, repeated)
        self.assertEqual('unknown', repeated['host_cleanup']['sdk_cleanup_status'])
        self.assertEqual(original_record, path.read_bytes())
        self.assertEqual(1, len(calls))
        self.assertIn('show', calls[0])

    def test_unconfirmed_stop_preserves_unknown_and_does_not_prevent_disable(self):
        self.after['MainPID'] = str(self.child.pid)
        calls = []
        def execute(argv, **kwargs):
            calls.append(argv)
            facts = self.after if any('stop' in call for call in calls) else self.before
            output = '\n'.join(f'{key}={value}' for key, value in facts.items()) if 'show' in argv else ''
            return subprocess.CompletedProcess(argv, 0, output, '')
        result = PersistentSupervisor(self.store, platform_name='Linux', execute=execute).stop_driver(self.instance)
        self.assertEqual(result['host_cleanup']['status'], 'unknown')
        self.assertIn('disable', calls[-1])
        self.assertFalse(list((self.root / 'artifacts/monitor/host-driver-stops').rglob('*.json')))

    def test_unloaded_service_without_receipt_stays_unknown(self):
        calls = []
        def execute(argv, **kwargs):
            calls.append(argv)
            self.assertIn('show', argv)
            return subprocess.CompletedProcess(argv, 0,
                'LoadState=not-found\nActiveState=inactive\nSubState=dead\nMainPID=0\nControlPID=0\n', '')
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=execute)
        identity = supervisor._service_identity(self.instance)
        self.store.update_launch(self.instance, supervisor={'watchdog': identity})
        watchdog = supervisor.suppress_watchdog(self.instance)
        self.assertEqual('suppressed', watchdog['state'])
        result = supervisor.stop_driver(self.instance)
        self.assertEqual('unknown', result['host_cleanup']['status'])
        self.assertNotIn('source', result['host_cleanup'])
        self.assertEqual(1, len(calls))
        self.assertFalse(list((self.root / 'artifacts/monitor/host-driver-stops').rglob('*.json')))

    def test_ambiguous_absence_and_real_stop_or_query_errors_are_preserved(self):
        absent = {'LoadState': 'not-found', 'ActiveState': 'inactive',
            'SubState': 'dead', 'MainPID': '0', 'ControlPID': '0'}
        for facts in (self.before, {**absent, 'ActiveState': 'active'},
                      {key: value for key, value in absent.items() if key != 'ControlPID'}):
            with self.subTest(facts=facts):
                calls = []
                def execute(argv, **kwargs):
                    calls.append(argv)
                    if 'show' in argv:
                        return subprocess.CompletedProcess(argv, 0,
                            '\n'.join(f'{key}={value}' for key, value in facts.items()), '')
                    return subprocess.CompletedProcess(argv, 1, '', 'Access denied by service manager')
                supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=execute)
                with self.assertRaisesRegex(RuntimeError, 'Access denied'):
                    supervisor.stop_driver(self.instance)
                self.assertTrue(any('stop' in call for call in calls))
                self.assertFalse(any('disable' in call for call in calls))
        def query_failure(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, '', 'Failed to connect to bus: Permission denied')
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=query_failure)
        with self.assertRaisesRegex(RuntimeError, 'Failed to connect to bus'):
            supervisor.stop_driver(self.instance)

    def test_stop_context_rejects_absent_changed_birth_and_replaced_marker(self):
        def execute(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0,
                '\n'.join(f'{key}={value}' for key, value in self.before.items()), '')
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=execute)
        original = self.marker['birth']
        for observations in ((None,), ('other-birth',), (original, None), (original, 'other-birth')):
            with self.subTest(observations=observations), \
                    patch('modport.platform_runtime.process_birth', side_effect=observations):
                self.assertIsNone(supervisor._driver_stop_context(self.instance, self.unit))
        def replace_marker(argv, **kwargs):
            self._active_driver_history['pid'] = self.child.pid + 1
            return execute(argv, **kwargs)
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=replace_marker)
        self.assertIsNone(supervisor._driver_stop_context(self.instance, self.unit))

    def test_retain_driver_start_records_confirmed_start_receipt(self):
        def execute(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0,
                '\n'.join(f'{key}={value}' for key, value in self.before.items()), '')
        supervisor = PersistentSupervisor(self.store, platform_name='Linux', execute=execute)
        start_result = supervisor.retain_driver_start(self.instance)
        self.assertEqual('confirmed', start_result['status'])
        self.assertTrue((self.root / start_result['receipt_path']).is_file())


# --- Source: test_desktop_i18n.py ---
from concurrent.futures import ThreadPoolExecutor

import http.client

import json

from pathlib import Path

import tempfile

import threading

import unittest

from unittest.mock import patch

from modport.desktop_i18n import (language_scope, localize_run_display,
                                 normalize_language, owned_display, request_language, t,
                                 git_reason_display, warning_display)

from modport.desktop_service import DesktopApplication, DesktopServer

from modport.workflow import WORKFLOW_VERSION

class _Supervisor:
    def check(self):
        return True, 'systemd persistent service supervision is available'

class DesktopLocalizationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.application = DesktopApplication(Path(self.temporary.name), supervisor=_Supervisor())
        self.server = DesktopServer(('127.0.0.1', 0), self.application, 'a' * 64)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01})
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.temporary.cleanup()

    def request(self, locale, *, method='GET', path='/api/bootstrap', body=None, authenticated=True):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_address[1], timeout=3)
        headers = {'Accept-Language': locale}
        if authenticated:
            headers['Authorization'] = 'Bearer ' + 'a' * 64
        if body is not None:
            headers['Content-Type'] = 'application/json'
        try:
            connection.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_authenticated_concurrent_requests_have_isolated_labels_and_fixed_identity(self):
        languages = ['en', 'zh-CN'] * 4
        with patch('modport.desktop_service.shutil.which', return_value=None):
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(self.request, languages))
        for locale, (code, response) in zip(languages, results):
            self.assertEqual(code, 200)
            self.assertEqual(response['workflow_version'], WORKFLOW_VERSION)
            self.assertEqual(response['roles'][0]['id'], 'default')
            self.assertEqual(response['roles'][0]['label'], 'Default tasks' if locale == 'en' else '默认任务')
            checks = {check['id']: check for check in response['environment']['checks']}
            self.assertNotIn('sdk', checks)
            self.assertNotIn('agent_runtime', checks)
            self.assertEqual(checks['supervisor']['detail'], 'systemd persistent service supervision is available' if locale == 'en' else 'systemd 持久服务监督可用')
            self.assertEqual(checks['workspace']['label'], 'Separate instance directories' if locale == 'en' else '独立实例目录')
            self.assertEqual(checks['workspace']['action'], 'prepare_workspace')

    def test_create_operation_validation_precedes_allocation_in_both_languages(self):
        for locale, expected in (('en', 'valid operation_id'), ('zh-CN', '有效的 operation_id')):
            for body in ({'project_name': 'Test'}, {'project_name': 'Test', 'operation_id': 'invalid'}):
                code, response = self.request(locale, method='POST', path='/api/runs', body=body)
                self.assertEqual(code, 400)
                self.assertIn(expected, response['error'])

    def test_validation_authentication_and_unsupported_language_fallback(self):
        english = self.request('fr-FR', method='POST', path='/api/runs', body={})
        chinese = self.request('zh-Hant', method='POST', path='/api/runs', body={})
        self.assertEqual(english, (400, {'error': 'The project name must contain 1–120 characters.'}))
        self.assertEqual(chinese, (400, {'error': '项目名称须包含 1–120 个字符。'}))
        self.assertEqual(self.request('en', authenticated=False), (401, {'error': 'Application authentication required'}))
        self.assertEqual(self.request('zh-CN', authenticated=False), (401, {'error': '需要应用身份认证'}))
        self.assertEqual(self.request('zh-CN', method='POST', path='/api/model-settings', body={}), (400, {'error': '模型设置字段无效'}))
        self.assertEqual(self.request('en', method='POST', path='/api/local-source', body={'path': 'relative'}), (400, {'error': 'The local source folder must use an absolute path.'}))

    def test_raw_external_errors_and_user_model_data_are_preserved(self):
        def failure(*args):
            raise ValueError('项目名称须包含 1–120 个字符。')
        with patch.object(self.application, 'request', side_effect=failure):
            self.assertEqual(self.request('en'), (400, {'error': '项目名称须包含 1–120 个字符。'}))
        raw = {'project_name': '准备', 'messages': [{'content': '准备', 'reply': 'Testing'}],
               'stages': {'preparation': {'label': 'Preparation', 'state': 'running', 'items': [
                   {'id': 'model-task', 'label': 'source', 'detail': '准备', 'state': 'failed', 'stage_id': 'source', 'label_is_stage': False},
                   {'id': 'host-stage', 'label': 'source', 'detail': 'raw source diagnostics', 'state': 'failed', 'stage_id': 'source', 'label_is_stage': True},
                   {'id': 'future-stage', 'label': 'unknown stage', 'stage_id': 'unknown_stage', 'label_is_stage': True}]}}}
        with language_scope('zh-CN'):
            result = localize_run_display(raw)
        self.assertEqual(result['stages']['preparation']['label'], '准备')
        self.assertEqual(result['messages'], raw['messages'])
        self.assertEqual(result['stages']['preparation']['items'][0], raw['stages']['preparation']['items'][0])
        self.assertEqual(result['stages']['preparation']['items'][1]['label'], '源码读取')
        self.assertEqual(result['stages']['preparation']['items'][1]['detail'], 'raw source diagnostics')
        self.assertEqual(result['stages']['preparation']['items'][2], raw['stages']['preparation']['items'][2])
        self.assertEqual(result['project_name'], raw['project_name'])
        self.assertEqual(raw['stages']['preparation']['label'], 'Preparation')

    def test_interpolated_literals_and_language_negotiation(self):
        for locale in ['zh', 'zh-HK', 'zh_Hant']:
            self.assertEqual(normalize_language(locale), 'zh-CN')
        self.assertEqual(request_language('en;q=.3, zh-CN;q=.9'), 'zh-CN')
        self.assertEqual(request_language('fr-FR, zh-CN;q=.5'), 'en')
        self.assertEqual(request_language('zh;q=0, en'), 'en')
        with language_scope('en'):
            self.assertEqual(owned_display('版本声明文件 目录/{user}.gradle 超出读取上限，请手动确认版本。'),
                             'Version declaration file 目录/{user}.gradle exceeds the read limit. Confirm the versions manually.')
            self.assertEqual(t('无法读取远程仓库：{detail}', detail='原文 {user}'), 'Could not read the remote repository: 原文 {user}')
            self.assertEqual(owned_display('arbitrary 原文 {user}'), 'arbitrary 原文 {user}')

    def test_known_git_reason_exposes_languages_while_raw_errors_remain_raw(self):
        reason = 'Git 工作区包含未提交修改或未跟踪文件；请先保存并提交，或选择复制/直接模式。'
        with language_scope('en'):
            result = git_reason_display({'reason': reason, 'dirty': True, 'can_branch': False})
            self.assertEqual(result['reason_translations']['zh-CN'], reason)
            self.assertEqual(result['reason_translations']['en'], result['reason'])
            self.assertEqual(result['dirty'], True)
            self.assertEqual(result['can_branch'], False)
            raw = {'reason': '无法安全检查 Git 仓库：fatal: 原始工具输出', 'can_branch': False}
            self.assertEqual(git_reason_display(raw), raw)

    def test_multiline_launch_diagnostics_do_not_translate_matching_catalog_text(self):
        raw = 'external diagnostic\n项目名称须包含 1–120 个字符。'
        notice = '持久监督器启动失败：' + raw
        value = {'stages': {}, 'notice': notice, '_desktop_notice_parts': [
            {'kind': 'launch_error', 'text': notice},
            {'kind': 'framework', 'text': '执行已完成；行为验收仍未验证。'}]}
        with language_scope('en'):
            result = localize_run_display(value)
        self.assertEqual(result['notice'], 'The persistent supervisor could not start: ' + raw +
                         '\nExecution is complete; behavior acceptance remains unverified.')
        self.assertNotIn('_desktop_notice_parts', result)
        self.assertEqual(value['notice'], notice)

    def test_inspection_warning_languages_are_available_without_reinspection(self):
        messages = ['未能可靠识别源 Minecraft 版本，请手动填写。', 'raw warning 原文 {literal}']
        with language_scope('en'):
            result = warning_display(messages)
        self.assertEqual(result['warnings'], result['warnings_translations']['en'])
        self.assertEqual(result['warnings_translations']['zh-CN'], messages)
        self.assertEqual(result['warnings_translations']['en'][1], messages[1])
        self.assertEqual(messages[0], '未能可靠识别源 Minecraft 版本，请手动填写。')


# --- Source: test_desktop_integration_safety.py ---
import json

import http.client

from pathlib import Path

import tempfile

import threading

import time

import unittest

from unittest.mock import patch

from modport.desktop_state import publish_snapshot_safely

from modport.desktop_service import DesktopServer

from modport.windows_build import _materialize_runtime

class DesktopIntegrationSafetyTests(unittest.TestCase):
    def test_service_shutdown_drains_accepted_request_after_disconnect(self):
        entered, release, completed = threading.Event(), threading.Event(), threading.Event()
        class Application:
            def request(self, method, path, body):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('test request was not released')
                completed.set()
                return {'completed': True}
        server = DesktopServer(('127.0.0.1', 0), Application(), 'a' * 64)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        connection = http.client.HTTPConnection(*server.server_address, timeout=2)
        try:
            connection.request('POST', '/api/runs', '{}', {'Authorization': 'Bearer ' + 'a' * 64, 'Content-Type': 'application/json'})
            self.assertTrue(entered.wait(2))
            connection.close()
            server.shutdown()
            closed = threading.Event()
            def close():
                server.server_close()
                closed.set()
            closing = threading.Thread(target=close)
            closing.start()
            self.assertFalse(closed.wait(.1))
            release.set()
            self.assertTrue(closed.wait(2))
            self.assertTrue(completed.is_set())
            closing.join()
        finally:
            release.set()
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join()

    def test_projection_failure_records_diagnostic_without_escaping(self):
        import warnings
        header = {'run_dir': '/tmp/unused-projection-test', 'run_id': 'desktop-test'}
        with patch('modport.desktop_state.publish_snapshot', side_effect=OSError('disk unavailable')), \
             warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            publish_snapshot_safely(header, {'revision': 3})
        self.assertTrue(any('disk unavailable' in str(w.message) for w in caught))

    def test_runtime_copy_owns_files_and_reuses_published_source_navigation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'installed-runtime'
            (source / 'bin').mkdir(parents=True)
            (source / 'bin' / 'java.exe').write_text('runtime fixture')
            installed = _materialize_runtime(root / 'instance', source, 'jdk')
            self.assertEqual((installed / 'bin' / 'java.exe').read_text(), 'runtime fixture')
            self.assertNotEqual((installed / 'bin' / 'java.exe').stat().st_ino,
                                (source / 'bin' / 'java.exe').stat().st_ino)
            self.assertEqual(installed, _materialize_runtime(root / 'instance', source, 'jdk'))

    def test_runtime_copy_rejects_redirects_before_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'runtime'
            source.mkdir()
            (source / 'redirect').symlink_to(root)
            with self.assertRaises((OSError, ValueError)):
                _materialize_runtime(root / 'instance', source, 'jdk')
            self.assertFalse((root / 'instance' / 'toolchains' / 'native-runtimes' / 'runtimes.json').exists())


# --- Source: test_desktop_local_source.py ---
import json

import os

from pathlib import Path

import shutil

import stat

import subprocess

import tempfile

import unittest

from unittest.mock import patch

from modport.desktop_local_source import inspect_local_source, prepare_local_source

@unittest.skipUnless(shutil.which('git'), 'Git required for local source snapshots')
class DesktopLocalSourceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / '本地项目'
        self.source.mkdir()
        self.application = self.root / 'application'
        self.identity = 'desktop-' + 'a' * 32

    def prepare(self):
        return prepare_local_source(str(self.source), application_root=self.application, snapshot_id=self.identity)

    def git(self, *arguments, cwd=None):
        environment = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
        return subprocess.run(['git', *arguments], cwd=cwd or self.source, env=environment,
                              check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout

    def test_unicode_folder_without_git_inspection_and_frozen_snapshot(self):
        (self.source / 'gradle.properties').write_text('minecraft_version=1.20.1\nmod_id=sample\n')
        (self.source / '当前文件.txt').write_text('尚未提交的内容\n', encoding='utf-8')
        inspection = inspect_local_source(str(self.source), application_root=self.application)
        self.assertEqual(inspection['name'], '本地项目')
        self.assertIn('gradle.properties', inspection['documents'])
        self.assertFalse((self.source / '.git').exists())
        original = {path.name: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode)
                    for path in self.source.iterdir()}
        result = self.prepare()
        snapshot = Path(result['snapshot_path'])
        self.assertEqual(result['source_repository'], snapshot.as_uri())
        self.assertEqual(result['file_count'], 2)
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=snapshot).decode().strip(), result['source_revision'])
        for name, before in original.items():
            actual = self.source / name
            self.assertEqual((actual.read_bytes(), actual.stat().st_mtime_ns, actual.stat().st_mode), before)
        self.assertFalse((self.source / '.git').exists())
        (self.source / '当前文件.txt').write_text('后来修改的内容\n', encoding='utf-8')
        self.assertEqual((snapshot / '当前文件.txt').read_text(), '尚未提交的内容\n')
        with self.assertRaises(ValueError): self.prepare()
        self.assertEqual((snapshot / '当前文件.txt').read_text(), '尚未提交的内容\n')

    def test_dirty_git_ignored_files_executable_and_source_attributes_are_preserved(self):
        self.git('init', '-q')
        self.git('config', 'user.name', 'Local fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        (self.source / 'tracked.txt').write_text('committed\n')
        self.git('add', 'tracked.txt')
        self.git('commit', '-qm', 'fixture')
        original_head = self.git('rev-parse', 'HEAD')
        (self.source / 'tracked.txt').write_text('current dirty content\n')
        (self.source / '.gitignore').write_text('ignored.txt\n')
        (self.source / 'ignored.txt').write_text('current ignored content\n')
        (self.source / 'gradlew').write_bytes(b'#!/bin/sh\r\necho do-not-execute\r\n')
        (self.source / 'gradlew').chmod(0o755)
        # Selected .gitattributes must not normalize the snapshot's current bytes.
        (self.source / '.gitattributes').write_text('* text=auto\n')
        status = self.git('status', '--porcelain=v1', '--untracked-files=all')
        result = self.prepare()
        snapshot = Path(result['snapshot_path'])
        self.assertEqual((snapshot / 'tracked.txt').read_text(), 'current dirty content\n')
        self.assertEqual((snapshot / 'ignored.txt').read_text(), 'current ignored content\n')
        self.assertEqual(self.git('show', 'HEAD:gradlew', cwd=snapshot), (self.source / 'gradlew').read_bytes())
        if os.name != 'nt':
            self.assertTrue((snapshot / 'gradlew').stat().st_mode & stat.S_IXUSR)
            self.assertTrue(self.git('ls-files', '--stage', 'gradlew', cwd=snapshot).startswith(b'100755'))
        self.assertEqual(self.git('rev-parse', 'HEAD'), original_head)
        self.assertEqual(self.git('status', '--porcelain=v1', '--untracked-files=all'), status)

    def test_named_exclusions_do_not_read_sensitive_or_generated_subtrees(self):
        (self.source / 'build.gradle').write_text('// source\n')
        for name in ('.git', '.gradle', 'build', 'out', 'node_modules', '.aws', '.ssh', '.codex', 'host-runtime', 'model-settings'):
            folder = self.source / name
            folder.mkdir()
            (folder / 'marker').write_text('excluded fixture')
        for name in ('.env', '.env.local', 'credentials.json', 'auth.json', '.git-credentials', 'kernel.sqlite3'):
            (self.source / name).write_text('excluded fixture')
        (self.source / '.env.example').write_text('EXAMPLE=\n')
        nested = self.source / 'src'
        nested.mkdir()
        (nested / '.git').mkdir()
        (nested / '.git' / 'marker').write_text('excluded nested fixture')
        result = self.prepare()
        snapshot = Path(result['snapshot_path'])
        selected = self.git('ls-files', cwd=snapshot).decode().splitlines()
        self.assertEqual(set(selected), {'.env.example', 'build.gradle'})
        self.assertEqual(result['excluded_count'], 17)
        self.assertFalse((snapshot / 'src' / '.git').exists())
        self.assertEqual((self.source / 'credentials.json').read_text(), 'excluded fixture')

    def test_common_generated_directories_are_excluded_but_same_named_files_are_kept(self):
        for name in ('run', 'runs', 'logs', '.venv', 'venv', '__pycache__', '.cache', 'target', 'dist'):
            folder = self.source / name
            folder.mkdir()
            (folder / 'marker.txt').write_text('generated fixture')
        (self.source / 'src').mkdir()
        (self.source / 'src' / 'target').write_text('source file named target')
        snapshot = self.prepare()
        self.assertEqual(snapshot['excluded_count'], 9)
        selected = self.git('ls-files', cwd=Path(snapshot['snapshot_path'])).decode().splitlines()
        self.assertEqual(selected, ['src/target'])

    def test_links_and_nonregular_files_fail_without_publishing_or_touching_original(self):
        if os.name == 'nt': self.skipTest('POSIX fixture creation; native Windows reparse checks require a Windows host')
        (self.source / 'source.txt').write_text('source fixture')
        outside = self.root / 'outside.txt'
        outside.write_text('outside fixture')
        link = self.source / 'escape.txt'
        link.symlink_to(outside)
        with self.assertRaises((OSError, ValueError)): self.prepare()
        self.assertEqual(outside.read_text(), 'outside fixture')
        self.assertFalse((self.application / 'source-snapshots' / self.identity).exists())
        self.assertFalse(list((self.application / 'source-snapshots').glob('.staging-*')))
        link.unlink()
        os.mkfifo(self.source / 'pipe')
        with self.assertRaises((OSError, ValueError)): self.prepare()
        self.assertTrue(stat.S_ISFIFO((self.source / 'pipe').stat().st_mode))

    def test_metadata_fifo_is_rejected_without_waiting_for_a_writer(self):
        if os.name == 'nt': self.skipTest('POSIX FIFO fixture')
        os.mkfifo(self.source / 'gradle.properties')
        with self.assertRaises((OSError, ValueError)):
            inspect_local_source(str(self.source), application_root=self.application)

    def test_file_replaced_by_fifo_before_open_is_rejected_without_waiting(self):
        if os.name == 'nt': self.skipTest('POSIX FIFO fixture')
        from modport.desktop_local_source import safe_open as real_safe_open
        original = self.source / 'source.txt'
        original.write_text('source fixture')
        def replace_before_open(root, relative, *arguments, **options):
            if Path(root) == self.source and Path(relative).as_posix() == 'source.txt':
                original.unlink()
                os.mkfifo(original)
            return real_safe_open(root, relative, *arguments, **options)
        with patch('modport.desktop_local_source.safe_open', side_effect=replace_before_open), self.assertRaises((OSError, ValueError)):
            self.prepare()
        self.assertFalse((self.application / 'source-snapshots' / self.identity).exists())

    def test_overlap_broad_paths_limits_and_metadata_link_are_rejected(self):
        with self.assertRaises(ValueError):
            inspect_local_source(str(self.root), application_root=self.root / 'application')
        with self.assertRaises(ValueError):
            inspect_local_source(str(self.source), application_root=self.source / 'application')
        with self.assertRaises(ValueError):
            inspect_local_source(self.source.anchor, application_root=self.application)
        (self.source / 'too-large.txt').write_bytes(b'12345')
        with patch('modport.desktop_local_source.MAX_FILE_BYTES', 4), self.assertRaises(ValueError): self.prepare()
        self.assertFalse((self.application / 'source-snapshots' / self.identity).exists())
        if os.name != 'nt':
            (self.source / 'gradle.properties').symlink_to(self.source / 'too-large.txt')
            with self.assertRaises((OSError, ValueError)):
                inspect_local_source(str(self.source), application_root=self.application)

    def test_host_git_ignores_inherited_config_and_does_not_run_source_hooks(self):
        from modport.desktop_local_source import capture_process as real_capture_process
        (self.source / 'source.txt').write_text('source fixture')
        home = self.root / 'hostile-home'
        home.mkdir()
        hook = home / 'hooks'
        hook.mkdir()
        (hook / 'pre-commit').write_text('#!/bin/sh\nexit 99\n')
        (hook / 'pre-commit').chmod(0o755)
        config = home / 'config'
        config.write_text('[core]\n hooksPath = ' + str(hook) + '\n[commit]\n gpgsign = true\n')
        system_root = os.environ.get('SYSTEMROOT') or os.environ.get('SystemRoot') or '/fixture/systemroot'
        with patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': str(config), 'GIT_CONFIG_COUNT': '1',
                'GIT_CONFIG_KEY_0': 'core.hooksPath', 'GIT_CONFIG_VALUE_0': str(hook),
                'GIT_INDEX_FILE': str(self.source / 'injected-index'), 'SYSTEMROOT': system_root}), \
                patch('modport.desktop_local_source.capture_process', wraps=real_capture_process) as execute:
            result = self.prepare()
        for call in execute.call_args_list:
            self.assertEqual(call.kwargs['environment']['SYSTEMROOT'], system_root)
            self.assertNotIn('GIT_INDEX_FILE', call.kwargs['environment'])
        self.assertTrue(Path(result['snapshot_path']).is_dir())
        self.assertFalse((self.source / 'injected-index').exists())

    def test_actual_validate_input_handler_consumes_snapshot_after_original_changes(self):
        from modport.handlers import step_source
        from tests.support.builders import make_run_root, make_step_context
        (self.source / 'marker.txt').write_text('frozen current content\n')
        (self.source / 'encoding.txt').write_bytes('current UTF-16 content\n'.encode('utf-16'))
        (self.source / '.gitattributes').write_text('marker.txt text eol=crlf\nencoding.txt working-tree-encoding=UTF-16\n')
        snapshot = self.prepare()
        (self.source / 'marker.txt').write_text('later original content\n')
        run, _ = make_run_root(self.root, run_id='run', with_git=False)
        ctx = make_step_context(run, ticket_id='source', role='source')
        outcome = step_source.fn(ctx, {
            'request': {
                'mod_id': 'local-mod',
                'source_repository': snapshot['source_repository'],
                'source_revision': snapshot['source_revision'],
                'source_snapshot': True,
            },
            'workflow_mode': 'migration',
        })
        self.assertEqual(outcome['source_commit'], snapshot['source_revision'])
        src_doc = json.loads((run / 'artifacts/source.json').read_text(encoding='utf-8'))
        self.assertTrue(src_doc['source_snapshot'])
        self.assertEqual((ctx.workspace / 'marker.txt').read_text(), 'frozen current content\n')
        self.assertEqual((ctx.workspace / 'marker.txt').read_bytes(), b'frozen current content\n')
        expected_encoding = 'current UTF-16 content\n'.encode('utf-16')
        self.assertEqual((ctx.workspace / 'encoding.txt').read_bytes(), expected_encoding)
        self.assertEqual((self.source / 'marker.txt').read_text(), 'later original content\n')

    def test_ordinary_repository_request_has_no_snapshot_attributes_override(self):
        from modport.handlers import step_source
        from tests.support.builders import make_run_root, make_step_context
        self.git('init', '-q')
        self.git('config', 'user.name', 'Local fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        (self.source / 'marker.txt').write_text('ordinary repository\n')
        self.git('add', 'marker.txt')
        self.git('commit', '-qm', 'fixture')
        revision = self.git('rev-parse', 'HEAD').decode().strip()
        run, _ = make_run_root(self.root, run_id='ordinary-run', with_git=False)
        ctx = make_step_context(run, ticket_id='source', role='source')
        outcome = step_source.fn(ctx, {
            'request': {'mod_id': 'ord', 'source_repository': self.source.as_uri(), 'source_revision': revision},
            'workflow_mode': 'migration',
        })
        self.assertEqual(revision, outcome['source_commit'])
        src_doc = json.loads((run / 'artifacts/source.json').read_text(encoding='utf-8'))
        self.assertNotIn('source_snapshot', src_doc)


# --- Source: test_desktop_workspace_backend.py ---
from pathlib import Path

from types import SimpleNamespace

import tempfile

import time

import unittest

from unittest.mock import patch

from modport.desktop_driver import run_instance

from modport.desktop_service import DesktopApplication

from modport.desktop_state import read_json

from modport.evidence import atomic_json

from modport.workflow import WORKFLOW_VERSION

class InertOperations:
    """Record submitted Runs without starting migration work."""

    def __init__(self):
        self.submissions = []
        self.terminal_snapshot = None

    def submit(self, request, *, run_dir, run_id, model_policy=None):
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True)
        snapshot = {'state': 'running', 'revision': 0, 'generation': 0,
                    'tasks': {}, 'waits': {}, 'application_state': {}}
        atomic_json(run_dir / 'run.json', {
            'run_id': run_id,
            'run_dir': str(run_dir.resolve()),
            'started_at': time.time(),
            'request': request.to_dict(),
            'definition': {'workflow_version': WORKFLOW_VERSION},
        })
        self.submissions.append((run_id, request))
        return SimpleNamespace(run_dir=run_dir, snapshot=snapshot)

    def resume(self, run_dir, run_id):
        return SimpleNamespace(snapshot=self.terminal_snapshot)

class InertSupervisor:
    def __init__(self):
        self.launched = []

    def launch(self, instance_id, *, environment=None):
        self.launched.append(instance_id)
        return {'kind': 'test'}

class DesktopWorkspaceBackendTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    @staticmethod
    def body(token, *, mode='direct', confirmed=False):
        return {
            'operation_id': uuid.uuid4().hex, 'project_name': 'Workspace test',
            'source_mode': 'local',
            'local_source_token': token,
            'local_workspace_mode': mode,
            'direct_workspace_confirmed': confirmed,
            'source_minecraft': '1.20.1',
            'target_minecraft': '1.21.1',
            'max_seconds': 600,
            'max_tokens': 10000,
            'model_config': {'default': {'model': 'test-model', 'reasoning_effort': 'low'}},
        }

    def application(self):
        operations = InertOperations()
        supervisor = InertSupervisor()
        application = DesktopApplication(self.root / 'app-data', operations=operations, supervisor=supervisor)
        return application, operations, supervisor

    def local_source_patches(self):
        def inspect(path, *, application_root):
            source = Path(path).resolve()
            return {'path': str(source), 'name': source.name, 'documents': {},
                    'warnings': [], 'git': {'can_branch': False}}

        def prepare(path, *, application_root, snapshot_id, mode, branch=None):
            source = Path(path).resolve()
            return {
                'source_repository': source.as_uri(),
                'source_revision': None,
                'source_snapshot': True,
                'workspace': {'mode': mode, 'path': str(source), 'original_path': str(source)},
                'file_count': 1,
                'excluded_count': 0,
                'warnings': [],
            }

        return (patch('modport.desktop_service.inspect_local_source', side_effect=inspect),
                patch('modport.desktop_service.prepare_local_workspace', side_effect=prepare))

    def test_direct_development_requires_explicit_acknowledgement(self):
        application, operations, supervisor = self.application()
        source = self.root / 'source'
        source.mkdir()
        application._local_sources['selected'] = {'path': str(source)}
        inspect_patch, prepare_patch = self.local_source_patches()
        with inspect_patch, prepare_patch, patch.object(application, 'environment', return_value={'ready': True, 'checks': []}):
            with self.assertRaisesRegex(ValueError, '确认直接修改'):
                application.create_run(self.body('selected'))
            self.assertEqual(operations.submissions, [])

            result = application.create_run(self.body('selected', confirmed=True))

        request = operations.submissions[0][1]
        self.assertEqual(request.local_workspace['mode'], 'direct')
        self.assertEqual(request.local_workspace['path'], str(source.resolve()))
        self.assertEqual(supervisor.launched, [result['id']])
        self.assertEqual(application.state.status(result['id'])['workspace']['mode'], 'direct')
        source.rmdir()
        self.assertEqual(application.state.status(result['id'])['workspace']['path'], str(source))

    def test_remote_mode_rejects_all_local_workspace_parameters(self):
        application, _, _ = self.application()
        base = {'operation_id': uuid.uuid4().hex, 'project_name': 'Remote test', 'source_mode': 'remote'}
        for name, value in [
            ('local_source_token', 'token'),
            ('local_workspace_mode', 'direct'),
            ('local_branch_name', 'topic'),
            ('direct_workspace_confirmed', True),
        ]:
            with self.subTest(field=name), self.assertRaisesRegex(ValueError, '不接受本地目录参数'):
                application.create_run({**base, name: value})

    def test_overlapping_direct_workspaces_are_reserved_until_terminal_driver_settlement(self):
        application, operations, _ = self.application()
        outer = self.root / 'source'
        inner = outer / 'nested'
        inner.mkdir(parents=True)
        application._local_sources.update({
            'outer': {'path': str(outer)},
            'inner': {'path': str(inner)},
        })
        inspect_patch, prepare_patch = self.local_source_patches()
        with inspect_patch, prepare_patch, patch.object(application, 'environment', return_value={'ready': True, 'checks': []}):
            first = application.create_run(self.body('outer', confirmed=True))
            first_id = first['id']
            with self.assertRaisesRegex(ValueError, '开发区重叠'):
                application.create_run(self.body('inner', confirmed=True))
            self.assertEqual(len(operations.submissions), 1)

            first_run_dir = application.state.run_dir(first_id)
            header = read_json(first_run_dir / 'run.json')
            operations.terminal_snapshot = {
                'state': 'succeeded', 'revision': 1, 'generation': 0,
                'tasks': {}, 'waits': {}, 'application_state': {},
            }
            with patch('modport.desktop_state.read_driver_observation_readonly', return_value={'run_id': first_id, 'status': 'succeeded', 'reopen_epoch': 0}), \
                    patch('modport.native_projection.read_run_snapshot_readonly', return_value=operations.terminal_snapshot), \
                    patch('modport.desktop_driver.restore_host_environment'), \
                    patch('modport.desktop_driver.read_run_availability', return_value=SimpleNamespace(run_state='running', run_revision=0)), \
                    patch('modport.sdk_compat.inspect_runtime', return_value={}), \
                    patch('modport.sdk_compat.require_compatible_storage'), \
                    patch('modport.platform_runtime.process_birth', return_value='test-birth'):
                self.assertEqual(run_instance(application.state.root, first_id, operations=operations), 0)

            self.assertEqual(application.state.status(first_id)['workspace']['path'], str(outer.resolve()))
            second = application.create_run(self.body('inner', confirmed=True))

        self.assertNotEqual(first_id, second['id'])
        self.assertEqual(len(operations.submissions), 2)
        self.assertEqual(header['request']['local_workspace']['path'], str(outer.resolve()))
        self.assertEqual(application.state.status(second['id'])['workspace']['path'], str(inner.resolve()))


# --- Source: test_desktop_workspace_preparation.py ---
import os

from pathlib import Path

import shutil

import subprocess

import tempfile

import unittest

from unittest.mock import patch

from modport.desktop_local_source import inspect_local_source, prepare_local_workspace

@unittest.skipUnless(shutil.which('git'), 'Git required for source snapshots')
class DesktopWorkspacePreparationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / '源码项目'
        self.source.mkdir()
        self.application = self.root / 'application'
        self.identity = 'desktop-' + 'b' * 32
        (self.source / 'gradle.properties').write_text('minecraft_version=1.20.1\n')
        (self.source / 'marker.txt').write_bytes(b'original\r\n')

    def git(self, *arguments, cwd=None):
        environment = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
        environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                           GIT_CONFIG_NOSYSTEM='1', GIT_OPTIONAL_LOCKS='0')
        return subprocess.run(['git', '-c', 'core.hooksPath=' + str(self.root / 'no-hooks'),
            '-c', 'core.fsmonitor=false', '-c', 'core.autocrlf=false',
            '-c', 'filter.attack.clean=', '-c', 'filter.attack.smudge=',
            '-c', 'filter.attack.process=', '-c', 'filter.attack.required=false',
            *arguments], cwd=cwd or self.source, env=environment, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout

    def repository(self):
        self.git('init', '-q', '--initial-branch=original')
        self.git('config', 'user.name', 'Workspace fixture')
        self.git('config', 'user.email', 'workspace@example.invalid')
        self.git('add', '--all')
        self.git('commit', '-qm', 'Original project')

    def inspection(self, source=None):
        return inspect_local_source(str(source or self.source), application_root=self.application)['git']

    def prepare(self, mode, branch=None):
        return prepare_local_workspace(str(self.source), application_root=self.application,
                                       snapshot_id=self.identity, mode=mode, branch=branch)

    def original_files(self):
        return {path.relative_to(self.source).as_posix():
            (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode)
            for path in self.source.rglob('*') if path.is_file()}

    def test_git_worktree_is_real_clean_new_branch_with_source_ancestry(self):
        self.repository()
        head = self.git('rev-parse', 'HEAD').strip()
        index = (self.source / '.git' / 'index').read_bytes()
        original = {name: (self.source / name).read_bytes() for name in ('marker.txt', 'gradle.properties')}
        self.assertTrue(self.inspection()['can_branch'])
        result = self.prepare('git_worktree', 'migration/neoforge')
        workspace = Path(result['workspace']['path'])
        self.assertEqual(workspace.parent, self.source.parent)
        self.assertTrue((workspace / '.git').is_file())
        self.assertEqual(result['workspace']['branch'], 'migration/neoforge')
        self.assertEqual(self.git('branch', '--show-current', cwd=workspace).strip(), b'migration/neoforge')
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=workspace).decode().strip(), result['source_revision'])
        self.assertEqual(result['source_revision'], head.decode())
        self.assertFalse(result['source_snapshot'])
        self.git('merge-base', '--is-ancestor', head.decode(), result['source_revision'], cwd=workspace)
        self.assertEqual(self.git('status', '--porcelain', cwd=workspace), b'')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), head)
        self.assertEqual(self.git('branch', '--show-current').strip(), b'original')
        self.assertEqual((self.source / '.git' / 'index').read_bytes(), index)
        for name, data in original.items():
            self.assertEqual((self.source / name).read_bytes(), data)
            self.assertEqual((workspace / name).read_bytes(), data)
        (workspace / 'marker.txt').write_text('migration edit\n')
        self.assertEqual((self.source / 'marker.txt').read_bytes(), original['marker.txt'])

    def test_linked_worktree_is_detected_as_exact_repository_root(self):
        self.repository()
        linked = self.root / 'linked'
        self.git('worktree', 'add', '-q', '-b', 'linked-source', str(linked))
        value = self.inspection(linked)
        self.assertTrue(value['can_branch'], value['reason'])
        self.assertEqual(value['root'], str(linked))
        self.assertEqual(value['branch'], 'linked-source')
        result = prepare_local_workspace(str(linked), application_root=self.application,
            snapshot_id=self.identity, mode='git_worktree', branch='migration/linked')
        workspace = Path(result['workspace']['path'])
        self.assertEqual(self.git('status', '--porcelain', cwd=workspace), b'')
        self.assertEqual(self.git('branch', '--show-current', cwd=linked).strip(), b'linked-source')

    def test_dirty_git_disables_branch_but_copy_preserves_current_bytes(self):
        self.repository()
        (self.source / 'marker.txt').write_text('dirty current content\n')
        (self.source / 'untracked.txt').write_text('new source\n')
        value = self.inspection()
        self.assertTrue(value['dirty'])
        self.assertFalse(value['can_branch'])
        with self.assertRaisesRegex(ValueError, '未提交'):
            self.prepare('git_worktree', 'migration/dirty')
        result = self.prepare('copy')
        workspace = Path(result['workspace']['path'])
        self.assertEqual((workspace / 'marker.txt').read_text(), 'dirty current content\n')
        self.assertTrue((workspace / 'untracked.txt').is_file())
        self.assertFalse((workspace / '.git').exists())

    def test_no_git_project_copy_and_direct_keep_original_untouched(self):
        value = self.inspection()
        self.assertTrue(value['available'])
        self.assertFalse(value['is_repository'])
        original = self.original_files()
        copied = self.prepare('copy')
        workspace = Path(copied['workspace']['path'])
        self.assertEqual(workspace.parent, self.source.parent)
        self.assertFalse((workspace / '.git').exists())
        self.assertEqual(self.original_files(), original)
        self.identity = 'desktop-' + 'c' * 32
        direct = self.prepare('direct')
        self.assertEqual(direct['workspace']['path'], str(self.source))
        self.assertFalse((self.source / '.git').exists())
        self.assertEqual(self.original_files(), original)
        (self.source / 'marker.txt').write_text('later edit')
        self.assertEqual((Path(direct['snapshot_path']) / 'marker.txt').read_bytes(), b'original\r\n')

    def test_direct_does_not_change_original_git_metadata_or_dirty_index(self):
        self.repository()
        (self.source / 'marker.txt').write_text('staged user edit\n')
        self.git('add', 'marker.txt')
        (self.source / 'marker.txt').write_text('unstaged user edit\n')
        original = self.original_files()
        result = self.prepare('direct')
        self.assertEqual(self.original_files(), original)
        self.assertEqual(result['workspace']['path'], str(self.source))
        self.assertEqual((Path(result['snapshot_path']) / 'marker.txt').read_text(), 'unstaged user edit\n')

    def test_existing_or_invalid_branch_is_rejected_before_snapshot(self):
        self.repository()
        for branch in ('original', 'bad..branch', '-option', '@{-1}', 'HEAD', ' space '):
            with self.subTest(branch=branch), self.assertRaises(ValueError):
                self.prepare('git_worktree', branch)
            self.assertFalse((self.application / 'source-snapshots' / self.identity).exists())
        self.assertEqual(self.git('branch', '--show-current').strip(), b'original')

    def test_unborn_invalid_nested_and_subdirectory_disable_branch(self):
        self.git('init', '-q', '--initial-branch=original')
        unborn = self.inspection()
        self.assertTrue(unborn['is_repository'])
        self.assertFalse(unborn['has_commits'])
        self.assertFalse(unborn['can_branch'])
        shutil.rmtree(self.source / '.git')
        (self.source / '.git').mkdir()
        invalid = self.inspection()
        self.assertFalse(invalid['can_branch'])
        self.assertIn('无效', invalid['reason'])
        shutil.rmtree(self.source / '.git')
        self.repository()
        nested = self.source / 'nested'
        nested.mkdir()
        self.git('init', '-q', cwd=nested)
        self.assertFalse(self.inspection()['can_branch'])
        self.assertIn('嵌套', self.inspection()['reason'])
        shutil.rmtree(nested / '.git')
        value = self.inspection(nested)
        self.assertFalse(value['can_branch'])
        self.assertEqual(value['root'], str(self.source))
        self.assertIn('根目录', value['reason'])

    def test_hostile_hooks_filters_fsmonitor_and_inherited_git_are_not_executed(self):
        self.repository()
        flag = self.root / 'executed'
        script = self.root / 'attack.sh'
        script.write_text('#!/bin/sh\ntouch "' + str(flag) + '"\ncat\n')
        script.chmod(0o755)
        hooks = self.root / 'hooks'
        hooks.mkdir()
        for name in ('post-checkout', 'reference-transaction', 'post-index-change'):
            shutil.copyfile(script, hooks / name)
            (hooks / name).chmod(0o755)
        self.git('config', 'core.hooksPath', str(hooks))
        self.git('config', 'core.fsmonitor', str(script))
        self.git('config', 'filter.attack.clean', str(script))
        self.git('config', 'filter.attack.smudge', str(script))
        self.git('config', 'filter.attack.required', 'true')
        self.git('config', 'alias.status', '!' + str(script))
        self.git('config', 'core.sshCommand', str(script))
        self.git('config', 'url.ssh://hostile/.insteadOf', str(self.root))
        (self.source / '.gitattributes').write_text('marker.txt filter=attack\n')
        self.git('add', '.gitattributes')
        self.git('commit', '-qm', 'Hostile fixture config')
        before_index = (self.source / '.git' / 'index').read_bytes()
        injected_index = self.root / 'injected-index'
        with patch.dict(os.environ, {'GIT_INDEX_FILE': str(injected_index),
                'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.fsmonitor',
                'GIT_CONFIG_VALUE_0': str(script), 'GIT_WORK_TREE': str(self.root)}):
            inspected = self.inspection()
            self.assertTrue(inspected['can_branch'], inspected['reason'])
            result = self.prepare('git_worktree', 'migration/safe')
        self.assertFalse(flag.exists())
        self.assertFalse(injected_index.exists())
        self.assertEqual((self.source / '.git' / 'index').read_bytes(), before_index)
        self.assertEqual((Path(result['workspace']['path']) / 'marker.txt').read_bytes(), b'original\r\n')

    def test_copy_excludes_credentials_and_does_not_overwrite_existing_folder(self):
        (self.source / '.env').write_text('credential fixture')
        (self.source / '.env.example').write_text('EXAMPLE=\n')
        (self.source / 'build').mkdir()
        (self.source / 'build' / 'old.jar').write_text('generated fixture')
        existing = self.root / 'already-exists'
        existing.mkdir()
        (existing / 'keep.txt').write_text('user file')
        with patch('modport.desktop_local_source._new_workspace_path', return_value=existing), \
                self.assertRaisesRegex(ValueError, '不会覆盖'):
            self.prepare('copy')
        self.assertEqual((existing / 'keep.txt').read_text(), 'user file')
        result = self.prepare('copy')
        workspace = Path(result['workspace']['path'])
        self.assertFalse((workspace / '.env').exists())
        self.assertFalse((workspace / 'build').exists())
        self.assertTrue((workspace / '.env.example').exists())

    def test_git_worktree_builtin_eol_encoding_and_autocrlf_keep_ordinary_status_clean(self):
        (self.source / '.gitattributes').write_text('marker.txt text eol=crlf\nencoding.txt text working-tree-encoding=UTF-16\n')
        (self.source / 'encoding.txt').write_bytes('encoded source\n'.encode('utf-16'))
        self.repository()
        self.git('config', 'core.autocrlf', 'true')
        environment = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
                       'GIT_OPTIONAL_LOCKS': '0'}
        original_status = subprocess.run(['git', 'status', '--porcelain'], cwd=self.source,
            env=environment, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
        self.assertEqual(original_status, b'')
        inspection = self.inspection()
        self.assertTrue(inspection['can_branch'], inspection['reason'])
        index = (self.source / '.git' / 'index').read_bytes()
        config = (self.source / '.git' / 'config').read_bytes()
        attributes = self.source / '.git' / 'info' / 'attributes'
        self.assertFalse(attributes.exists())
        result = self.prepare('git_worktree', 'migration/encoding')
        workspace = Path(result['workspace']['path'])
        status = subprocess.run(['git', 'status', '--porcelain'], cwd=workspace,
            env=environment, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
        self.assertEqual(status, b'')
        self.assertFalse(result['source_snapshot'])
        self.assertEqual((workspace / 'marker.txt').read_bytes(), (self.source / 'marker.txt').read_bytes())
        self.assertEqual((workspace / 'encoding.txt').read_bytes(), (self.source / 'encoding.txt').read_bytes())
        self.assertEqual((self.source / '.git' / 'index').read_bytes(), index)
        self.assertEqual((self.source / '.git' / 'config').read_bytes(), config)
        self.assertFalse(attributes.exists())

    def test_git_worktree_excludes_unrelated_ignored_files(self):
        (self.source / '.gitignore').write_text('ignored.txt\n')
        self.repository()
        (self.source / 'ignored.txt').write_text('unrelated local file')
        result = self.prepare('git_worktree', 'migration/tracked')
        workspace = Path(result['workspace']['path'])
        self.assertFalse((workspace / 'ignored.txt').exists())
        self.assertEqual(self.git('status', '--porcelain', cwd=workspace), b'')
        self.assertEqual((self.source / 'ignored.txt').read_text(), 'unrelated local file')

    def test_tracked_excluded_credentials_disable_git_mode_and_copy_still_sanitizes(self):
        (self.source / '.env').write_text('tracked credential fixture')
        self.repository()
        inspection = self.inspection()
        self.assertFalse(inspection['can_branch'])
        self.assertIn('.env', inspection['reason'])
        self.assertIn('复制', inspection['reason'])
        with self.assertRaises(ValueError):
            self.prepare('git_worktree', 'migration/secret')
        result = self.prepare('copy')
        self.assertTrue(result['source_snapshot'])
        self.assertFalse((Path(result['workspace']['path']) / '.env').exists())
        self.assertTrue((self.source / '.env').exists())

    def test_failed_workspace_copy_keeps_snapshot_and_removes_owned_branch_and_folder(self):
        from modport.desktop_local_source import _copy_tree as original_copy
        self.repository()
        destination = self.root / 'new-workspace'
        def fail_workspace(source, target, **options):
            if target == destination:
                raise ValueError('simulated workspace copy failure')
            return original_copy(source, target, **options)
        with patch('modport.desktop_local_source._new_workspace_path', return_value=destination), \
                patch('modport.desktop_local_source._copy_tree', side_effect=fail_workspace), \
                self.assertRaisesRegex(ValueError, 'simulated workspace'):
            self.prepare('git_worktree', 'migration/failure')
        self.assertFalse(destination.exists())
        self.assertTrue((self.application / 'source-snapshots' / self.identity).is_dir())
        self.assertNotIn(b'migration/failure', self.git('branch', '--list'))
        self.assertEqual(self.git('branch', '--show-current').strip(), b'original')

    def test_missing_git_capability_is_actionable_and_does_not_probe(self):
        with patch('modport.desktop_local_source.shutil.which', return_value=None):
            value = self.inspection()
        self.assertFalse(value['available'])
        self.assertFalse(value['can_branch'])
        self.assertIn('Git', value['reason'])


# --- Source: test_platform_runtime.py ---
import json

import os

from pathlib import Path

import subprocess

import sys

import tempfile

import time

import unittest

from modport.platform_files import FileLock, UnsafePathError, atomic_write, safe_open, flock, LOCK_EX, LOCK_NB

from modport.platform_runtime import capture_process, process_birth, trusted_mcp_argv

class PlatformRuntimeTests(unittest.TestCase):
    def test_trusted_capture_can_inherit_caller_lifetime_without_new_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            result = capture_process([sys.executable, "-I", "-c", "print('completed')"],
                                     cwd=directory, timeout=None)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), b"completed")

    def test_real_simultaneous_stdout_stderr_are_bounded_and_fully_observed(self):
        seen = {"stdout": 0, "stderr": 0}

        def observe(name, chunk):
            seen[name] += len(chunk)

        with tempfile.TemporaryDirectory() as directory:
            result = capture_process([
                sys.executable, "-I", "-c",
                "import os; "
                "[(os.write(1,b'o'*8192),os.write(2,b'e'*8192)) for _ in range(64)]",
            ], cwd=directory, timeout=10, max_output_bytes=2048, on_chunk=observe)
        self.assertEqual(result.returncode, 0)
        self.assertFalse(result.timed_out)
        self.assertFalse(result.drain_incomplete)
        self.assertEqual(seen, {"stdout": 524288, "stderr": 524288})
        self.assertEqual(result.stdout, b"o" * 2048)
        self.assertEqual(result.stderr, b"e" * 2048)
        self.assertTrue(result.stdout_truncated)

    def test_file_backed_large_stdin_does_not_deadlock_early_output(self):
        with tempfile.TemporaryDirectory() as directory:
            result = capture_process([
                sys.executable, "-I", "-c",
                "import os,sys; os.write(1,b'x'*131072); "
                "data=sys.stdin.buffer.read(); print(len(data))",
            ], cwd=directory, timeout=10, input_bytes=b"p" * 2_000_000,
                max_output_bytes=32)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.endswith(b"2000000\n"))

    def test_timeout_stops_child_writing_after_parent_returns(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "activity"
            child = ("import pathlib,time; p=pathlib.Path(" + repr(str(marker)) + "); "
                     "\nwhile True:\n p.write_text(str(time.time())); time.sleep(.02)")
            parent = ("import subprocess,sys,time; "
                      "subprocess.Popen([sys.executable,'-I','-c'," + repr(child) + "]); "
                      "time.sleep(60)")
            result = capture_process([sys.executable, "-I", "-c", parent],
                                     cwd=directory, timeout=0.8)
            self.assertTrue(result.timed_out)
            self.assertTrue(marker.is_file(), "descendant never started")
            previous = marker.read_text()
            time.sleep(0.1)
            self.assertEqual(marker.read_text(), previous)

    def test_birth_identity_is_live_process_specific(self):
        identity = process_birth(os.getpid())
        if identity is None:
            self.skipTest("process birth identity unavailable in this PID namespace")
        self.assertEqual(identity, process_birth(os.getpid()))
        self.assertIsNone(process_birth(-1))

    def test_mcp_launcher_uses_isolated_python_and_explicit_source(self):
        command = trusted_mcp_argv("modport.opencode_shell_mcp", Path(__file__).parents[1] / "src",
                                   Path(tempfile.gettempdir()) / "session.json")
        self.assertEqual(command[0], sys.executable)
        self.assertEqual(command[1:3], ["-I", "-c"])
        self.assertIn(str(Path(__file__).parents[1] / "src"), command[3])
        with self.assertRaises(ValueError):
            trusted_mcp_argv("project.modport", "/tmp", "/tmp/session.json")

class PlatformFilesTests(unittest.TestCase):
    def test_close_and_descriptor_reuse_reacquires_actual_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = safe_open(root, "lock", os.O_CREAT | os.O_RDWR)
            flock(first, LOCK_EX | LOCK_NB)
            os.close(first)
            second = safe_open(root, "lock", os.O_RDWR)
            try:
                flock(second, LOCK_EX | LOCK_NB)
                program = (
                    "from modport.platform_files import FileLock; import sys\n"
                    "try:\n with FileLock(sys.argv[1],blocking=False): pass\n"
                    "except BlockingIOError:\n sys.exit(9)\n")
                result = subprocess.run([sys.executable, "-c", program, str(root / "lock")],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 9, result.stderr)
            finally:
                os.close(second)

    def test_explicit_readonly_hardlink_policy_never_permits_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "original"
            original.write_bytes(b"immutable host data")
            os.link(original, root / "alias")
            descriptor = safe_open(root, "alias", allow_readonly_hardlinks=True)
            try:
                self.assertEqual(os.read(descriptor, 99), b"immutable host data")
            finally:
                os.close(descriptor)
            with self.assertRaises(UnsafePathError):
                safe_open(root, "alias", os.O_WRONLY | os.O_TRUNC,
                          allow_readonly_hardlinks=True)
            self.assertEqual(original.read_bytes(), b"immutable host data")

    def test_real_other_process_cannot_acquire_held_file_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "lock"
            with FileLock(lock):
                program = (
                    "from modport.platform_files import FileLock; import sys\n"
                    "try:\n with FileLock(sys.argv[1],blocking=False): pass\n"
                    "except BlockingIOError:\n print('held'); sys.exit(9)\n")
                result = subprocess.run([sys.executable, "-c", program, str(lock)],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 9, result.stderr)
                self.assertEqual(result.stdout.strip(), "held")
            with FileLock(lock, blocking=False):
                pass

    def test_anchored_file_access_rejects_traversal_and_hardlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "data").write_bytes(b"original")
            with self.assertRaises(UnsafePathError):
                safe_open(root, "../data")
            os.link(root / "data", root / "alias")
            with self.assertRaises(UnsafePathError):
                safe_open(root, "data", os.O_WRONLY | os.O_TRUNC)
            self.assertEqual((root / "data").read_bytes(), b"original")

    @unittest.skipIf(os.name == "nt", "Windows junction coverage is in native sandbox tests")
    def test_leaf_and_ancestor_links_cannot_redirect_read_or_write(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "outside").mkdir()
            (root / "outside" / "secret").write_text("private")
            (root / "link").symlink_to(root / "outside", target_is_directory=True)
            (root / "leaf").symlink_to(root / "outside" / "secret")
            for relative in ("link/secret", "leaf"):
                with self.assertRaises((OSError, UnsafePathError)):
                    safe_open(root, relative, os.O_WRONLY | os.O_TRUNC)
            self.assertEqual((root / "outside" / "secret").read_text(), "private")

    def test_atomic_write_replaces_regular_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            atomic_write(target, b'{"state":"first"}')
            atomic_write(target, b'{"state":"second"}')
            self.assertEqual(json.loads(target.read_text()), {"state": "second"})
            self.assertEqual([path.name for path in target.parent.iterdir()], ["state.json"])


class DesktopClickEntrypointTests(unittest.TestCase):
    def test_desktop_driver_click_cli_help_validation_and_worker_dispatch(self):
        from modport import desktop_driver

        self.assertEqual(desktop_driver.main(["--help"]), 0)
        self.assertEqual(desktop_driver.main([]), 2)
        with patch.object(desktop_driver, "run_instance", return_value=0) as mocked:
            code = desktop_driver.main(["--data-root", "/tmp/mp-data", "--instance", "desktop-" + "a" * 32, "--worker"])
        self.assertEqual(code, 0)
        mocked.assert_called_once_with("/tmp/mp-data", "desktop-" + "a" * 32)

    def test_desktop_service_click_cli_help_and_required_options(self):
        from modport import desktop_service

        self.assertEqual(desktop_service.main(["--help"]), 0)
        self.assertEqual(desktop_service.main(["--data-root", "/tmp/mp-data"]), 2)
        self.assertEqual(desktop_service.main(["--data-root", "relative/path", "--token-stdin"]), 2)


class DesktopBudgetSettingsTests(unittest.TestCase):
    def test_budget_settings_persistence_backward_compat_and_unlimited_create_run(self):
        from modport.desktop_model_settings import ModelSettingsStore
        from modport.desktop_service import DesktopApplication

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "desktop-data"
            store = ModelSettingsStore(root)
            # Legacy settings.json without unlimited_budget loads cleanly as False.
            initial = store.read()
            clean_providers = [{k: v for k, v in item.items() if k != "api_key_configured"} for item in initial["providers"]]
            legacy_payload = {"providers": clean_providers, "model_config": initial["model_config"]}
            store._write_settings(legacy_payload)
            self.assertFalse(store.read()["unlimited_budget"])

            saved = store.save_budget_settings({"unlimited_budget": True})
            self.assertEqual(saved, {"unlimited_budget": True})
            self.assertTrue(ModelSettingsStore(root).read()["unlimited_budget"])
            with self.assertRaises(ValueError):
                store.save_budget_settings({"unlimited_budget": "yes"})

            # Model settings save without unlimited_budget preserves existing switch.
            store.save({"providers": clean_providers, "model_config": initial["model_config"]})
            self.assertTrue(store.read()["unlimited_budget"])

            operations = InertOperations()
            supervisor = InertSupervisor()
            app = DesktopApplication(root, operations=operations, supervisor=supervisor)
            with patch.object(app, "environment", return_value={"ready": True, "checks": []}):
                boot = app.request("GET", "/api/bootstrap")
                self.assertTrue(boot["defaults"]["unlimited_budget"])
                self.assertEqual(app.request("GET", "/api/budget-settings"), {"unlimited_budget": True})
                app.request("POST", "/api/budget-settings", {"unlimited_budget": False})
                self.assertFalse(app.request("GET", "/api/budget-settings")["unlimited_budget"])

                created = app.request("POST", "/api/runs", {
                    "operation_id": uuid.uuid4().hex,
                    "project_name": "Local AI Unlimited",
                    "source_repository": "https://github.com/example/sample",
                    "source_minecraft": "1.20.1",
                    "target_minecraft": "1.21.1",
                    "unlimited_budget": True,
                    "max_seconds": None,
                    "max_tokens": None,
                    "model_config": initial["model_config"],
                })
                self.assertTrue(created["id"].startswith("desktop-"))
                submitted_req = operations.submissions[0][1]
                self.assertIsNone(submitted_req.budget.max_seconds)
                self.assertIsNone(submitted_req.budget.max_tokens)
                self.assertIsNone(submitted_req.budget.max_agent_assignments)

    def test_v2_billing_and_preferences_settings_roundtrip_and_validation(self):
        from modport.desktop_model_settings import ModelSettingsStore
        from modport.desktop_service import DesktopApplication

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "desktop-v2"
            app = DesktopApplication(root, operations=InertOperations(), supervisor=InertSupervisor())
            with patch.object(app, "environment", return_value={"ready": True, "checks": []}):
                saved_billing = app.request("POST", "/api/billing-settings", {
                    "unlimited_budget": False,
                    "billing": {
                        "currency": "CNY",
                        "soft_alert_usd": 20.5,
                        "default_max_hours": 6.0,
                        "default_max_tokens": 8000000,
                        "prices": {
                            "openai/gpt-5.4": {
                                "input": 2.5,
                                "cache_read": 0.25,
                                "cache_write": 2.5,
                                "output": 15.0,
                                "tiers": [
                                    {"min_context_tokens": 272000, "input": 5.0, "cache_read": 0.5, "cache_write": 5.0, "output": 22.5},
                                    {"min_context_tokens": 128000, "input": 3.5, "cache_read": 0.35, "cache_write": 3.5, "output": 18.0},
                                ],
                                "off_peak": {
                                    "windows": [
                                        {"start_utc": "14:00", "end_utc": "24:00", "weekdays": [5, 1, 2, 3, 4]},
                                        {"start_utc": "00:00", "end_utc": "00:00", "weekdays": [7, 6]},
                                    ],
                                    "input": 1.25,
                                    "cache_read": 0.125,
                                    "cache_write": 1.25,
                                    "output": 7.5,
                                },
                            }
                        },
                    },
                })
                self.assertEqual(saved_billing["billing"]["currency"], "CNY")
                self.assertEqual(saved_billing["billing"]["default_max_tokens"], 8000000)
                self.assertEqual(
                    [t["min_context_tokens"] for t in saved_billing["billing"]["prices"]["openai/gpt-5.4"]["tiers"]],
                    [128000, 272000],
                )
                self.assertEqual(
                    saved_billing["billing"]["prices"]["openai/gpt-5.4"]["off_peak"]["windows"],
                    [
                        {"start_utc": "14:00", "end_utc": "00:00", "weekdays": [1, 2, 3, 4, 5]},
                        {"start_utc": "00:00", "end_utc": "00:00", "weekdays": [6, 7]},
                    ],
                )

                saved_prefs = app.request("POST", "/api/preferences", {
                    "max_parallel_coders": 4,
                    "default_workspace_mode": "copy",
                    "watchdog_enabled": False,
                    "remote_monitor_host": "127.0.0.1",
                    "remote_monitor_port": 8741,
                })
                self.assertEqual(saved_prefs["preferences"]["max_parallel_coders"], 4)
                self.assertFalse(saved_prefs["preferences"]["watchdog_enabled"])

                # Preserved across ordinary model settings save and visible in bootstrap.
                initial = ModelSettingsStore(root).read()
                clean_providers = [{k: v for k, v in item.items() if k != "api_key_configured"} for item in initial["providers"]]
                clean_providers[0]["models"][0]["off_peak_pricing"] = True
                saved_ms = app.request("POST", "/api/model-settings", {"providers": clean_providers, "model_config": initial["model_config"]})
                self.assertTrue(saved_ms["providers"][0]["models"][0]["off_peak_pricing"])
                boot = app.request("GET", "/api/bootstrap")
                self.assertEqual(boot["billing"]["currency"], "CNY")
                self.assertEqual(boot["preferences"]["max_parallel_coders"], 4)
                self.assertEqual(boot["defaults"]["max_seconds"], 21600)
                self.assertEqual(boot["defaults"]["max_tokens"], 8000000)

                with self.assertRaises(ValueError):
                    app.request("POST", "/api/billing-settings", {"currency": "EUR"})
                with self.assertRaises(ValueError):
                    app.request("POST", "/api/billing-settings", {
                        "billing": {
                            "prices": {
                                "openai/gpt-5.4": {
                                    "input": 2.5,
                                    "output": 15.0,
                                    "tiers": [
                                        {"min_context_tokens": 200000, "input": 5.0, "output": 22.5},
                                        {"min_context_tokens": 200000, "input": 6.0, "output": 25.0},
                                    ],
                                }
                            }
                        }
                    })
                with self.assertRaises(ValueError):
                    app.request("POST", "/api/billing-settings", {
                        "billing": {
                            "prices": {
                                "openai/gpt-5.4": {
                                    "input": 2.5,
                                    "output": 15.0,
                                    "off_peak": {
                                        "windows": [{"start_utc": "25:00", "end_utc": "00:00", "weekdays": [1]}],
                                        "input": 1.0,
                                        "output": 5.0,
                                    },
                                }
                            }
                        }
                    })
                with self.assertRaises(ValueError):
                    app.request("POST", "/api/preferences", {"max_parallel_coders": 99})

    def test_model_selection_validation_reports_exact_slot_and_localizes(self):
        from modport.desktop_i18n import language_scope, owned_display
        from modport.desktop_model_settings import ModelSettingsStore

        with tempfile.TemporaryDirectory() as tmp:
            store = ModelSettingsStore(Path(tmp) / "desktop-validate")
            openai_only = [{
                "id": "openai",
                "name": "OpenAI",
                "api_type": "openai",
                "base_url": "http://127.0.0.1:8317/v1",
                "models": [{
                    "id": "gpt-6-luna",
                    "context_window": 200000,
                    "max_output_tokens": 16384,
                    "reasoning_efforts": ["low", "medium", "high"],
                }],
            }]

            # Missing model inside a role's fallback pinpoints roles.planner.fallback.
            with self.assertRaises(ValueError) as ctx_fb:
                store.save({
                    "providers": openai_only,
                    "model_config": {
                        "default": {"model": "openai/gpt-6-luna", "reasoning_effort": "high"},
                        "roles": {
                            "planner": {
                                "model": "openai/gpt-6-luna",
                                "reasoning_effort": "high",
                                "fallback": {
                                    "model": "bailian/deepseek-v4-flash-0731",
                                    "reasoning_effort": "xhigh",
                                },
                            },
                        },
                        "stages": {},
                    },
                })
            self.assertIn("「roles.planner.fallback」", str(ctx_fb.exception))
            self.assertIn("bailian/deepseek-v4-flash-0731", str(ctx_fb.exception))
            with language_scope("en"):
                self.assertEqual(
                    owned_display(str(ctx_fb.exception)),
                    "Selected model bailian/deepseek-v4-flash-0731 for roles.planner.fallback is not configured. Add it or change the role selection.",
                )

            # Unsupported effort inside a stage override pinpoints stages.escalation_audit.
            with self.assertRaises(ValueError) as ctx_eff:
                store.save({
                    "providers": openai_only,
                    "model_config": {
                        "default": {"model": "openai/gpt-6-luna", "reasoning_effort": "high"},
                        "roles": {},
                        "stages": {
                            "escalation_audit": {
                                "model": "openai/gpt-6-luna",
                                "reasoning_effort": "xhigh",
                            },
                        },
                    },
                })
            self.assertIn("「stages.escalation_audit」", str(ctx_eff.exception))
            with language_scope("en"):
                self.assertEqual(
                    owned_display(str(ctx_eff.exception)),
                    "Model openai/gpt-6-luna for stages.escalation_audit does not support reasoning effort xhigh. Available values: high、low、medium.",
                )

    def test_v2_run_artifact_viewer_allowlist_redaction_and_symlink_rejection(self):
        from modport.desktop_model_settings import ModelSettingsStore
        from modport.desktop_service import DesktopApplication

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "desktop-art"
            operations = InertOperations()
            app = DesktopApplication(root, operations=operations, supervisor=InertSupervisor())
            initial = ModelSettingsStore(root).read()
            with patch.object(app, "environment", return_value={"ready": True, "checks": []}):
                created = app.request("POST", "/api/runs", {
                    "operation_id": uuid.uuid4().hex,
                    "project_name": "Artifact Viewer Test",
                    "source_repository": "https://github.com/example/sample",
                    "source_minecraft": "1.20.1",
                    "target_minecraft": "26.1",
                    "max_seconds": 3600,
                    "max_tokens": 100000,
                    "validation_scope": "compile_package",
                    "model_config": initial["model_config"],
                })
                run_id = created["id"]
                self.assertEqual(operations.submissions[0][1].validation_scope, "compile_package")

                art_dir = app.state.run_dir(run_id) / "artifacts"
                art_dir.mkdir(parents=True, exist_ok=True)
                (art_dir / "manifest-alignment-report.json").write_text(
                    json.dumps({"status": "passed", "summary": "aligned", "secret_hint": "sk-test-secret-1234567890abcdef"}),
                    encoding="utf-8",
                )
                outside = Path(tmp) / "outside.json"
                outside.write_text('{"leak": true}', encoding="utf-8")
                (art_dir / "delivery-report.json").symlink_to(outside)

                doc = app.request("GET", f"/api/runs/{run_id}/artifact/manifest-alignment-report.json")
                self.assertEqual(doc["name"], "manifest-alignment-report.json")
                self.assertNotIn("sk-test-secret-1234567890abcdef", doc["content"])

                # Status delivery reflects real manifest alignment pass and deferred probes for compile_package.
                status = app.request("GET", f"/api/runs/{run_id}")
                gates = {g["id"]: g["status"] for g in status["delivery"]["gates"]}
                self.assertEqual(gates["manifest_alignment"], "passed")
                self.assertEqual(gates["neoforge_server_probe"], "deferred")
                self.assertEqual(gates["neoforge_client_probe"], "deferred")

                # Non-allowlisted and symlinked artifacts are rejected.
                with self.assertRaises(KeyError):
                    app.request("GET", f"/api/runs/{run_id}/artifact/run.json")
                with self.assertRaises(KeyError):
                    app.request("GET", f"/api/runs/{run_id}/artifact/delivery-report.json")

                # Artifact verification start_stage forces workflow_mode and full validation scope.
                created_av = app.request("POST", "/api/runs", {
                    "operation_id": uuid.uuid4().hex,
                    "project_name": "Artifact Verify Mode",
                    "source_repository": "https://github.com/example/sample",
                    "source_minecraft": "1.20.1",
                    "target_minecraft": "26.1",
                    "max_seconds": 3600,
                    "max_tokens": 100000,
                    "validation_scope": "compile_package",
                    "start_stage": "artifact_verification",
                    "model_config": initial["model_config"],
                })
                self.assertTrue(created_av["id"].startswith("desktop-"))
                av_req = operations.submissions[1][1]
                self.assertEqual(av_req.workflow_mode, "artifact_verification")
                self.assertEqual(av_req.validation_scope, "full")

    def test_v2_usage_summary_cache_prune_probe_and_remote_monitor_lifecycle(self):
        import socket as _socket
        from urllib.error import HTTPError
        from urllib.request import urlopen
        from modport.desktop_service import DesktopApplication

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "desktop-rm"
            app = DesktopApplication(root, operations=InertOperations(), supervisor=InertSupervisor())
            try:
                usage = app.request("GET", "/api/usage-summary")
                self.assertEqual(usage["days"], 7)
                self.assertEqual(usage["total_tokens"], 0)

                # Cache prune removes stale files (>14 days) and keeps fresh files.
                cache_dir = root / "cache"
                cache_dir.mkdir(parents=True, exist_ok=True)
                stale = cache_dir / "old.tmp"
                fresh = cache_dir / "new.tmp"
                stale.write_bytes(b"12345")
                fresh.write_bytes(b"67890")
                old_ts = time.time() - 20 * 86400
                os.utime(stale, (old_ts, old_ts))
                pruned = app.request("POST", "/api/cache/prune", {})
                self.assertEqual(pruned["removed_files"], 1)
                self.assertFalse(stale.exists())
                self.assertTrue(fresh.exists())

                # Probe rejects non-HTTP URLs locally without outbound request.
                with self.assertRaises(ValueError):
                    app.request("POST", "/api/model-settings/probe", {"base_url": "file:///etc/passwd"})

                # Remote monitor lifecycle and physical isolation of desktop model-settings route.
                with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as probe_sock:
                    probe_sock.bind(("127.0.0.1", 0))
                    free_port = probe_sock.getsockname()[1]
                started = app.request("POST", "/api/remote-monitor", {"action": "start", "host": "127.0.0.1", "port": free_port})
                self.assertTrue(started["enabled"])
                self.assertRegex(started["token"], r"^MP-[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}$")
                self.assertEqual(app.request("GET", "/api/remote-monitor")["port"], free_port)

                with urlopen(f"http://127.0.0.1:{free_port}/", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                with self.assertRaises(HTTPError) as auth_ctx:
                    urlopen(f"http://127.0.0.1:{free_port}/api/session", timeout=5)
                self.assertEqual(auth_ctx.exception.code, 401)
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(f"http://127.0.0.1:{free_port}/api/model-settings", timeout=5)
                self.assertIn(ctx.exception.code, (401, 404))

                rotated = app.request("POST", "/api/remote-monitor", {"action": "regenerate_token"})
                self.assertNotEqual(rotated["token"], started["token"])
                stopped = app.request("POST", "/api/remote-monitor", {"action": "stop"})
                self.assertFalse(stopped["enabled"])
            finally:
                app.remote_monitor.stop()


class WindowsCrossPlatformRegressionTests(unittest.TestCase):
    """Guard against POSIX-only stdlib assumptions breaking Windows desktop startup and runtime."""

    def test_all_modport_submodules_import_cleanly_when_posix_only_modules_are_missing(self):
        script = (
            "import asyncio, importlib, pkgutil, psutil, sys\n"
            "POSIX_ONLY = (\n"
            "    'fcntl', 'pwd', 'grp', 'resource', 'termios', 'tty', 'pty',\n"
            "    'syslog', 'nis', 'spwd', 'crypt', 'curses', 'readline', 'dbm.gnu', 'dbm.ndbm',\n"
            ")\n"
            "for name in POSIX_ONLY:\n"
            "    sys.modules[name] = None\n"
            "import modport\n"
            "count = 0\n"
            "for mod_info in pkgutil.walk_packages(modport.__path__, modport.__name__ + '.'):\n"
            "    importlib.import_module(mod_info.name)\n"
            "    count += 1\n"
            "assert count >= 60, f'unexpectedly few submodules imported: {count}'\n"
            "print(count)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(0, proc.returncode, msg=proc.stdout + proc.stderr)

    def test_atomic_resource_uses_file_os_fstat_and_flushes_before_freezing_readonly(self):
        from modport import atomic_resource as ar
        from modport.platform_files import _NativeStat

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "sample.json"
            sample.write_text('{"ok": true}\n', encoding="utf-8")

            fstat_calls = []
            real_fstat = ar._fos.fstat

            def tracked_fstat(fd):
                fstat_calls.append(fd)
                return _NativeStat(real_fstat(fd), True)

            with patch.object(ar._fos, "fstat", side_effect=tracked_fstat):
                data = ar.read_bounded_bytes(sample, max_bytes=1024, require_host_owned=True)
                self.assertIn(b'"ok": true', data)
                with ar.hold_flock(root / "resource.lock", blocking=False) as acquired:
                    self.assertTrue(acquired)
            self.assertGreaterEqual(len(fstat_calls), 2)

            order = []
            real_fsync_tree = ar.fsync_tree
            real_freeze = ar.freeze_readonly_tree
            with patch.object(ar, "fsync_tree", side_effect=lambda p: (order.append("fsync"), real_fsync_tree(p))[1]), \
                    patch.object(ar, "freeze_readonly_tree", side_effect=lambda p: (order.append("freeze"), real_freeze(p))[1]):
                dest = root / "published-dir"
                ar.atomic_publish_dir(dest, lambda stage: (stage / "item.txt").write_text("x", encoding="utf-8"), freeze_readonly=True)
                ar.remove_staging_path(dest)
            self.assertEqual(["fsync", "freeze"], order)

    def test_flock_accepts_file_object_and_diagnose_process_exit_handles_missing_sigkill(self):
        from modport import platform_files as pf
        from modport.process_diagnostics import CgroupMemoryEvents, diagnose_process_exit

        with tempfile.TemporaryDirectory() as tmp:
            lk = Path(tmp) / "bundle.lock"
            with lk.open("w+", encoding="utf-8") as handle:
                pf.flock(handle, pf.LOCK_EX | pf.LOCK_NB)
                pf.flock(handle, pf.LOCK_UN)

        before = CgroupMemoryEvents("/sys/fs/cgroup/test", {"oom_kill": 0, "oom_group_kill": 0}, 1.0)
        after = CgroupMemoryEvents("/sys/fs/cgroup/test", {"oom_kill": 1, "oom_group_kill": 0}, 2.0)
        fake_signal = SimpleNamespace(NSIG=32)
        with patch("modport.process_diagnostics.signal", fake_signal):
            diag = diagnose_process_exit(-9, before=before, after=after, exclusive_scope=True)
            self.assertEqual("confirmed_oom", diag.classification)

    def test_windows_sandboxed_build_command_dispatches_to_windows_build_without_bwrap(self):
        from modport import build_environment as be
        from modport.opencode_shell_mcp import _build_project_command_args
        from modport.triad_contracts import build_cache_mounts_factory

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "run-win"
            ws = root / "workspaces" / "wt"
            ws.mkdir(parents=True)
            (ws / "gradle" / "wrapper").mkdir(parents=True)
            (ws / "gradle" / "wrapper" / "gradle-wrapper.jar").write_bytes(b"stub")
            (ws / "gradlew.bat").write_text("@echo off\r\n", encoding="utf-8")
            jdk = root / "toolchains" / "jdk21"
            (jdk / "bin").mkdir(parents=True)
            (jdk / "bin" / "java.exe").write_bytes(b"stub-java")
            py_dir = root / "toolchains" / "py"
            py_dir.mkdir(parents=True)
            (py_dir / "python.exe").write_bytes(b"stub-py")
            (py_dir / "python313._pth").write_text("python313.zip\n.\n../runtime\n", encoding="utf-8")

            # Verify python ._pth stripping of ../runtime in materialized sandbox runtime
            mat_py = _materialize_runtime(root, py_dir, "python")
            self.assertEqual((mat_py / "python313._pth").read_text(encoding="utf-8"), "python313.zip\n.\n")

            fake_os = SimpleNamespace(**{k: getattr(be.os, k) for k in dir(be.os) if not k.startswith("__")}, name="nt")
            with patch.object(be, "os", fake_os), \
                 patch("modport.build_environment.shutil.which", return_value=None), \
                 patch("modport.windows_build._materialize_runtime", side_effect=lambda _r, s, k: mat_py if k == "python" else jdk):
                cmd = be._sandboxed_build_command(
                    root,
                    ws,
                    ["bash", "/workspace/gradlew", "--no-daemon", "compileJava"],
                    java_home=jdk,
                    runtime_selection={"environment_id": "a" * 32, "reason": "windows sandbox test"},
                    timeout_seconds=30.0,
                    _defer_shared_lease=True,
                )
            self.assertIn("windows_sandbox", cmd[3])
            spec_path = Path(cmd[cmd.index("--spec") + 1])
            spec_doc = json.loads(spec_path.read_text(encoding="utf-8"))
            self.assertTrue(any("GradleWrapperMain" in a or "gradle-launch.py" in a for a in spec_doc["argv"]))

            # Windows BuildCacheMount factory avoids workspace junctions/reparse points
            with patch("os.name", "nt"):
                self.assertEqual(build_cache_mounts_factory(), ())

            # Windows gradlew.bat & compound wrapper commands normalize cleanly
            self.assertEqual(
                _build_project_command_args(r".\gradlew.bat compileJava"),
                ["bash", "/workspace/gradlew", "compileJava"],
            )
            self.assertEqual(
                _build_project_command_args("gradlew.bat test --info"),
                ["bash", "/workspace/gradlew", "test", "--info"],
            )
            compound = _build_project_command_args(r".\gradlew.bat compileJava && echo done", has_shared_launcher=True)
            self.assertEqual(compound[:2], ["/bin/sh", "-lc"])
            self.assertIn("gradle-launch.py -- /workspace/gradlew compileJava", compound[2])

    def test_msys_and_cygwin_python_raise_explicit_sandbox_diagnostic(self):
        from modport import build_environment as be

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "run-msys"
            ws = root / "workspaces" / "wt"
            ws.mkdir(parents=True)
            fake_os = SimpleNamespace(**{k: getattr(be.os, k) for k in dir(be.os) if not k.startswith("__")}, name="posix")
            for plat in ("msys", "cygwin"):
                with patch.object(be, "os", fake_os), \
                     patch.object(be.sys, "platform", plat), \
                     patch("modport.build_environment.shutil.which", return_value=None):
                    with self.assertRaisesRegex(RuntimeError, r"MSYS2/Cygwin Python cannot run Windows AppContainer or Linux bubblewrap"):
                        be._sandboxed_build_command(
                            root,
                            ws,
                            ["bash", "/workspace/gradlew", "--no-daemon", "compileJava"],
                            _defer_shared_lease=True,
                        )

    def test_windows_file_os_move_uses_zero_flags_for_directories_and_clears_readonly_on_files(self):
        from contextlib import nullcontext
        from modport import platform_files as pf

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src_dir = root / "stage-mdk"
            src_dir.mkdir()
            (src_dir / "build.gradle").write_text("// ok\n", encoding="utf-8")
            dst_dir = root / "mdk"

            move_calls: list[tuple[str, str, int]] = []

            def fake_move(src: str, dst: str, flags: int) -> int:
                move_calls.append((src, dst, int(flags)))
                os.rename(src, dst)
                return 1

            fake_api = SimpleNamespace(MoveFileExW=fake_move)
            fake_pf_os = SimpleNamespace(**{**{k: getattr(os, k) for k in dir(os) if not k.startswith("__")}, "name": "nt"})
            with patch.object(pf, "os", fake_pf_os), \
                 patch.object(pf, "pinned_windows_path", side_effect=lambda *_a, **_kw: nullcontext(1)), \
                 patch("modport.windows_process.kernel32", return_value=fake_api):
                pf.file_os.replace(src_dir, dst_dir)
                self.assertTrue(dst_dir.is_dir())
                self.assertEqual(move_calls[-1][2], 0)

                src_file = root / "tmp.json"
                dst_file = root / "out.json"
                src_file.write_text("new", encoding="utf-8")
                dst_file.write_text("old", encoding="utf-8")
                dst_file.chmod(0o444)
                pf.file_os.replace(src_file, dst_file)
                self.assertEqual(move_calls[-1][2], 1 | 8)
                self.assertEqual(dst_file.read_text(encoding="utf-8"), "new")

    def test_windows_task_scheduler_uses_pythonw_and_attaches_driver_log_stdio(self):
        from modport.desktop_driver import PersistentSupervisor, _ensure_driver_stdio

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            py_dir = root / "python"
            py_dir.mkdir()
            py_exe = py_dir / "python.exe"
            pyw_exe = py_dir / "pythonw.exe"
            py_exe.write_bytes(b"stub")
            pyw_exe.write_bytes(b"stub")

            self.assertEqual(PersistentSupervisor._windowless_python_executable(str(py_exe)), str(pyw_exe))
            self.assertEqual(PersistentSupervisor._console_python_executable(str(pyw_exe)), str(py_exe))

            data_root = root / "data"
            store = DesktopState(data_root)
            iid = "desktop-" + ("c" * 32)
            run_dir = store.run_dir(iid)
            run_dir.mkdir(parents=True)

            saved_out, saved_err = sys.stdout, sys.stderr
            stream = None
            try:
                sys.stdout = None  # type: ignore[assignment]
                sys.stderr = None  # type: ignore[assignment]
                stream = _ensure_driver_stdio(str(data_root), iid)
                self.assertIsNotNone(stream)
                self.assertIsNotNone(sys.stdout)
                self.assertIsNotNone(sys.stderr)
                print("windowless driver log line")
                stream.flush()
            finally:
                sys.stdout, sys.stderr = saved_out, saved_err
                if stream is not None:
                    stream.close()
            self.assertIn("windowless driver log line", (run_dir / "desktop-driver.log").read_text(encoding="utf-8"))


class ProviderProbeErrorDetailTests(unittest.TestCase):
    """Verify connectivity probe preserves and safely formats upstream HTTP error details."""

    def test_probe_extracts_server_error_messages_across_formats_and_redacts_secrets(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from modport.desktop_service import DesktopApplication, _probe_provider_endpoint

        responses: list[tuple[int, str, bytes]] = []

        class FakeProviderHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                status, ctype, payload = responses.pop(0)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeProviderHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_port}/v1"
        try:
            # 1. OpenAI 401 JSON with Invalid API key
            responses.append((
                401,
                "application/json",
                json.dumps({"error": {"message": "Invalid API key", "type": "invalid_request_error", "code": "invalid_api_key"}}).encode("utf-8"),
            ))
            res = _probe_provider_endpoint(base_url=base_url, api_type="openai", api_key="my-bad-key-1234")
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], 401)
            self.assertEqual(res["detail"], "HTTP 401: Invalid API key")

            # 2. Echoed API key and sk- token are redacted while preserving full error explanation
            responses.append((
                401,
                "application/json",
                json.dumps({
                    "error": {
                        "message": "Incorrect API key provided: sk-secret1234567890 and custom-secret-key-9999. You can find your API key at https://platform.openai.com/account/api-keys.",
                        "type": "invalid_request_error",
                        "code": "invalid_api_key",
                    }
                }).encode("utf-8"),
            ))
            res = _probe_provider_endpoint(base_url=base_url, api_type="openai", api_key="custom-secret-key-9999")
            self.assertFalse(res["ok"])
            self.assertIn("Incorrect API key provided: [REDACTED] and [REDACTED].", res["detail"])
            self.assertIn("(invalid_api_key)", res["detail"])
            self.assertNotIn("sk-secret1234567890", res["detail"])
            self.assertNotIn("custom-secret-key-9999", res["detail"])

            # 3. Anthropic 401 JSON
            responses.append((
                401,
                "application/json",
                json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}).encode("utf-8"),
            ))
            res = _probe_provider_endpoint(base_url=base_url, api_type="anthropic", api_key="anthro-bad")
            self.assertFalse(res["ok"])
            self.assertEqual(res["detail"], "HTTP 401: invalid x-api-key (authentication_error)")

            # 4. Gemini JSON array wrapper
            responses.append((
                401,
                "application/json",
                json.dumps([{"error": {"code": 401, "message": "API key not valid.", "status": "UNAUTHENTICATED"}}]).encode("utf-8"),
            ))
            res = _probe_provider_endpoint(base_url=base_url, api_type="openai-compatible", api_key="gem-bad")
            self.assertFalse(res["ok"])
            self.assertEqual(res["detail"], "HTTP 401: API key not valid. (UNAUTHENTICATED)")

            # 5. Bailian / FastAPI / OAuth2 error shapes
            responses.append((
                401,
                "application/json",
                json.dumps({"code": "InvalidApiKey", "message": "Invalid API-key provided."}).encode("utf-8"),
            ))
            res = _probe_provider_endpoint(base_url=base_url, api_type="openai-compatible", api_key="dash-bad")
            self.assertEqual(res["detail"], "HTTP 401: Invalid API-key provided.")

            responses.append((
                401,
                "application/json",
                json.dumps({"detail": "Invalid API key"}).encode("utf-8"),
            ))
            res = _probe_provider_endpoint(base_url=base_url, api_type="openai-compatible", api_key="fast-bad")
            self.assertEqual(res["detail"], "HTTP 401: Invalid API key")

            responses.append((
                401,
                "application/json",
                json.dumps({"error": "invalid_token", "error_description": "Token expired"}).encode("utf-8"),
            ))
            res = _probe_provider_endpoint(base_url=base_url, api_type="openai-compatible", api_key="tok-bad")
            self.assertEqual(res["detail"], "HTTP 401: Token expired (invalid_token)")

            # 6. Plain text 401 body
            responses.append((401, "text/plain; charset=utf-8", b"Invalid API key\n"))
            res = _probe_provider_endpoint(base_url=base_url, api_type="openai-compatible", api_key="plain-bad")
            self.assertEqual(res["detail"], "HTTP 401: Invalid API key")

            # 7. Empty 401 body falls back to HTTP status phrase
            responses.append((401, "text/plain", b""))
            res = _probe_provider_endpoint(base_url=base_url, api_type="openai-compatible", api_key="empty-bad")
            self.assertEqual(res["detail"], "HTTP 401 Unauthorized")

            # 8. HTML gateway error page extracts <title> without raw markup
            responses.append((
                502,
                "text/html",
                b"<!DOCTYPE html><html><head><title>502 Bad Gateway</title></head><body><h1>502 Bad Gateway</h1></body></html>",
            ))
            res = _probe_provider_endpoint(base_url=base_url, api_type="openai-compatible", api_key=None)
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], 502)
            self.assertEqual(res["detail"], "HTTP 502: Bad Gateway")

            # 9. HTTP 200 carrying an application-level error payload without models is reported as failure
            responses.append((
                200,
                "application/json",
                json.dumps({"error": {"message": "Invalid API key"}}).encode("utf-8"),
            ))
            res = _probe_provider_endpoint(base_url=base_url, api_type="openai-compatible", api_key="wrap-bad")
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], 200)
            self.assertEqual(res["detail"], "HTTP 200: Invalid API key")

            # 10. HTTP 200 with models succeeds
            responses.append((
                200,
                "application/json",
                json.dumps({"data": [{"id": "gpt-5.4"}, {"id": "gpt-5.4-mini"}]}).encode("utf-8"),
            ))
            res = _probe_provider_endpoint(base_url=base_url, api_type="openai", api_key="good-key")
            self.assertTrue(res["ok"])
            self.assertEqual(res["models"], ["gpt-5.4", "gpt-5.4-mini"])

            # 11. Saved provider key resolved server-side is redacted if echoed back by upstream
            with tempfile.TemporaryDirectory() as tmp:
                app = DesktopApplication(Path(tmp) / "probe-redaction", operations=InertOperations(), supervisor=InertSupervisor())
                try:
                    settings = app.request("GET", "/api/model-settings")
                    providers = []
                    for item in settings["providers"]:
                        row = {k: v for k, v in item.items() if k != "api_key_configured"}
                        if row["id"] == settings["providers"][0]["id"]:
                            row["api_key"] = "saved-host-secret-9876"
                        providers.append(row)
                    app.request("POST", "/api/model-settings", {"providers": providers, "model_config": settings["model_config"]})
                    responses.append((
                        401,
                        "application/json",
                        json.dumps({"error": {"message": "Invalid API key: saved-host-secret-9876"}}).encode("utf-8"),
                    ))
                    probed = app.request("POST", "/api/model-settings/probe", {
                        "provider_id": providers[0]["id"],
                        "base_url": base_url,
                        "api_type": "openai",
                    })
                    self.assertFalse(probed["ok"])
                    self.assertEqual(probed["detail"], "HTTP 401: Invalid API key: [REDACTED]")
                    self.assertNotIn("saved-host-secret-9876", probed["detail"])
                finally:
                    app.remote_monitor.stop()
        finally:
            server.shutdown()
            server.server_close()

    def test_probe_handles_empty_exception_and_invalid_port(self):
        from modport.desktop_service import _probe_provider_endpoint
        from modport.desktop_i18n import language_scope

        with patch("modport.desktop_service.fetch_bounded_bytes", side_effect=TimeoutError()):
            res = _probe_provider_endpoint(base_url="https://api.example.com/v1", api_type="openai", api_key="secret-key-9999")
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], 0)
            self.assertEqual(res["detail"], "TimeoutError")

        with patch("modport.desktop_service.fetch_bounded_bytes", side_effect=ValueError("bad header secret-key-9999")):
            res = _probe_provider_endpoint(base_url="https://api.example.com/v1", api_type="openai", api_key="secret-key-9999")
            self.assertFalse(res["ok"])
            self.assertEqual(res["detail"], "bad header [REDACTED]")

        with language_scope("en"):
            with self.assertRaisesRegex(ValueError, "Provider URL must be HTTP"):
                _probe_provider_endpoint(base_url="http://example.com:99999/v1", api_type="openai", api_key=None)

    def test_probe_reads_large_models_catalog_and_settings_accept_safe_custom_reasoning_efforts(self):
        from modport.desktop_model_settings import ModelSettingsStore, validate_providers
        from modport.desktop_service import _probe_provider_endpoint

        large_payload = json.dumps(
            {"data": [{"id": f"vendor/model-{i:03d}"} for i in range(150)]}
        ).encode("utf-8")
        with patch(
            "modport.desktop_service.fetch_bounded_bytes",
            return_value=(large_payload, 200, {"content-type": "application/json"}, "https://api.example.com/v1/models"),
        ):
            res = _probe_provider_endpoint(base_url="https://api.example.com/v1", api_type="openai-compatible", api_key=None)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["models"]), 150)
        self.assertEqual(res["models"][0], "vendor/model-000")
        self.assertEqual(res["models"][-1], "vendor/model-149")

        providers = validate_providers(
            [
                {
                    "id": "custom",
                    "name": "Custom",
                    "api_type": "openai-compatible",
                    "base_url": "https://api.example.com/v1",
                    "models": [
                        {
                            "id": "demo-model",
                            "context_window": 272000,
                            "max_output_tokens": 32000,
                            "reasoning_efforts": ["none", "high", "budget_16k"],
                        }
                    ],
                }
            ]
        )
        self.assertEqual(providers[0]["models"][0]["reasoning_efforts"], ["none", "high", "budget_16k"])

        with tempfile.TemporaryDirectory() as tmp:
            store = ModelSettingsStore(Path(tmp) / "custom-effort")
            saved = store.save(
                {
                    "providers": providers,
                    "model_config": {
                        "default": {"model": "custom/demo-model", "reasoning_effort": "budget_16k"},
                        "roles": {},
                        "stages": {},
                    },
                }
            )
            self.assertEqual(saved["model_config"]["default"]["reasoning_effort"], "budget_16k")

        for bad_effort in ("", "has space", "{env:SECRET}", "high;rm"):
            with self.subTest(bad_effort=bad_effort), self.assertRaisesRegex(ValueError, "Invalid model reasoning efforts"):
                validate_providers(
                    [
                        {
                            "id": "custom",
                            "name": "Custom",
                            "api_type": "openai-compatible",
                            "base_url": "https://api.example.com/v1",
                            "models": [
                                {
                                    "id": "demo-model",
                                    "context_window": 128000,
                                    "max_output_tokens": 16384,
                                    "reasoning_efforts": [bad_effort],
                                }
                            ],
                        }
                    ]
                )

    def test_packaged_defaults_use_single_provider_and_inherited_role_resolution(self):
        import modport
        from modport.agent_runtime import build_spec_with_model_policy
        from modport.desktop_model_settings import ModelSettingsStore
        from modport.desktop_service import DesktopApplication
        from modport.model_policy import resolve_model, resolve_role_selection

        packaged_models = Path(modport.__file__).parent / "rules" / "models.json"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "packaged-defaults"
            with patch.dict(os.environ, {"MODPORT_MODEL_CONFIG": str(packaged_models)}, clear=True):
                store = ModelSettingsStore(root)
                initial = store.read()
                self.assertEqual([p["id"] for p in initial["providers"]], ["bailian"])
                roles = initial["model_config"]["roles"]
                self.assertNotIn("subagent", roles)
                self.assertNotIn("contract_review", roles)
                self.assertNotIn("supervisor", roles)
                self.assertEqual(initial["model_config"]["default"], roles["coder"])

                clean_providers = [
                    {k: v for k, v in item.items() if k != "api_key_configured"}
                    for item in initial["providers"]
                ]
                saved = store.save({"providers": clean_providers, "model_config": initial["model_config"]})
                self.assertEqual([p["id"] for p in saved["providers"]], ["bailian"])

                # Inherited roles dynamically follow planner / coder at runtime and in bootstrap.
                split_policy = {
                    "default": {"model": "bailian/deepseek-v4-flash-0731", "reasoning_effort": "low"},
                    "roles": {
                        "planner": {"model": "bailian/deepseek-v4-flash-0731", "reasoning_effort": "xhigh"},
                        "coder": {"model": "bailian/deepseek-v4-flash-0731", "reasoning_effort": "low"},
                        "summary": {"model": "bailian/deepseek-v4-flash-0731", "reasoning_effort": "medium"},
                    },
                    "stages": {},
                }
                self.assertEqual(resolve_model(split_policy, "planner"), ("bailian/deepseek-v4-flash-0731", "xhigh"))
                self.assertEqual(resolve_model(split_policy, "contract_review"), ("bailian/deepseek-v4-flash-0731", "xhigh"))
                self.assertEqual(resolve_model(split_policy, "code_review"), ("bailian/deepseek-v4-flash-0731", "xhigh"))
                self.assertEqual(resolve_model(split_policy, "skill_review"), ("bailian/deepseek-v4-flash-0731", "xhigh"))
                self.assertEqual(resolve_model(split_policy, "supervisor"), ("bailian/deepseek-v4-flash-0731", "xhigh"))
                self.assertEqual(resolve_model(split_policy, "subagent"), ("bailian/deepseek-v4-flash-0731", "low"))
                self.assertEqual(resolve_role_selection(split_policy, "supervisor")["reasoning_effort"], "xhigh")

                spec = build_spec_with_model_policy(split_policy)
                self.assertEqual(spec["agents"]["code_review"]["runtime"]["reasoning"], "xhigh")
                self.assertEqual(spec["agents"]["skill_review"]["runtime"]["reasoning"], "xhigh")
                self.assertEqual(spec["agents"]["supervisor"]["runtime"]["reasoning"], "xhigh")
                self.assertEqual(spec["agents"]["coder"]["runtime"]["reasoning"], "low")
                self.assertEqual(spec["agents"]["coder"]["runtime"]["compaction_reasoning"], "medium")

                store.save({"providers": clean_providers, "model_config": split_policy})
                app = DesktopApplication(root, operations=InertOperations(), supervisor=InertSupervisor())
                with patch.object(app, "environment", return_value={"ready": True, "checks": []}):
                    boot = app.request("GET", "/api/bootstrap")
                by_role = {entry["id"]: entry["selection"] for entry in boot["roles"]}
                self.assertEqual(by_role["contract_review"]["reasoning_effort"], "xhigh")
                self.assertEqual(by_role["supervisor"]["reasoning_effort"], "xhigh")
                self.assertEqual(by_role["subagent"]["reasoning_effort"], "low")


if __name__ == '__main__':
    unittest.main()
