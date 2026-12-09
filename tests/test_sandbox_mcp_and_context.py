"""OpenCode sandbox bindings, shell MCP, git containment, and Windows sandbox tests."""
# --- Source: test_opencode_sandbox_binding.py ---
from concurrent.futures import ThreadPoolExecutor

import json

import os

from pathlib import Path

import shlex

import shutil

import subprocess

import tempfile

import time

import unittest

from unittest.mock import patch

from modport.agent_runtime import AgentRuntimeContext, bind_agent_runtime_context
from modport.execution_budget import current_sdk_context
from modport.opencode_shell_mcp import (
    _run,
    _seed_wrapper_for_project_command,
    build_sandbox_session,
    prepare_sandbox_tool,
)

class OpenCodeSandboxBindingTests(unittest.TestCase):
    def test_actual_sdk_owner_and_readonly_cache_mounts_reach_tool_execution(self):
        self.exercise_preflight(read_only=True)

    def test_actual_coder_execution_uses_shared_mounts_with_write_authority(self):
        self.exercise_preflight(read_only=False)

    def test_recovery_executor_has_actual_sdk_tool_authority_and_readonly_runtime(self):
        result = self.exercise_preflight(read_only=True, stage='code_review')
        self.assertTrue(result['runtime_readonly'])

    def exercise_preflight(self, *, read_only, stage='code_review'):
        if os.name == 'nt' or not shutil.which('bwrap'):
            self.skipTest('Linux Bubblewrap namespace validation')
        probe = subprocess.run(['bwrap', '--ro-bind', '/', '/', '--unshare-pid', '/bin/true'],
                               text=True, capture_output=True)
        if probe.returncode and 'Operation not permitted' in probe.stderr:
            self.skipTest('sandbox does not permit namespace creation')
        self.assertEqual(0, probe.returncode, probe.stderr)

        script = '''import json, os
from pathlib import Path
values = {name: os.environ[name] for name in (
    'MODPORT_BUILD_ROOT', 'MODPORT_PROJECT_CACHE_ROOT', 'MODPORT_GRADLE_BUILD_CACHE')}
for value in values.values():
    directory = Path(value)
    (directory / 'mcp-preflight.txt').write_text('host granted output')
try:
    Path('/workspace/product.txt').write_text('forbidden edit')
    readonly = False
except OSError:
    readonly = True
runtime = Path(os.environ['MODPORT_TARGET_RUNTIME_DIR'])
try:
    (runtime / 'retained-probe.txt').write_text('forbidden runtime edit')
    runtime_readonly = False
except OSError:
    runtime_readonly = True
print(json.dumps({'values': values, 'readonly': readonly,
                 'runtime_readonly': runtime_readonly,
                 'execution_id': os.environ['MODPORT_EXECUTION_ID'],
                 'execution_nonce': os.environ['MODPORT_EVIDENCE_NONCE'],
                 'host_hidden': not Path('/root').exists() and not Path('/etc/shadow').exists()}))
'''
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = base / 'run'
            workspace = root / '.modport/sdk/workspaces/ephem-1/workspace'
            workspace.mkdir(parents=True)
            (workspace / 'product.txt').write_text('original product', encoding='utf-8')
            (root / 'artifacts').mkdir()
            (root / 'artifacts/locked-manifest.json').write_text(json.dumps({
                'minecraft_version': '26.1', 'neoforge_version': '26.1.0.19-beta',
                'gradle_version': '9.2.1',
                'request': {'source_repository': 'https://example.invalid/mcp-probe.git'}}), encoding='utf-8')
            cmd_id = f'mcp-run:{stage}:1'
            rt_ctx = AgentRuntimeContext(run_dir=root, storage_root=base / 'host', deadline_epoch=time.time() + 60)
            with bind_agent_runtime_context(rt_ctx):
                session = build_sandbox_session(
                    root, workspace, cmd_id, 20.0,
                    read_only=read_only, storage_root_override=base / 'host',
                )
                def tool_process_boundary():
                    if current_sdk_context() is not None:
                        raise AssertionError('MCP boundary inherited SDK context')
                    if _seed_wrapper_for_project_command(session, './gradlew help', 1) is not None:
                        raise AssertionError('shared MCP execution seeded a private phase cache')
                    return _run(session, 'python3 -c ' + shlex.quote(script), 15)
                with ThreadPoolExecutor(max_workers=1) as executor:
                    tool_result = executor.submit(tool_process_boundary).result(timeout=20)
            self.assertEqual(0, tool_result['exit_code'], repr(tool_result))
            observed = json.loads(tool_result['stdout'])
            self.assertEqual(cmd_id, observed['execution_id'])
            self.assertEqual(tool_result['execution_nonce'], observed['execution_nonce'])
            self.assertEqual(read_only, observed['readonly'])
            self.assertTrue(observed['host_hidden'])
            self.assertEqual('original product' if read_only else 'forbidden edit',
                             (workspace / 'product.txt').read_text(encoding='utf-8'))
            self.assertFalse((root / 'toolchains/gradle-cache').exists())
            return observed

    def test_preparation_rejects_outside_workspace_and_invalid_command_id(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'run'
            root.mkdir()
            outside = Path(temporary) / 'outside'
            outside.mkdir()
            with self.assertRaisesRegex(ValueError, 'isolated project directory|outside'):
                prepare_sandbox_tool(root, outside, 'run:review:1', 10)
            ws = root / 'workspaces/w1'
            ws.mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, 'command identity'):
                prepare_sandbox_tool(root, ws, '../bad', 10)


# --- Source: test_opencode_shell_mcp.py ---
from pathlib import Path

from hashlib import sha256

from io import BytesIO

import io

import json

import subprocess

import tempfile

import time

import unittest

import zipfile

from unittest.mock import patch

from modport.environment_wrapper_cache import _gradle_url_hash

from modport.opencode_shell_mcp import (
    _bounded_command, _direct_gradle_wrapper, _dispatch, _read_run_artifact,
    _run, _seed_wrapper_for_project_command, _validate_scope,
    prepare_sandbox_tool,
)

class BoundedCommandTests(unittest.TestCase):
    def test_direct_wrapper_command_uses_verified_host_cache_and_private_home(self):
        url = 'https://services.gradle.org/distributions/gradle-8.1.1-bin.zip'
        archive_output = BytesIO()
        with zipfile.ZipFile(archive_output, 'w') as archive:
            archive.writestr('gradle-8.1.1/bin/gradle', b'fixture launcher')
        archive = archive_output.getvalue()
        digest = sha256(archive).hexdigest()

        class Response:
            status = 200

            def __init__(self):
                self.offset = 0

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def geturl(self):
                return url

            def read(self, limit=-1):
                if limit < 0:
                    limit = len(archive) - self.offset
                result = archive[self.offset:self.offset + limit]
                self.offset += len(result)
                return result

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'run'
            workspace = root / 'worktree'
            properties = workspace / 'gradle/wrapper/gradle-wrapper.properties'
            properties.parent.mkdir(parents=True)
            properties.write_text('distributionUrl=https\\://services.gradle.org/distributions/gradle-8.1.1-bin.zip\n'
                                  f'distributionSha256Sum={digest}\n', encoding='utf-8')
            (root / 'run.json').write_text(json.dumps({
                'format_version': 2, 'run_id': 'run', 'run_dir': str(root),
                'definition': {'workflow_version': 26},
                'request': {'dependency_cache': str(Path(temporary) / 'dependency-cache')},
            }))
            session = {'root': str(root), 'workspace': str(workspace),
                       'command_id': 'run:coder:1', 'deadline_epoch': time.time() + 20}
            with patch('modport.environment_wrapper_cache._open_https_response',
                       return_value=Response()) as opened:
                result = _seed_wrapper_for_project_command(session, './gradlew help', 10)
            self.assertEqual('stored', result['state'])
            opened.assert_called_once()
            zip_path = (root / 'toolchains/gradle-cache/wrapper/dists/gradle-8.1.1-bin'
                        / _gradle_url_hash(url) / 'gradle-8.1.1-bin.zip')
            self.assertEqual(digest, sha256(zip_path.read_bytes()).hexdigest())
            with patch('modport.environment_wrapper_cache._open_https_response',
                       side_effect=AssertionError('hot cache must not download')):
                hot = _seed_wrapper_for_project_command(session, 'bash ./gradlew help', 10)
            self.assertEqual('hit', hot['state'])
            self.assertTrue(zip_path.is_file())


            from modport.handlers import _sandboxed_build_command
            with patch('modport.handlers.shutil.which', return_value='/usr/bin/bwrap'), \
                    patch('modport.dependency_build.dependency_mounts',
                          side_effect=lambda _root, args: ([], args)):
                sandbox = _sandboxed_build_command(
                    root, workspace, ['/bin/sh', '-lc', './gradlew help'])
            self.assertIn('--clearenv', sandbox)
            cache_mount = sandbox.index(str(root / 'toolchains/gradle-cache'))
            self.assertEqual(['--bind', str(root / 'toolchains/gradle-cache'), '/gradle-cache'],
                             sandbox[cache_mount - 1:cache_mount + 2])
            self.assertNotIn(str(Path(temporary) / 'environment-cache'), sandbox)
            with patch('modport.environment_wrapper_cache._open_https_response',
                       side_effect=AssertionError('MCP hot command must not download')), \
                    patch('modport.handlers._sandboxed_build_command', return_value=['/bin/true']), \
                    patch('modport.opencode_shell_mcp._bounded_command', return_value={
                        'exit_code': 0, 'stdout': '', 'stderr': '', 'timed_out': False,
                    }):
                executed = _run(session, './gradlew help', 10)
            self.assertEqual('hit', executed['wrapper_distribution_cache']['state'])
            self.assertTrue((root / executed['artifact_path']).is_file())

            for text in ('echo gradlew', 'grep gradlew file', 'gradlew help',
                         './gradlew help; echo done', 'sh -lc "./gradlew help"'):
                with self.subTest(text=text):
                    self.assertFalse(_direct_gradle_wrapper(text))
                    self.assertIsNone(_seed_wrapper_for_project_command(session, text, 10))
            self.assertTrue(_direct_gradle_wrapper('./gradlew help'))
            self.assertTrue(_direct_gradle_wrapper('sh gradlew help'))

            header = json.loads((root / 'run.json').read_text())
            header['run_id'] = 'another-run'
            (root / 'run.json').write_text(json.dumps(header))
            with self.assertRaisesRegex(ValueError, 'identity'):
                _seed_wrapper_for_project_command(session, './gradlew help', 10)

    def test_wrapper_seed_and_build_setup_share_tool_deadline(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'run'
            workspace = root / 'worktree'
            workspace.mkdir(parents=True)
            session = {'root': str(root), 'workspace': str(workspace),
                       'command_id': 'run:coder:1', 'deadline_epoch': time.time() + 10}

            def slow_seed(*_args):
                time.sleep(0.06)
                return {'state': 'hit'}

            def slow_setup(*_args, **_kwargs):
                time.sleep(0.06)
                return ['/bin/true']

            with patch('modport.opencode_shell_mcp._seed_wrapper_for_project_command',
                       side_effect=slow_seed), \
                    patch('modport.handlers._sandboxed_build_command', side_effect=slow_setup), \
                    patch('modport.opencode_shell_mcp._bounded_command', return_value={
                        'exit_code': 0, 'stdout': '', 'stderr': '', 'timed_out': False,
                    }) as executed:
                result = _run(session, './gradlew help', 3)
            self.assertEqual('hit', result['wrapper_distribution_cache']['state'])
            self.assertLess(executed.call_args.args[2], 2.95)
            self.assertGreater(executed.call_args.args[2], 0)

    def test_host_network_deny_keeps_artifact_reader_but_rejects_project_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'run'
            workspace = root / 'worktree'
            workspace.mkdir(parents=True)
            artifact = root / 'artifacts' / 'summary.txt'
            artifact.parent.mkdir()
            artifact.write_text('synthetic evidence\n')
            with patch.dict('os.environ', {'MODPORT_DENY_NETWORK_TOOLS': '1'}):
                config = prepare_sandbox_tool(root, workspace, 'deny-task', 10)
            descriptor = root / '.modport' / 'sandbox-sessions' / 'deny-task' / 'session.json'
            self.assertIs(json.loads(descriptor.read_text())['allow_project_command'], False)
            requests = [
                {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                 'params': {'name': 'run_project_command',
                            'arguments': {'command': 'touch should-not-exist'}}},
                {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                 'params': {'name': 'read_run_artifact',
                            'arguments': {'path': 'artifacts/summary.txt'}}},
            ]
            result = subprocess.run(config['modport_sandbox']['command'],
                                    input=''.join(json.dumps(row) + '\n' for row in requests),
                                    text=True, capture_output=True, timeout=5, check=False)
            self.assertEqual(0, result.returncode, result.stderr)
            replies = [json.loads(line) for line in result.stdout.splitlines()]
            self.assertEqual(['read_run_artifact', 'query_context_graph'], [tool['name']
                             for tool in replies[0]['result']['tools']])
            self.assertEqual(-32602, replies[1]['error']['code'])
            self.assertFalse((workspace / 'should-not-exist').exists())
            self.assertEqual('synthetic evidence\n',
                             replies[2]['result']['structuredContent']['content_utf8'])

    def test_editable_diagnostic_session_rejects_project_commands_at_mcp_boundary(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'workspaces' / 'diagnosis'
            workspace.mkdir(parents=True)
            artifact = root / 'artifacts' / 'error.txt'
            artifact.parent.mkdir()
            artifact.write_text('confirmed typo')
            config = prepare_sandbox_tool(root, workspace, 'diagnostic', 10,
                                          read_only=False, allow_project_commands=False)
            requests = [
                {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {
                    'name': 'run_project_command', 'arguments': {'command': 'touch forbidden'}}},
                {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {
                    'name': 'read_run_artifact', 'arguments': {'path': 'artifacts/error.txt'}}},
            ]
            completed = subprocess.run(config['modport_sandbox']['command'],
                input=''.join(json.dumps(row) + '\n' for row in requests),
                text=True, capture_output=True, timeout=5, check=True)
            replies = [json.loads(line) for line in completed.stdout.splitlines()]
            self.assertEqual(['read_run_artifact', 'query_context_graph'], [row['name'] for row in replies[0]['result']['tools']])
            self.assertEqual(-32602, replies[1]['error']['code'])
            self.assertFalse((workspace / 'forbidden').exists())
            self.assertEqual('confirmed typo', replies[2]['result']['structuredContent']['content_utf8'])

    def test_legacy_sandbox_descriptor_keeps_default_allow_on_recovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'run'
            workspace = root / 'worktree'
            workspace.mkdir(parents=True)
            with patch.dict('os.environ', {'MODPORT_DENY_NETWORK_TOOLS': '0'}):
                prepare_sandbox_tool(root, workspace, 'legacy-task', 10)
            descriptor = root / '.modport' / 'sandbox-sessions' / 'legacy-task' / 'session.json'
            legacy = json.loads(descriptor.read_text())
            legacy.pop('allow_project_command')
            descriptor.write_text(json.dumps(legacy))
            with patch.dict('os.environ', {'MODPORT_DENY_NETWORK_TOOLS': '0'}):
                prepare_sandbox_tool(root, workspace, 'legacy-task', 10)
            self.assertIs(json.loads(descriptor.read_text())['allow_project_command'], True)
            descriptor.write_text(json.dumps(legacy))
            with patch.dict('os.environ', {'MODPORT_DENY_NETWORK_TOOLS': '1'}):
                with self.assertRaisesRegex(ValueError, 'identity changed'):
                    prepare_sandbox_tool(root, workspace, 'legacy-task', 10)

    def test_registered_mcp_process_reads_utf8_slices_without_extra_verification(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'run'
            workspace = root / 'worktree'
            workspace.mkdir(parents=True)
            artifact = root / 'artifacts' / 'summary.txt'
            artifact.parent.mkdir()
            artifact.write_text('认证摘要中的中文\n', encoding='utf-8')
            config = prepare_sandbox_tool(root, workspace, 'plan-task', 10)
            command = config['modport_sandbox']['command']
            requests = [
                {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                 'params': {'protocolVersion': '2025-06-18'}},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
                {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                 'params': {'name': 'read_run_artifact', 'arguments': {
                     'path': 'artifacts/summary.txt', 'limit': 4}}},
                {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
                 'params': {'name': 'read_run_artifact', 'arguments': {
                     'path': 'artifacts/summary.txt', 'offset': 3}}},
                {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
                 'params': {'name': 'read_run_artifact', 'arguments': {
                     'path': 'artifacts/summary.txt', 'expected_sha256': 'unrequested'}}},
            ]
            result = subprocess.run(command, input=''.join(json.dumps(row) + '\n'
                                    for row in requests), text=True, capture_output=True,
                                    timeout=5, check=False)
            self.assertEqual(0, result.returncode, result.stderr)
            replies = [json.loads(line) for line in result.stdout.splitlines()]
            self.assertEqual([1, 2, 3, 4, 5], [reply['id'] for reply in replies])
            reader = next(tool for tool in replies[1]['result']['tools']
                          if tool['name'] == 'read_run_artifact')
            self.assertNotIn('expected_sha256', reader['inputSchema']['properties'])
            self.assertNotIn('Pass expected_sha256', reader['description'])
            content = replies[2]['result']['structuredContent']
            self.assertNotIn('verified_sha256', content)
            self.assertEqual('认', content['content_utf8'])
            self.assertEqual(3, content['next_offset'])
            self.assertEqual('认证摘要中的中文\n', content['content_utf8']
                + replies[3]['result']['structuredContent']['content_utf8'])
            self.assertTrue(replies[4]['result']['isError'])
            self.assertIn('without additional hash verification',
                replies[4]['result']['structuredContent']['detail'])

    def test_host_artifact_reader_is_bounded_and_rejects_sibling_or_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'run'
            artifacts = root / 'artifacts'
            artifacts.mkdir(parents=True)
            sibling = Path(temporary) / 'sibling' / 'artifacts'
            sibling.mkdir(parents=True)
            target = artifacts / 'fact.txt'
            target.write_text('nonce=48392\n')
            (artifacts / 'linked.txt').symlink_to(target)
            (artifacts / 'hardlinked.txt').hardlink_to(target)
            session = {'root': str(root), 'deadline_epoch': time.time() + 10}
            with self.assertRaisesRegex(ValueError, 'unlinked'):
                _read_run_artifact(session, str(target), 6, 5)
            (artifacts / 'hardlinked.txt').unlink()
            result = _read_run_artifact(session, str(target), 6, 5)
            self.assertEqual('48392', result['content_utf8'])
            self.assertEqual(11, result['next_offset'])
            self.assertEqual('artifacts/fact.txt', result['path'])
            output = io.StringIO()
            with patch('sys.stdout', output):
                _dispatch(session, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                    'params': {'name': 'read_run_artifact',
                                               'arguments': {'path': str(target)}}})
            response = json.loads(output.getvalue())['result']
            self.assertFalse(response['isError'])
            self.assertEqual('nonce=48392\n', response['structuredContent']['content_utf8'])
            tool_list = io.StringIO()
            with patch('sys.stdout', tool_list):
                _dispatch(session, {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
            reader = next(tool for tool in json.loads(tool_list.getvalue())['result']['tools']
                          if tool['name'] == 'read_run_artifact')
            self.assertNotIn('expected_sha256', reader['inputSchema']['properties'])
            for forbidden in (str(sibling / 'fact.txt'), str(artifacts / 'linked.txt'),
                              str(artifacts / '..' / 'secret.txt')):
                with self.subTest(forbidden=forbidden), self.assertRaises((ValueError, OSError)):
                    _read_run_artifact(session, forbidden)

    def test_tool_rejects_run_artifacts_and_path_like_command_ids(self):
        root = Path('/tmp/modport-run')
        with self.assertRaises(ValueError):
            _validate_scope(root, root / 'artifacts', 'command')
        with self.assertRaises(ValueError):
            _validate_scope(root, root / 'worktree', '../command')
        _validate_scope(root, root / 'workspaces' / 'skills' / 'java', 'command:1')

    def test_large_output_is_drained_with_a_bounded_result(self):
        result = _bounded_command(
            ['python3', '-c', 'print("x" * 1000000)'], Path('/tmp'), 5)
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(len(result['stdout']), 32768)
        self.assertTrue(result['stdout_truncated'])

    def test_timeout_ends_command_group(self):
        result = _bounded_command(['/bin/sh', '-c', 'sleep 5'], Path('/tmp'), 0.2)
        self.assertTrue(result['timed_out'])
        self.assertIsNone(result['exit_code'])

    def test_timeout_drains_wrapper_cleanup_without_changing_outcome(self):
        code = ('import signal,time,sys; '
                'signal.signal(signal.SIGTERM, lambda *args: '
                '(print("cleanup observed", flush=True), sys.exit(0))); time.sleep(10)')
        result = _bounded_command(['python3', '-c', code], Path('/tmp'), 0.2,
                                  cleanup_timeout=1)
        self.assertTrue(result['timed_out'])
        self.assertIsNone(result['exit_code'])
        self.assertEqual('cleanup observed\n', result['stdout'])

    def test_cleanup_grace_stays_inside_original_deadline(self):
        code = ('import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                'time.sleep(10)')
        started = time.monotonic()
        result = _bounded_command(['python3', '-c', code], Path('/tmp'), 0.2,
            cleanup_timeout=5, cleanup_deadline_epoch=time.time() + 0.4)
        self.assertTrue(result['timed_out'])
        self.assertLess(time.monotonic() - started, 1.5)

    def test_command_cannot_consume_mcp_protocol_stdin(self):
        result = _bounded_command(['/bin/sh', '-c', 'read value; printf "empty:%s" "$value"'],
                                  Path('/tmp'), 1)
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(result['stdout'], 'empty:')

    def test_tool_result_links_command_to_host_artifact(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'worktree'
            workspace.mkdir()
            session = {'root': str(root), 'workspace': str(workspace),
                       'command_id': 'command:1', 'deadline_epoch': time.time() + 10}
            with patch('modport.handlers._sandboxed_build_command',
                       return_value=['/bin/echo', 'observed']) as sandbox:
                result = _run(session, 'echo observed', 1)
            self.assertEqual('command:1', sandbox.call_args.kwargs['environment']['MODPORT_EXECUTION_ID'])
            self.assertEqual(result['exit_code'], 0)
            self.assertEqual(result['request_command_id'], 'command:1')
            self.assertEqual(result['command_redacted'], 'echo observed')
            self.assertIn('execution_nonce', result)
            self.assertTrue((root / result['artifact_path']).is_file())
            self.assertTrue(result['activity_marker_written'])
            latest = root / '.modport' / 'tool-runs' / 'command:1' / 'latest-receipt.json'
            self.assertEqual({'schema_version': 1, 'command_id': 'command:1',
                              'receipt': Path(result['artifact_path']).name},
                             json.loads(latest.read_text()))

    def test_activity_marker_failure_does_not_repeat_completed_command(self):
        from modport.atomic_resource import atomic_publish_file as real_publish

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'worktree'
            workspace.mkdir()
            session = {'root': str(root), 'workspace': str(workspace),
                       'command_id': 'command:1', 'deadline_epoch': time.time() + 10}

            def write(path, value, **kwargs):
                if Path(path).name == 'latest-receipt.json':
                    raise OSError('activity marker unavailable')
                return real_publish(path, value, **kwargs)

            with patch('modport.handlers._sandboxed_build_command',
                       return_value=['/bin/echo', 'observed']), \
                    patch('modport.opencode_shell_mcp.atomic_publish_file', side_effect=write):
                result = _run(session, 'echo observed', 1)
            self.assertEqual(0, result['exit_code'])
            self.assertFalse(result['activity_marker_written'])
            self.assertTrue((root / result['artifact_path']).is_file())


# --- Source: test_local_workspace_sandbox.py ---
import os

from pathlib import Path

import subprocess

import sys

import tempfile

from types import SimpleNamespace

import unittest

from unittest.mock import patch

from modport.local_workspace_sandbox import (
    _exclusive_output, _synthetic_build_git, convert_workspace_paths, create_windows_stage, linux_workspace_masks,
    prepare_external_build, sensitive_name,
    sync_windows_stage, workspace_inventory, workspace_sensitive_permissions,
)

from modport.windows_build import build_command

from modport.windows_sandbox import SandboxMount, WindowsSandboxSpec, _grant_objects

class LocalWorkspaceSandboxTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / 'selected-project'
        self.source.mkdir()
        self.run = self.root / 'run'
        self.run.mkdir()

    def fixture(self):
        (self.source / 'nested').mkdir()
        (self.source / 'nested' / '.AWS').mkdir()
        (self.source / 'nested' / '.AWS' / 'secret').write_text('private')
        (self.source / '.git').mkdir()
        (self.source / '.git' / 'config').write_text('private repository credentials')
        (self.source / '.env').write_text('private environment')
        (self.source / '.env.example').write_text('example=placeholder')
        (self.source / 'build').mkdir()
        (self.source / 'build' / 'result.jar').write_bytes(b'build output')
        (self.source / '.modport').mkdir()
        (self.source / '.modport' / 'functional-contract.json').write_text('{}')
        (self.source / 'source.java').write_text('original')

    def test_inventory_does_not_visit_excluded_trees_and_preserves_build_protocol(self):
        self.fixture()
        from modport.local_workspace_sandbox import file_os
        original = file_os.scandir
        visited = []
        def scan(directory):
            if os.name != 'nt':
                visited.append(os.readlink('/proc/self/fd/' + str(directory)))
            else:
                visited.append(str(directory.path))
            return original(directory)
        with patch.object(file_os, 'scandir', side_effect=scan):
            visible, excluded = workspace_inventory(self.source)
        self.assertEqual(set(excluded), {Path('.git'), Path('.env'), Path('nested/.AWS')})
        self.assertIn(Path('build/result.jar'), visible)
        self.assertIn(Path('.modport/functional-contract.json'), visible)
        self.assertIn(Path('.env.example'), visible)
        self.assertFalse(any(value.endswith(('.git', '.AWS')) for value in visited))

    def test_linux_masks_sensitive_files_and_directories_readonly(self):
        self.fixture()
        with patch('modport.local_workspace_sandbox._workspace_spec', return_value={
                'mode': 'direct', 'path': str(self.source), 'original_path': str(self.source)}):
            args = linux_workspace_masks(self.run, self.source)
        triples = [args[index:index + 3] for index in range(0, len(args), 3)]
        self.assertEqual({item[2] for item in triples},
                         {'/workspace/.git', '/workspace/.env', '/workspace/nested/.AWS'})
        self.assertTrue(all(item[0] == '--ro-bind' for item in triples))
        for _, source, target in triples:
            source = Path(source)
            if target == '/workspace/.env':
                self.assertEqual(source.read_bytes(), b'')
            else:
                self.assertEqual(list(source.iterdir()), [])

    def test_legacy_workspace_does_not_acquire_local_masks(self):
        with patch('modport.local_workspace_sandbox._workspace_spec', return_value=None):
            self.assertEqual(linux_workspace_masks(self.run, self.source), [])

    def test_visible_links_special_files_and_inventory_limits_fail_closed(self):
        if os.name != 'nt':
            (self.source / 'link').symlink_to(self.root)
            with self.assertRaisesRegex(ValueError, 'unsafe workspace'):
                workspace_inventory(self.source)
            (self.source / 'link').unlink()
            os.mkfifo(self.source / 'fifo')
            with self.assertRaisesRegex(ValueError, 'unsafe workspace'):
                workspace_inventory(self.source)
            (self.source / 'fifo').unlink()
        (self.source / 'one').write_text('one')
        os.link(self.source / 'one', self.source / 'two')
        with self.assertRaisesRegex(ValueError, 'hard-link'):
            workspace_inventory(self.source)
        (self.source / 'two').unlink()
        with patch('modport.local_workspace_sandbox.MAX_ENTRIES', 0):
            with self.assertRaisesRegex(ValueError, 'bounded'):
                workspace_inventory(self.source)

    def test_opencode_rules_deny_actual_mixed_case_secrets_and_keep_examples(self):
        self.fixture()
        rules = workspace_sensitive_permissions(self.source)
        self.assertEqual(rules['read']['nested/.AWS/**'], 'deny')
        self.assertEqual(rules['edit'][str(self.source / '.git')], 'deny')
        self.assertEqual(rules['read']['**/.env.example'], 'allow')
        self.assertTrue(sensitive_name('Credentials.JSON'))
        self.assertFalse(sensitive_name('.modport'))

    def test_native_launcher_uses_trusted_staging_instead_of_original_project_grant(self):
        self.fixture()
        spec = {'mode': 'direct', 'path': str(self.source), 'original_path': str(self.source)}
        with patch('modport.local_workspace_sandbox._workspace_spec', return_value=spec), \
                patch('modport.local_workspace_sandbox._build_staged_command',
                      return_value=['python', '--spec', str(self.run / 'command.json'), '--timeout', '30']):
            command = build_command(self.run, self.source, ['java', 'Main'],
                                    cache_name='gradle-cache', timeout_seconds=30)
        self.assertIn('local_workspace_sandbox', command[3])
        self.assertNotIn('--spec', command)
        self.assertIn('--request', command)

    def test_generic_linux_preparation_binds_only_filtered_run_contained_stage(self):
        self.fixture()
        import json
        observed = {}
        def build(root, stage, args, options, *, windows):
            observed.update(stage=stage, args=args, options=options, windows=windows)
            self.assertFalse((stage / '.git').exists())
            self.assertFalse((stage / '.env').exists())
            return ['bwrap', '--bind', str(stage), '/workspace', '--', *args]
        spec = {'mode': 'direct', 'path': str(self.source), 'original_path': str(self.source)}
        diagnostics = {}
        with patch('modport.local_workspace_sandbox._workspace_spec', return_value=spec), \
                patch('modport.local_workspace_sandbox._build_staged_command', side_effect=build):
            command = prepare_external_build(self.run, self.source,
                ['cat', str(self.source / 'source.java')], timeout_seconds=30,
                environment={'INPUT': str(self.source / 'source.java')}, wrapper_cache_info=diagnostics,
                _native_windows=False)
        request = json.loads(Path(command[-1]).read_text())
        self.assertTrue(observed['stage'].is_relative_to(self.run))
        self.assertEqual(observed['args'], ['cat', '/workspace/source.java'])
        self.assertEqual(observed['options']['environment']['INPUT'], '/workspace/source.java')
        self.assertIs(observed['options']['wrapper_cache_info'], diagnostics)
        self.assertNotIn(str(self.source), request['argv'])
        # A credential appearing later in the original never enters staging.
        (self.source / 'nested' / '.env.local').write_text('late secret')
        self.assertFalse((observed['stage'] / 'nested' / '.env.local').exists())

    def test_path_conversion_obeys_token_and_separator_boundaries_and_windows_case(self):
        convert = lambda value: convert_workspace_paths(value, r'C:\Project', r'D:\Stage', windows=True)
        self.assertEqual(convert(r'C:\PROJECT\src'), r'D:\Stage\src')
        self.assertEqual(convert('c:/project/src'), r'D:\Stage/src')
        self.assertEqual(convert('-Dinput=c:/PROJECT/src'), r'-Dinput=D:\Stage/src')
        self.assertEqual(convert(r'"C:\Project\src"'), r'"D:\Stage\src"')
        self.assertEqual(convert(r'C:\Project-other\src'), r'C:\Project-other\src')
        self.assertEqual(convert(r'prefixC:\Project\src'), r'prefixC:\Project\src')
        self.assertEqual(convert_workspace_paths('/else/root/project/file', '/root/project', '/workspace'),
                         '/else/root/project/file')
        self.assertEqual(convert_workspace_paths('/root/project-other', '/root/project', '/workspace'),
                         '/root/project-other')

    def test_isolated_git_snapshot_has_working_tree_and_version_tag_without_original_secrets(self):
        environment = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                           GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
        def git(*values, env=None, expected=0):
            result = subprocess.run(['git', '-c', 'core.hooksPath=' + os.devnull,
                '-c', 'user.name=Test', '-c', 'user.email=test@localhost', *values],
                cwd=self.source, env=env or environment, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=15)
            self.assertEqual(result.returncode, expected, result.stderr.decode())
            return result.stdout.decode().strip()
        git('init', '--template=')
        (self.source / '.env').write_text('historical-only-secret')
        (self.source / 'source.java').write_text('allowed source')
        git('add', '--', '.env', 'source.java')
        git('commit', '-m', 'Original source')
        git('tag', 'v1.2.3')
        private = self.run / 'stage'
        stage, _ = create_windows_stage(self.source, private)
        repository = _synthetic_build_git(self.run, self.source, stage, private)
        isolated = dict(environment, GIT_DIR=str(repository), GIT_WORK_TREE=str(stage), GIT_OPTIONAL_LOCKS='0')
        self.assertEqual(git('status', '--porcelain', env=isolated), '')
        self.assertEqual(git('describe', '--tags', env=isolated), 'v1.2.3')
        self.assertEqual(git('rev-list', '--count', '--all', env=isolated), '1')
        self.assertNotIn('.env', git('ls-tree', '--name-only', 'HEAD', env=isolated))
        git('grep', 'historical-only-secret', 'HEAD', env=isolated, expected=1)
        self.assertEqual(git('log', '-1', '--format=%s', env=isolated), 'Isolated ModPort build inputs')
        self.assertEqual(git('log', '-1', '--format=%s'), 'Original source')
        self.assertEqual((self.source / '.env').read_text(), 'historical-only-secret')

    def test_directory_only_additions_and_deletions_are_synchronized(self):
        (self.source / 'remove-empty').mkdir()
        stage, baseline = create_windows_stage(self.source, self.run / 'stage')
        (stage / 'remove-empty').rmdir()
        (stage / 'add-empty').mkdir()
        (stage / 'add-empty' / 'child').mkdir()
        sync_windows_stage(self.source, stage, baseline)
        self.assertFalse((self.source / 'remove-empty').exists())
        self.assertTrue((self.source / 'add-empty' / 'child').is_dir())

    def test_directory_deletion_preserves_new_concurrent_file_before_any_write(self):
        (self.source / 'remove').mkdir()
        (self.source / 'unchanged').write_text('original')
        stage, baseline = create_windows_stage(self.source, self.run / 'stage')
        (stage / 'remove').rmdir()
        (stage / 'unchanged').write_text('build change')
        (self.source / 'remove' / 'concurrent').write_text('user file')
        with self.assertRaisesRegex(ValueError, 'directory entries'):
            sync_windows_stage(self.source, stage, baseline)
        self.assertEqual((self.source / 'remove' / 'concurrent').read_text(), 'user file')
        self.assertEqual((self.source / 'unchanged').read_text(), 'original')

    def test_directory_deletion_preserves_file_created_after_preflight(self):
        (self.source / 'remove').mkdir()
        stage, baseline = create_windows_stage(self.source, self.run / 'stage')
        (stage / 'remove').rmdir()
        from modport.local_workspace_sandbox import _remove_output_directory
        def remove(source, relative):
            (source / relative / 'concurrent').write_text('user file')
            return _remove_output_directory(source, relative)
        with patch('modport.local_workspace_sandbox._remove_output_directory', side_effect=remove):
            with self.assertRaises(OSError):
                sync_windows_stage(self.source, stage, baseline)
        self.assertEqual((self.source / 'remove' / 'concurrent').read_text(), 'user file')

    def test_staging_drops_credentials_and_syncs_changes_new_outputs_and_deletions(self):
        self.fixture()
        stage, baseline = create_windows_stage(self.source, self.run / 'stage')
        self.assertFalse((stage / '.git').exists())
        self.assertFalse((stage / 'nested' / '.AWS').exists())
        (stage / 'source.java').write_text('built repair')
        self.assertFalse((stage / 'build').exists())
        self.assertFalse((baseline / 'build').exists())
        (stage / 'build' / 'fresh').mkdir(parents=True)
        (stage / 'build' / 'fresh' / 'result.jar').write_bytes(b'new output')
        (stage / '.env').write_text('generated private data')
        sync_windows_stage(self.source, stage, baseline)
        self.assertEqual((self.source / 'source.java').read_text(), 'built repair')
        self.assertEqual((self.source / 'build' / 'result.jar').read_bytes(), b'build output')
        self.assertEqual((self.source / 'build' / 'fresh' / 'result.jar').read_bytes(), b'new output')
        self.assertEqual((self.source / '.env').read_text(), 'private environment')
        self.assertEqual((self.source / '.git' / 'config').read_text(), 'private repository credentials')

    def test_sync_conflict_preserves_all_originals_before_any_write(self):
        self.fixture()
        stage, baseline = create_windows_stage(self.source, self.run / 'stage')
        (stage / 'source.java').write_text('staged')
        (stage / 'build').mkdir()
        (stage / 'build' / 'result.jar').write_text('staged output')
        (self.source / 'source.java').write_text('concurrent user edit')
        with self.assertRaisesRegex(ValueError, 'concurrent workspace edit'):
            sync_windows_stage(self.source, stage, baseline)
        self.assertEqual((self.source / 'source.java').read_text(), 'concurrent user edit')
        self.assertEqual((self.source / 'build' / 'result.jar').read_bytes(), b'build output')

    def test_source_edit_while_reading_stage_output_is_detected_before_write(self):
        (self.source / 'source.java').write_text('original')
        stage, baseline = create_windows_stage(self.source, self.run / 'stage')
        (stage / 'source.java').write_text('staged output')
        from modport.local_workspace_sandbox import _read_file
        def read(root, relative, **options):
            result = _read_file(root, relative, **options)
            if root == stage:
                (self.source / relative).write_text('edit during stage read')
            return result
        with patch('modport.local_workspace_sandbox._read_file', side_effect=read):
            with self.assertRaisesRegex(ValueError, 'concurrent workspace edit'):
                sync_windows_stage(self.source, stage, baseline)
        self.assertEqual((self.source / 'source.java').read_text(), 'edit during stage read')

    @unittest.skipIf(os.name == 'nt', 'portable symlink fixture')
    def test_unsafe_generated_output_is_not_synchronized(self):
        self.fixture()
        stage, baseline = create_windows_stage(self.source, self.run / 'stage')
        (stage / 'build').mkdir()
        (stage / 'build' / 'leak').symlink_to(self.source / '.env')
        with self.assertRaisesRegex(ValueError, 'unsafe workspace'):
            sync_windows_stage(self.source, stage, baseline)
        self.assertFalse((self.source / 'build' / 'leak').exists())

    def test_windows_grants_reject_unfiltered_tree_before_any_acl_mutation(self):
        self.fixture()
        spec = WindowsSandboxSpec([sys.executable], self.source, self.run / 'native',
            [SandboxMount(self.source, '/workspace', False, credential_filtered=True)])
        with self.assertRaisesRegex(RuntimeError, 'excluded entries'):
            _grant_objects(spec)
        stage, _ = create_windows_stage(self.source, self.run / 'stage')
        (stage / 'build').mkdir()
        (stage / 'build' / 'result.jar').write_bytes(b'new build output')
        clean = WindowsSandboxSpec([sys.executable], stage, self.run / 'native',
            [SandboxMount(stage, '/workspace', False, credential_filtered=True)])
        grants = dict(_grant_objects(clean))
        self.assertIn(stage / 'build' / 'result.jar', grants)
        self.assertFalse(any(sensitive_name(path.name) for path in grants))

    @unittest.skipIf(os.name == 'nt', 'portable native API construction probe')
    def test_native_output_handle_excludes_concurrent_writers_and_deleters(self):
        target = self.source / 'result'
        target.write_bytes(b'original')
        calls = []
        def create(path, access, sharing, security, disposition, flags, template):
            calls.append((access, sharing, disposition, flags))
            return os.open(path, os.O_RDWR)
        def information(handle, pointer):
            pointer._obj.attributes = 0
            pointer._obj.links = 1
            return True
        api = SimpleNamespace(CreateFileW=create, GetFileInformationByHandle=information,
                              CloseHandle=os.close)
        bridge = SimpleNamespace(open_osfhandle=lambda handle, flags: handle)
        with patch.dict(sys.modules, {'msvcrt': bridge}), \
                patch('modport.local_workspace_sandbox.os.name', 'nt'), \
                patch('modport.platform_files.pinned_windows_path'), \
                patch('modport.windows_process.kernel32', return_value=api):
            # os.O_BINARY is native-only; use zero in this construction probe.
            with patch.object(os, 'O_BINARY', 0, create=True):
                with _exclusive_output(self.source, Path('result'), delete=True) as descriptor:
                    self.assertEqual(os.read(descriptor, 8), b'original')
        self.assertEqual(calls[0][1], 1)  # FILE_SHARE_READ, no write/delete sharing.
        self.assertTrue(calls[0][0] & 0x10000)  # DELETE on the pinned object.
        self.assertTrue(calls[0][3] & 0x00200000)  # Open reparse object itself.

    def test_staging_keeps_declared_mixed_directory_script_and_never_reads_old_runtime(self):
        import json
        from modport.local_workspace_sandbox import _read_file
        self.fixture()
        script = '.modport/target-sessions/native-reports.gradle'
        (self.source / '.modport/functional-contract.json').write_text(json.dumps({
            'test_evidence': {'TARGET-1': {'test_source_files': [script]}}}))
        target = self.source / script
        target.parent.mkdir()
        target.write_text('tasks.register("nativeReports") {}\n')
        old = self.source / '.modport/target-sessions/old/world/region/r.0.0.mca'
        old.parent.mkdir(parents=True)
        old.write_bytes(b'old runtime' * 10000)
        copied = []
        def read(root, relative, **options):
            copied.append(relative.as_posix())
            return _read_file(root, relative, **options)
        with patch('modport.local_workspace_sandbox._read_file', side_effect=read):
            stage, baseline = create_windows_stage(self.source, self.run / 'stage')
        for tree in (stage, baseline):
            self.assertEqual((tree / script).read_text(), target.read_text())
            self.assertFalse((tree / '.modport/target-sessions/old').exists())
            self.assertFalse((tree / 'build').exists())
        self.assertNotIn('build/result.jar', copied)
        self.assertFalse(any('/old/' in relative for relative in copied))
        (stage / 'source.java').write_text('fresh source')
        sync_windows_stage(self.source, stage, baseline)
        self.assertEqual((self.source / 'source.java').read_text(), 'fresh source')
        self.assertEqual(old.read_bytes(), b'old runtime' * 10000)

    def test_fresh_generated_artifact_replaces_omitted_output_without_recopied_history(self):
        self.fixture()
        stage, baseline = create_windows_stage(self.source, self.run / 'stage')
        (stage / 'build').mkdir()
        (stage / 'build/result.jar').write_bytes(b'fresh artifact')
        sync_windows_stage(self.source, stage, baseline)
        self.assertEqual((self.source / 'build/result.jar').read_bytes(), b'fresh artifact')
        self.assertFalse((baseline / 'build').exists())

    def test_existing_historical_runtime_collision_is_not_overwritten(self):
        old = self.source / '.modport/evidence/history.txt'
        old.parent.mkdir(parents=True)
        old.write_text('immutable earlier evidence')
        stage, baseline = create_windows_stage(self.source, self.run / 'stage')
        (stage / '.modport/evidence').mkdir()
        (stage / '.modport/evidence/history.txt').write_text('fresh result at old path')
        with self.assertRaisesRegex(ValueError, 'concurrent workspace edit'):
            sync_windows_stage(self.source, stage, baseline)
        self.assertEqual(old.read_text(), 'immutable earlier evidence')


# --- Source: test_sandbox_git.py ---
import json

import os

from pathlib import Path

import shlex

import subprocess

import tempfile

import time

import unittest

from unittest.mock import patch

from modport.cleanup import _project_cleanup_workspace

from modport.opencode_shell_mcp import _run

from modport.handlers import _sandboxed_build_command

from modport.sandbox_git import pinned_object_mounts

class SharedGitSandboxTests(unittest.TestCase):
    def git(self, directory, *args):
        return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null',
            '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost', *args],
            cwd=directory, stderr=subprocess.DEVNULL, text=True).strip()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'run'
        self.root.mkdir()
        seed = Path(temporary.name) / 'seed'
        seed.mkdir()
        self.git(seed, 'init', '-q')
        (seed / 'Example.java').write_text('class Example {}\n')
        self.git(seed, 'add', '.')
        self.git(seed, 'commit', '-qm', 'Original source')
        self.git(self.root, 'clone', '--bare', str(seed), 'repository.git')
        self.git(self.root, '--git-dir=repository.git', 'worktree', 'add',
                 '--detach', 'worktree', 'HEAD')
        self.source = self.root / 'worktree'
        self.original_head = self.git(self.source, 'rev-parse', 'HEAD')
        self.workspace = self.root / 'workspaces/code-cleanup/current'
        self.workspace.parent.mkdir(parents=True)
        self.git(self.root, 'clone', '--shared', '--no-checkout', str(self.root / 'repository.git'), str(self.workspace))
        self.git(self.workspace, 'checkout', '--detach', self.original_head)
        _project_cleanup_workspace(self.root, self.workspace)
        self.objects = self.root / 'repository.git/objects'
        self.alternates = self.workspace / '.git/objects/info/alternates'

    def require_namespaces(self):
        argv = ['bwrap', '--unshare-pid']
        for path in ('/usr', '/bin', '/lib', '/lib64'):
            if Path(path).exists():
                argv.extend(['--ro-bind', path, path])
        result = subprocess.run([*argv, '/usr/bin/true'], capture_output=True, text=True)
        if result.returncode and ('Operation not permitted' in result.stderr
                                  or 'Permission denied' in result.stderr):
            self.skipTest('bubblewrap namespace unavailable: ' + result.stderr.strip())
        self.assertEqual(0, result.returncode, result.stderr)

    def run_tool(self, command):
        return _run({'root': str(self.root), 'workspace': str(self.workspace),
            'command_id': 'cleanup:1', 'deadline_epoch': time.time() + 30}, command, 20)

    def test_actual_projected_cleanup_mcp_preserves_baseline_and_shares_only_objects(self):
        self.require_namespaces()
        original_alternates = self.alternates.read_bytes()
        with patch('modport.sandbox_git.shared_git_command',
                   side_effect=lambda _root, _workspace, command, **_options: command):
            before = self.run_tool('GIT_OPTIONAL_LOCKS=0 git status --porcelain')
        self.assertEqual(128, before['exit_code'])
        self.assertIn('bad object HEAD', before['stderr'])
        after = self.run_tool('GIT_OPTIONAL_LOCKS=0 git status --porcelain')
        self.assertEqual(0, after['exit_code'], after)
        self.assertEqual('', after['stdout'])
        head = self.run_tool('git rev-parse HEAD')
        self.assertEqual(0, head['exit_code'], head)
        self.assertEqual(self.original_head, head['stdout'].strip())
        (self.workspace / 'Example.java').write_text('class Example {} // cleaned\n')
        changed = self.run_tool('git diff --no-ext-diff --no-textconv -- Example.java')
        self.assertEqual(0, changed['exit_code'], changed)
        self.assertIn('+class Example {} // cleaned', changed['stdout'])
        private = self.root / 'private-sentinel'
        private.write_text('host-only fixture')
        for path in (self.root / 'repository.git/config', private):
            invisible = self.run_tool('test ! -e ' + shlex.quote(str(path)))
            self.assertEqual(0, invisible['exit_code'], invisible)
        readonly = self.run_tool('touch ' + shlex.quote(str(self.objects / 'write-probe')))
        self.assertNotEqual(0, readonly['exit_code'])
        self.assertIn('Read-only file system', readonly['stderr'])
        self.assertFalse((self.objects / 'write-probe').exists())
        self.assertEqual(original_alternates, self.alternates.read_bytes())
        self.assertEqual([], list((self.workspace / '.git/objects').glob('[0-9a-f][0-9a-f]/*')))
        receipt = json.loads((self.root / changed['artifact_path']).read_text())
        self.assertEqual(0, receipt['exit_code'])
        self.assertIn('+class Example {} // cleaned', receipt['stdout'])
        committed = self.run_tool('git -c user.name=Fixture -c user.email=fixture@localhost '
                                  '-c core.hooksPath=/dev/null commit -am Cleaned')
        self.assertEqual(0, committed['exit_code'], committed)
        descriptors = self.run_tool("python3 -c 'import os; print([os.readlink(\"/proc/self/fd/\"+n) "
            "for n in os.listdir(\"/proc/self/fd\") if n.isdigit() and int(n)>2 "
            "and os.path.exists(\"/proc/self/fd/\"+n)])'")
        self.assertEqual(0, descriptors['exit_code'], descriptors)
        self.assertNotIn(str(self.root), descriptors['stdout'])
        nested = self.workspace / 'nested'
        nested.mkdir()
        self.git(nested, 'init', '-q')
        (nested / 'nested.txt').write_text('independent nested repository\n')
        self.git(nested, 'add', '.')
        self.git(nested, 'commit', '-qm', 'Nested source')
        nested_status = self.run_tool('GIT_OPTIONAL_LOCKS=0 git -C nested status --porcelain')
        self.assertEqual(0, nested_status['exit_code'], nested_status)
        self.assertEqual('', nested_status['stdout'])

    def test_relative_nested_and_cyclic_alternates_are_bounded_and_mounted_once(self):
        middle = self.root / 'workspaces/intermediate/.git/objects'
        (middle / 'info').mkdir(parents=True)
        self.alternates.write_text(os.path.relpath(middle, self.alternates.parent.parent) + '\n')
        (middle / 'info/alternates').write_text(os.path.relpath(self.objects, middle) + '\n')
        (self.objects / 'info/alternates').write_text(str(middle) + '\n')
        with pinned_object_mounts(self.root, self.workspace, readonly=True) as mounts:
            self.assertTrue(mounts)
            self.assertEqual(['--ro-bind-fd'] * 3 + ['--ro-bind-data'], mounts[::3])
            self.assertEqual(len(mounts[2::3]), len(set(mounts[2::3])))
            self.assertIn(str(self.objects), mounts[2::3])

    def test_relative_nested_alternates_work_inside_actual_mcp_sandbox(self):
        self.require_namespaces()
        middle = self.root / 'workspaces/intermediate/.git/objects'
        (middle / 'info').mkdir(parents=True)
        self.alternates.write_text(os.path.relpath(middle, self.alternates.parent.parent) + '\n')
        (middle / 'info/alternates').write_text(os.path.relpath(self.objects, middle) + '\n')
        result = self.run_tool('GIT_OPTIONAL_LOCKS=0 git status --porcelain')
        self.assertEqual(0, result['exit_code'], result)
        self.assertEqual('', result['stdout'])
        self.assertEqual('', result['stderr'])

    def test_alternate_outside_run_is_rejected(self):
        self.alternates.write_text('/usr\n')
        with self.assertRaises(ValueError):
            with pinned_object_mounts(self.root, self.workspace, readonly=True):
                pass
        result = self.run_tool('git status --porcelain')
        self.assertNotEqual(0, result['exit_code'])
        self.assertIn('ValueError', result['stderr'])
        self.assertTrue((self.root / result['artifact_path']).is_file())

    def test_non_object_directory_within_run_is_rejected(self):
        self.alternates.write_text(str(self.root) + '\n')
        with self.assertRaises(ValueError):
            with pinned_object_mounts(self.root, self.workspace, readonly=True):
                pass

    def test_symlinked_object_store_or_alternates_is_rejected(self):
        alias = self.root / 'workspaces/alias/.git/objects'
        alias.parent.mkdir(parents=True)
        alias.symlink_to(self.objects, target_is_directory=True)
        self.alternates.write_text(str(alias) + '\n')
        with self.assertRaises((ValueError, OSError)):
            with pinned_object_mounts(self.root, self.workspace, readonly=True):
                pass
        self.alternates.unlink()
        self.alternates.symlink_to(self.root / 'repository.git/config')
        with self.assertRaises((ValueError, OSError)):
            with pinned_object_mounts(self.root, self.workspace, readonly=True):
                pass

    def test_oversized_alternates_are_rejected(self):
        self.alternates.write_text(str(self.objects) + '\n' * 65537)
        with self.assertRaises(ValueError):
            with pinned_object_mounts(self.root, self.workspace, readonly=True):
                pass

    def test_fifo_alternates_fail_without_waiting_for_a_writer(self):
        self.alternates.unlink()
        os.mkfifo(self.alternates)
        before = time.monotonic()
        with self.assertRaises(ValueError):
            with pinned_object_mounts(self.root, self.workspace, readonly=True):
                pass
        self.assertLess(time.monotonic() - before, 2)

    def test_pinned_alternate_cannot_be_retargeted_to_a_host_directory(self):
        self.require_namespaces()
        middle = self.root / 'workspaces/intermediate/.git/objects'
        middle.mkdir(parents=True)
        (middle / 'marker').write_text('pinned objects')
        private = self.root / 'private'
        private.mkdir()
        (private / 'marker').write_text('host private')
        self.alternates.write_text(str(middle) + '\n')
        with patch('modport.sandbox_git.shared_git_command',
                   side_effect=lambda _root, _workspace, command, **_options: command):
            command = _sandboxed_build_command(self.root, self.workspace,
                ['cat', str(middle / 'marker')], readonly_workspace=True)
        with pinned_object_mounts(self.root, self.workspace, readonly=True) as mounts:
            pinned = middle.with_name('retained-objects')
            middle.rename(pinned)
            middle.symlink_to(private, target_is_directory=True)
            command[command.index('--chdir'):command.index('--chdir')] = mounts
            descriptors = tuple(int(mounts[index + 1]) for index in range(0, len(mounts), 3))
            result = subprocess.run(command, pass_fds=descriptors, capture_output=True,
                                    text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual('pinned objects', result.stdout)


# --- Source: test_sandbox_launch.py ---
import json

import os

from pathlib import Path

from tempfile import TemporaryDirectory

import time

import unittest

from unittest.mock import patch

from types import SimpleNamespace
from modport.sandbox_launch import ephemeral_readonly_mounts, normalize_sandbox_environment, wrap_headless_display

from modport.shared_environment import _local_wrapper_tree_dead, _pid_namespace, shared_environment_lease

class SandboxLaunchTests(unittest.TestCase):
    def test_normalize_injects_execution_identity_and_storage_root(self):
        ctx = SimpleNamespace(ticket_id='exec-abc')
        with patch.dict(os.environ, {'MODPORT_STORAGE_ROOT': '/srv/modport-storage'}):
            env = normalize_sandbox_environment(ctx, {'CUSTOM': '1'})
        self.assertEqual('exec-abc', env['MODPORT_EXECUTION_ID'])
        self.assertEqual(32, len(env['MODPORT_EVIDENCE_NONCE']))
        self.assertEqual('/srv/modport-storage', env['MODPORT_STORAGE_ROOT'])
        self.assertEqual('1', env['CUSTOM'])
        # Caller overrides stay intact.
        explicit = normalize_sandbox_environment(ctx, {'MODPORT_EXECUTION_ID': 'manual', 'MODPORT_EVIDENCE_NONCE': 'fixed'})
        self.assertEqual('manual', explicit['MODPORT_EXECUTION_ID'])
        self.assertEqual('fixed', explicit['MODPORT_EVIDENCE_NONCE'])

    def test_ephemeral_readonly_mounts_only_shadow_existing_build_dirs(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / 'build').mkdir()
            mounts = ephemeral_readonly_mounts(work, readonly_workspace=True)
            self.assertEqual(['--tmpfs', '/workspace/build'], mounts)
            (work / '.gradle').mkdir()
            self.assertEqual(['--tmpfs', '/workspace/build', '--tmpfs', '/workspace/.gradle'],
                             ephemeral_readonly_mounts(work, readonly_workspace=True))
            self.assertEqual([], ephemeral_readonly_mounts(work, readonly_workspace=False))
            self.assertEqual([], ephemeral_readonly_mounts(work, readonly_workspace=True, writable_workspace_paths=('build',)))

    def test_wrap_headless_display_wraps_game_commands_without_display(self):
        with patch.dict(os.environ, {}, clear=True), patch('shutil.which', return_value='/usr/bin/xvfb-run'):
            wrapped = wrap_headless_display(['/bin/sh', '-lc', './gradlew runClient'])
            self.assertIn('xvfb-run', wrapped[2])
            self.assertEqual(['/bin/sh', '-lc', './gradlew compileJava'],
                             wrap_headless_display(['/bin/sh', '-lc', './gradlew compileJava']))
            self.assertEqual(['/bin/sh', '-lc', './gradlew runClient'],
                             wrap_headless_display(['/bin/sh', '-lc', './gradlew runClient'], environment={'DISPLAY': ':9'}))

    def test_stale_env_tagged_occupied_marker_reclaimed_when_wrapper_dead(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            target = root / 'cache' / 'gradle' / '8.14'
            target.mkdir(parents=True)
            target.chmod(0o700)
            marker_dir = root / '.modport-shared-locks'
            # Acquire once so the lock directory exists cleanly, then plant a dead occupied marker.
            with shared_environment_lease(root, [target], deadline_epoch=time.time() + 10) as locks:
                marker = locks[0].with_name('occupied.json')
            dead_marker = {
                'wrapper_pid': 99999999,
                'wrapper_birth': 'dead-birth',
                'pid_ns_ino': _pid_namespace(),
                'env_tagged': True,
                'owner': {
                    'run_dir': str(root), 'run_id': 'r1', 'kernel_path': str(root / 'kernel.sqlite3'),
                    'source_id': 's1', 'execution_id': 'dead-exec-nonexistent-9999', 'attempt': 1, 'fence': 1,
                },
            }
            marker.write_text(json.dumps(dead_marker))
            self.assertTrue(_local_wrapper_tree_dead(dead_marker))
            with shared_environment_lease(root, [target], deadline_epoch=time.time() + 10):
                self.assertFalse(marker.exists())


# --- Source: test_windows_sandbox.py ---
import json

import os

from pathlib import Path

import subprocess

import sys

import tempfile

import unittest

from modport.platform_files import UnsafePathError, assert_no_reparse, safe_open

from modport.windows_sandbox import (
    SandboxMount, WindowsSandboxSpec, run_windows_sandbox, translate_sandbox_paths,
    _grant_objects,
)

class SandboxSpecTests(unittest.TestCase):
    def test_narrow_output_grant_preserves_readonly_product_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            output = workspace / "build"
            output.mkdir(parents=True)
            source = workspace / "product.java"
            source.write_text("immutable input")
            result = output / "result.txt"
            result.write_text("mutable output")
            spec = WindowsSandboxSpec([sys.executable], workspace, root / "host-records",
                [SandboxMount(output, "/output", False),
                 SandboxMount(workspace, "/workspace", True)])
            inventory = dict(_grant_objects(spec))
            self.assertTrue(inventory[workspace])
            self.assertTrue(inventory[source])
            self.assertFalse(inventory[output])
            self.assertFalse(inventory[result])

    def test_conflicting_readonly_grants_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, "read-only"):
                WindowsSandboxSpec([sys.executable], root, root.parent / "private-host-records",
                    [SandboxMount(root, "/workspace", False),
                     SandboxMount(root / "artifact", "/artifact", True)])

    def test_environment_cannot_replace_profile_or_inject_credentials_via_reserved_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, "environment"):
                WindowsSandboxSpec([sys.executable], root, root.parent / "private-host-records",
                    [SandboxMount(root, "/workspace")], environment={"HOME": "/host/home"})
            with self.assertRaisesRegex(ValueError, "network"):
                WindowsSandboxSpec([sys.executable], root, root.parent / "private-host-records",
                    [SandboxMount(root, "/workspace")], network_policy="share-host-all")

    @unittest.skipIf(os.name == "nt", "non-Windows fail-closed behavior")
    def test_no_native_host_shell_fallback_on_linux(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spec = WindowsSandboxSpec([sys.executable, "-c", "raise SystemExit(99)"],
                root, root.parent / "private-host-records", [SandboxMount(root, "/workspace")])
            with self.assertRaisesRegex(RuntimeError, "native Windows"):
                run_windows_sandbox(spec, timeout=1)

    def test_virtual_argument_paths_translate_without_rewriting_shell_language(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mounts = [SandboxMount(root, "/workspace")]
            result = translate_sandbox_paths(["/workspace/gradlew.bat", "-Pdir=/workspace/out",
                                              "/workspace-other"], mounts)
            self.assertEqual(result[0], str(root) + "/gradlew.bat")
            self.assertEqual(result[2], "/workspace-other")

@unittest.skipUnless(os.name == "nt", "requires native Windows AppContainer/Job/NTFS APIs")
class NativeWindowsSecurityTests(unittest.TestCase):
    def _spec(self, root, program, *, timeout=10):
        workspace = root / "workspace"
        workspace.mkdir()
        readonly = root / "readonly"
        readonly.mkdir()
        (readonly / "data").write_text("original")
        # The interpreter needs its standard library and DLL tree. These are
        # explicit read-only grants, not a grant to the host user profile.
        locations = {Path(sys.base_prefix), Path(sys.executable).parent}
        mounts = [SandboxMount(workspace, "/workspace", False),
                  SandboxMount(readonly, "/readonly", True)]
        for index, path in enumerate(sorted(locations, key=str)):
            mounts.append(SandboxMount(path, "/python" + ("-" + str(index) if index else ""), True))
        spec = WindowsSandboxSpec([sys.executable, "-I", "-S", "-c", program],
                                  workspace, root / "host-records", mounts, network_policy="none")
        return run_windows_sandbox(spec, timeout=timeout)

    def test_real_token_allows_workspace_write_but_denies_host_read_and_readonly_write(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            secret = root / "host-secret"
            secret.write_text("do not expose")
            program = (
                "import ctypes,os,pathlib\n"
                "k=ctypes.WinDLL('kernel32',use_last_error=True); "
                "a=ctypes.WinDLL('advapi32',use_last_error=True)\n"
                "k.GetCurrentProcess.restype=ctypes.c_void_p\n"
                "a.OpenProcessToken.argtypes=[ctypes.c_void_p,ctypes.c_uint32,ctypes.c_void_p]\n"
                "a.GetTokenInformation.argtypes=[ctypes.c_void_p,ctypes.c_int,ctypes.c_void_p,ctypes.c_uint32,ctypes.c_void_p]\n"
                "token=ctypes.c_void_p(); assert a.OpenProcessToken(k.GetCurrentProcess(),8,ctypes.byref(token))\n"
                "value=ctypes.c_uint32(); length=ctypes.c_uint32(); "
                "assert a.GetTokenInformation(token,29,ctypes.byref(value),4,ctypes.byref(length)); assert value.value==1\n"
                "pathlib.Path('written').write_text('allowed')\n"
                "def denied(path,write=False):\n"
                " try:\n"
                "  p=pathlib.Path(path); p.write_text('bad') if write else p.read_text()\n"
                " except PermissionError: return\n"
                " raise AssertionError('sandbox permission boundary failed')\n"
                f"denied({str(secret)!r})\n"
                f"denied({str(root / 'readonly' / 'data')!r},True)\n"
                "assert 'MODPORT_SECURITY_TEST_SECRET' not in os.environ\n"
                "print('permission-boundary-enforced')\n"
            )
            previous = os.environ.get("MODPORT_SECURITY_TEST_SECRET")
            os.environ["MODPORT_SECURITY_TEST_SECRET"] = "test-only-secret"
            try:
                result = self._spec(root, program)
            finally:
                if previous is None:
                    os.environ.pop("MODPORT_SECURITY_TEST_SECRET", None)
                else:
                    os.environ["MODPORT_SECURITY_TEST_SECRET"] = previous
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            self.assertIn(b"permission-boundary-enforced", result.stdout)
            self.assertEqual((root / "workspace" / "written").read_text(), "allowed")
            self.assertEqual((root / "readonly" / "data").read_text(), "original")
            record = json.loads((root / "host-records" / "sandbox-lifecycle.json").read_text())
            self.assertEqual(record["state"], "closed")
            self.assertTrue(record["process_cleanup_confirmed"])
            self.assertTrue(record["permissions_cleanup_confirmed"])

    def test_junction_cannot_redirect_anchored_access(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root / "outside"
            outside.mkdir()
            (outside / "secret").write_text("private")
            junction = root / "junction"
            result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
                                    capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            try:
                with self.assertRaises(UnsafePathError):
                    assert_no_reparse(junction)
                with self.assertRaises(UnsafePathError):
                    safe_open(root, "junction/secret")
            finally:
                junction.rmdir()


# --- Source: test_windows_target_authoring.py ---
from contextlib import redirect_stdout

import io

import json

import os

from pathlib import Path

import subprocess

import sys

import tempfile

from types import SimpleNamespace

import unittest

from unittest.mock import patch

from modport.client_harness import client_harness_support_files

from modport import memory_admission

from modport.memory_admission import MemorySnapshot

from modport.workflow import WORKFLOW_VERSION

class WindowsTargetAuthoringTests(unittest.TestCase):
    def test_windows_preflight_does_not_claim_display_opengl_or_audio_success(self):
        source = client_harness_support_files(workflow_version=WORKFLOW_VERSION)['preflight.py']
        namespace = {'__name__': 'portable_fixture'}
        exec(compile(source, 'preflight.py', 'exec'), namespace)
        namespace['os'] = SimpleNamespace(name='nt', environ={})
        output = io.StringIO()
        with redirect_stdout(output), patch.object(sys, 'argv', ['preflight.py', '--game-directory=game']), \
                patch.object(namespace['shutil'], 'which', return_value=None):
            namespace['main']()
        report = json.loads(output.getvalue().removeprefix('MODPORT_CLIENT_PREFLIGHT '))
        self.assertEqual(report['platform'], 'windows')
        self.assertEqual(report['display']['status'], 'unknown')
        self.assertEqual(report['opengl']['status'], 'unknown')
        self.assertEqual(report['audio_devices']['status'], 'unknown')
        self.assertEqual(report['xvfb']['status'], 'not_applicable')
        self.assertFalse(report['acceptance_evidence'])

    def test_generated_client_launcher_native_branch_reaches_workload_without_xvfb(self):
        files = client_harness_support_files(workflow_version=WORKFLOW_VERSION)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            # Actual producer preflight, with only OS identity substituted.
            preflight = files['preflight.py'].replace('def main():',
                'from types import SimpleNamespace\nos = SimpleNamespace(name="nt", environ={})\ndef main():')
            (root/'preflight.py').write_text(preflight)
            namespace = {'__name__': 'portable_fixture', '__file__': str(root/'launch.py')}
            exec(compile(files['launch.py'], 'launch.py', 'exec'), namespace)
            namespace['os'] = SimpleNamespace(name='nt', environ={'PATH': ''}, chmod=os.chmod)
            output = io.StringIO()
            with redirect_stdout(output), patch.object(sys, 'argv',
                    ['launch.py', '--timeout', '5', '--', sys.executable, '-c', 'raise SystemExit(0)']), \
                    patch.object(namespace['shutil'], 'which', side_effect=AssertionError('native launch must not query Xvfb')), \
                    patch.object(namespace['selectors'], 'DefaultSelector', side_effect=AssertionError('native pipes must not use selectors')):
                result = namespace['main']()
            self.assertEqual(result, 0, output.getvalue())
            report = json.loads(output.getvalue().removeprefix('MODPORT_CLIENT_PREFLIGHT '))
            self.assertEqual(report['process_cleanup_scope'], 'outer_host_appcontainer_job')
            self.assertEqual(report['display']['status'], 'unknown')
            self.assertFalse(report['display_owned'])
            self.assertFalse(report['acceptance_evidence'])
            self.assertTrue(all(child.poll() is not None for child in namespace['owned']))

    def test_windows_memory_admission_uses_physical_and_job_available_observation(self):
        with patch.object(memory_admission, 'os', SimpleNamespace(name='nt')), \
                patch('modport.platform_runtime.windows_memory_snapshot', return_value=(123, 456, 'windows_physical+job')) as probe:
            self.assertEqual(memory_admission.host_memory_snapshot(), MemorySnapshot(123, 456, 'windows_physical+job'))
            probe.assert_called_once_with()
        with patch.object(memory_admission, 'os', SimpleNamespace(name='nt')), \
                patch('modport.platform_runtime.windows_memory_snapshot', return_value=(None, None, 'job_query_unavailable')):
            self.assertEqual(memory_admission.host_memory_snapshot(), MemorySnapshot(None, None, 'job_query_unavailable'))

if __name__ == '__main__':
    unittest.main()
