"""Source input preparation, archive reading, analysis, gaps, codemod, and GraphRAG tests."""
from __future__ import annotations

# --- Source: test_source_archive_reader.py ---
from pathlib import Path

import json

import os

import struct

import subprocess

import tempfile

import time

import unittest

import zipfile

from unittest.mock import patch

from modport.opencode_shell_mcp import (
    _dispatch, _read_source_archive, _source_read_deadline, prepare_sandbox_tool, SOURCE_ARCHIVE_MOUNT,
)

class SourceArchiveReaderTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.sources = self.root / 'locked-sources'
        self.sources.mkdir()
        self.archive = self.sources / 'tool' / 'minecraft-patched-26.1.0.19-beta-sources.jar'
        self.archive.parent.mkdir()
        self.member = 'net/minecraft/world/level/block/NetherPortalBlock.java'
        self.text = 'package example;\n// 中文\nclass NetherPortalBlock {}\n'
        with zipfile.ZipFile(self.archive, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(self.member, self.text)
            archive.writestr('config.json', '{"version":"26.1"}\n')
        self.path = SOURCE_ARCHIVE_MOUNT + '/tool/' + self.archive.name
        self.session = {'deadline_epoch': time.time() + 30,
                        'source_archive_roots': {SOURCE_ARCHIVE_MOUNT: str(self.sources)},
                        'allow_project_command': False}

    def test_discovery_listing_and_utf8_member_slices_without_execution_or_checksums(self):
        with patch('modport.opencode_shell_mcp._run', side_effect=AssertionError('no execution')), \
                patch('zipfile.ZipExtFile._update_crc', side_effect=AssertionError('no checksum checks')):
            discovery = _read_source_archive(self.session, SOURCE_ARCHIVE_MOUNT)
            self.assertEqual([self.path], [row['path'] for row in discovery['archives']])
            listing = _read_source_archive(self.session, self.path, limit=1)
            self.assertEqual(self.member, listing['members'][0]['member'])
            self.assertTrue(listing['has_more'])
            remainder = _read_source_archive(self.session, self.path, offset=listing['next_offset'], limit=1)
            self.assertEqual('config.json', remainder['members'][0]['member'])
            self.assertFalse(remainder['has_more'])
            first = _read_source_archive(self.session, self.path, self.member, limit=24)
            second = _read_source_archive(self.session, self.path, self.member,
                                          offset=first['next_offset'])
        self.assertEqual(self.text, first['content_utf8'] + second['content_utf8'])
        self.assertEqual(len(self.text.encode()), second['total_bytes'])
        self.assertEqual('locked_source_archive', first['kind'])
        self.assertTrue(first['read_only'])
        self.assertFalse(any('hash' in key or 'sha' in key for key in first))

    def test_actual_prepared_static_session_exposes_reader_and_rejects_shell(self):
        run = self.root / 'run'
        workspace = run / 'workspaces/diagnosis'
        workspace.mkdir(parents=True)
        (run / 'artifacts').mkdir()
        (run / 'artifacts/locked-manifest.json').write_text(json.dumps({
            'gradle_version': '9.2.1', 'minecraft_version': '26.1',
            'neoforge_version': '26.1.0.19-beta',
            'request': {'source_repository': 'https://example.test/hyperbox'},
        }))
        locked_root = self.root / 'cache/minecraft/26.1/neoforge-26.1.0.19-beta/moddev-artifacts'
        locked_root.mkdir(parents=True)
        fixture = locked_root / self.archive.name
        fixture.write_bytes(self.archive.read_bytes())
        with patch.dict(os.environ, {'MODPORT_STORAGE_ROOT': str(self.root)}):
            config = prepare_sandbox_tool(run, workspace, 'run:diagnosis:1', 20, allow_project_commands=False)
        requests = [
            {'id': 1, 'method': 'tools/list'},
            {'id': 2, 'method': 'tools/call', 'params': {'name': 'read_source_archive',
                'arguments': {'path': SOURCE_ARCHIVE_MOUNT}}},
            {'id': 3, 'method': 'tools/call', 'params': {'name': 'read_source_archive',
                'arguments': {'path': SOURCE_ARCHIVE_MOUNT + '/' + fixture.name, 'member': self.member}}},
            {'id': 4, 'method': 'tools/call', 'params': {'name': 'run_project_command',
                'arguments': {'command': 'touch forbidden'}}},
            {'id': 5, 'method': 'tools/call', 'params': {'name': 'read_source_archive',
                'arguments': {'path': '/root/.codex/config.toml'}}},
        ]
        completed = subprocess.run(config['modport_sandbox']['command'],
            input=''.join(json.dumps(row) + '\n' for row in requests),
            text=True, capture_output=True, timeout=5, check=True)
        replies = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual(['read_run_artifact', 'query_context_graph', 'read_source_archive'],
                         [row['name'] for row in replies[0]['result']['tools']])
        self.assertEqual(SOURCE_ARCHIVE_MOUNT + '/' + fixture.name,
                         replies[1]['result']['structuredContent']['archives'][0]['path'])
        self.assertEqual(self.text, replies[2]['result']['structuredContent']['content_utf8'])
        self.assertEqual(-32602, replies[3]['error']['code'])
        self.assertTrue(replies[4]['result']['isError'])
        self.assertFalse((workspace / 'forbidden').exists())

    def test_rejects_unregistered_roots_paths_and_non_source_archives(self):
        for path in ('/root/source-sources.jar', '/gradle-cache/source-sources.jar',
                     SOURCE_ARCHIVE_MOUNT + '/../secret-sources.jar',
                     SOURCE_ARCHIVE_MOUNT + '/tool//source-sources.jar',
                     SOURCE_ARCHIVE_MOUNT + '/tool/./source-sources.jar',
                     SOURCE_ARCHIVE_MOUNT + '/tool/runtime.jar'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                _read_source_archive(self.session, path)
        with self.assertRaisesRegex(ValueError, 'no locked source'):
            _read_source_archive({'deadline_epoch': time.time() + 30}, self.path)
        forged = {**self.session, 'source_archive_roots': {
            **self.session['source_archive_roots'], '/credentials': str(self.root)}}
        with self.assertRaises(ValueError):
            _read_source_archive(forged, self.path)

    def test_rejects_symlink_ancestors_archives_hardlinks_and_fifo_without_blocking(self):
        alias = self.sources / 'alias'
        alias.symlink_to(self.archive.parent, target_is_directory=True)
        with self.assertRaises(OSError):
            _read_source_archive(self.session, SOURCE_ARCHIVE_MOUNT + '/alias/' + self.archive.name)
        redirected = self.sources / 'redirect-sources.jar'
        redirected.symlink_to(self.archive)
        with self.assertRaises(OSError):
            _read_source_archive(self.session, SOURCE_ARCHIVE_MOUNT + '/' + redirected.name)
        linked = self.sources / 'hardlinked-sources.jar'
        os.link(self.archive, linked)
        with self.assertRaises(ValueError):
            _read_source_archive(self.session, SOURCE_ARCHIVE_MOUNT + '/' + linked.name)
        linked.unlink()
        if hasattr(os, 'mkfifo'):
            fifo = self.sources / 'fifo-sources.jar'
            os.mkfifo(fifo)
            with self.assertRaises(ValueError):
                _read_source_archive(self.session, SOURCE_ARCHIVE_MOUNT + '/' + fifo.name)
        ancestor = self.root / 'alias-root'
        ancestor.symlink_to(self.sources, target_is_directory=True)
        session = {**self.session, 'source_archive_roots': {SOURCE_ARCHIVE_MOUNT: str(ancestor)}}
        with self.assertRaises(OSError):
            _read_source_archive(session, SOURCE_ARCHIVE_MOUNT)

    def test_rejects_missing_duplicate_unsafe_and_non_utf8_members(self):
        with zipfile.ZipFile(self.archive, 'w') as archive:
            archive.writestr('binary.java', b'\xff\xff')
            archive.writestr('../outside.java', 'outside')
            archive.writestr('duplicate.java', 'one')
            with self.assertWarns(UserWarning):
                archive.writestr('duplicate.java', 'two')
        for member in ('missing.java', 'duplicate.java', '../outside.java', 'binary.java'):
            with self.subTest(member=member), self.assertRaises(ValueError):
                _read_source_archive(self.session, self.path, member)

    def test_size_and_offset_bounds_reject_before_large_reads_or_decompression(self):
        with patch('modport.opencode_shell_mcp.MAX_SOURCE_ARCHIVE_BYTES', 20):
            with self.assertRaisesRegex(ValueError, 'file byte bound'):
                _read_source_archive(self.session, self.path, self.member)
        with patch('modport.opencode_shell_mcp.MAX_SOURCE_DIRECTORY_BYTES', 10):
            with self.assertRaisesRegex(ValueError, 'ZIP directory'):
                _read_source_archive(self.session, self.path)
        with patch('modport.opencode_shell_mcp.MAX_SOURCE_MEMBER_BYTES', 10):
            with self.assertRaisesRegex(ValueError, 'bounded readable'):
                _read_source_archive(self.session, self.path, self.member)
        for arguments in ({'offset': -1}, {'offset': True}, {'limit': True}, {'limit': 131073},
                          {'offset': len(self.text.encode()) + 1}, {'limit': 0}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                _read_source_archive(self.session, self.path, self.member, **arguments)

    def test_decompression_skips_prefix_with_bounded_chunks_for_store_and_deflate(self):
        text = 'abcdef\n' * 200_000
        for compression in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            with self.subTest(compression=compression):
                with zipfile.ZipFile(self.archive, 'w', compression=compression) as archive:
                    archive.writestr(self.member, text)
                with patch('zipfile.ZipExtFile._update_crc', side_effect=AssertionError('no checksum checks')):
                    result = _read_source_archive(self.session, self.path, self.member,
                                                   offset=1_000_000, limit=131072)
                self.assertEqual(text[1_000_000:1_131_072], result['content_utf8'])

    def test_expired_and_mid_read_deadlines_return_raw_tool_failure(self):
        with self.assertRaises(TimeoutError):
            _read_source_archive({**self.session, 'deadline_epoch': time.time() - 1}, self.path)
        # The first checks admit the request; a later clock observation ends it.
        with patch('modport.opencode_shell_mcp.time.time', side_effect=[0, 0, 0, 10]):
            with self.assertRaises(TimeoutError):
                _read_source_archive({**self.session, 'deadline_epoch': 30}, self.path, self.member)
        self.archive.write_bytes(b'not a zip archive')
        with patch('modport.opencode_shell_mcp._response') as response:
            _dispatch(self.session, {'id': 1, 'method': 'tools/call', 'params': {
                'name': 'read_source_archive', 'arguments': {'path': self.path, 'member': self.member}}})
        value = response.call_args.kwargs['result']
        self.assertTrue(value['isError'])
        self.assertIn('ZIP directory', value['structuredContent']['detail'])

    def test_wall_clock_rollback_cannot_extend_five_second_read_bound(self):
        with patch('modport.opencode_shell_mcp.time.time', side_effect=[100, 50, 50]), \
                patch('modport.opencode_shell_mcp.time.monotonic', side_effect=[10, 10, 15]):
            check = _source_read_deadline({'deadline_epoch': 200})
            with self.assertRaises(TimeoutError):
                check()

    def test_malformed_zip_metadata_and_deflate_return_tool_feedback(self):
        original = self.archive.read_bytes()
        central = original.index(b'PK\x01\x02')
        broken_directory = original[:central] + b'xxxx' + original[central + 4:]
        name_size, extra_size = struct.unpack_from('<2H', original, 26)
        data_offset = 30 + name_size + extra_size
        broken_deflate = original[:data_offset] + b'\x06\x00' + original[data_offset + 2:]
        for data, error in ((broken_directory, 'BadZipFile'), (broken_deflate, 'error')):
            with self.subTest(error=error):
                self.archive.write_bytes(data)
                with patch('modport.opencode_shell_mcp._response') as response:
                    _dispatch(self.session, {'id': 1, 'method': 'tools/call', 'params': {
                        'name': 'read_source_archive',
                        'arguments': {'path': self.path, 'member': self.member}}})
                result = response.call_args.kwargs['result']
                self.assertTrue(result['isError'])
                self.assertEqual(error, result['structuredContent']['error'])


# --- Source: test_source_context.py ---
import json

from contextlib import redirect_stdout

import io

import os

import subprocess

import sys

from pathlib import Path

from tempfile import TemporaryDirectory

import time

from types import SimpleNamespace

import unittest

from unittest.mock import patch

import zipfile

from modport.opencode_shell_mcp import _dispatch, prepare_sandbox_tool, SOURCE_ARCHIVE_MOUNT

from modport.sdk_compat import sdk_state_db_path

from modport.sdk_workflows import open_modport_workflow_engine

from modport.shared_environment import static_source_contexts

from modport.source_context import _assert_active_owner, _tools, prepare_original_sources

from modport.workflow_version import newest_workflow_version


class SourceContextTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.storage = Path(self.temporary.name)
        self.root = self.storage / 'run'
        (self.root / 'artifacts').mkdir(parents=True)
        self.manifest = {'minecraft_version': '26.1', 'neoforge_version': '26.1.0.19-beta',
            'gradle_version': '9.2.1',
            'java_version': '25', 'request': {'source_minecraft': '1.21',
            'source_loader': 'neoforge', 'source_loader_version': '21.0.113-beta',
            'source_java': '21'}}
        self.write_manifest()
        self.environment = patch.dict(os.environ, {'MODPORT_STORAGE_ROOT': str(self.storage)})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def write_manifest(self):
        (self.root / 'artifacts/locked-manifest.json').write_text(json.dumps(self.manifest))

    def session(self):
        workspace = self.root / 'workspaces/review'
        workspace.mkdir(parents=True, exist_ok=True)
        prepare_sandbox_tool(self.root, workspace, 'review:1', 50, allow_project_commands=False)
        return json.loads((self.root / '.modport/sandbox-sessions/review:1/session.json').read_text())

    def dispatch(self, request):
        with redirect_stdout(io.StringIO()) as stream:
            _dispatch(self.cached_session, {'id': 1, **request})
        return json.loads(stream.getvalue())['result']

    def test_producer_reader_original_target_and_original_only_registration(self):
        for target_present in (True, False):
            with self.subTest(target=target_present):
                if not target_present:
                    self.manifest.pop('minecraft_version')
                    self.manifest.pop('neoforge_version')
                    self.write_manifest()
                contexts = static_source_contexts(self.root,
                    payload={'request': {'source_minecraft': 'wrong'}})
                self.assertEqual('1.21', contexts['original']['minecraft'])
                self.assertEqual('21', contexts['original']['java'])
                for name, context in contexts.items():
                    directory = Path(context['root'])
                    directory.mkdir(parents=True, exist_ok=True)
                    with zipfile.ZipFile(directory / 'platform-sources.jar', 'w') as archive:
                        archive.writestr('net/minecraft/Example.java', '// ' + name)
                    loader = Path(context['loader_sources_root']) / 'artifact'
                    loader.mkdir(parents=True, exist_ok=True)
                    with zipfile.ZipFile(loader / 'loader-sources.jar', 'w') as archive:
                        archive.writestr('net/neoforged/EventHooks.java', '// loader ' + name)
                # Use a fresh assignment descriptor for each producer state.
                if target_present:
                    self.cached_session = self.session()
                else:
                    import shutil
                    shutil.rmtree(self.root / '.modport/sandbox-sessions', ignore_errors=True)
                    shutil.rmtree(self.root / 'workspaces', ignore_errors=True)
                    self.cached_session = self.session()
                tools = self.dispatch({'method': 'tools/list'})['tools']
                self.assertIn('read_source_archive', [row['name'] for row in tools])
                self.assertIn('prepare_source_archive', [row['name'] for row in tools])
                self.assertNotIn('run_project_command', [row['name'] for row in tools])
                for name in contexts:
                    response = self.dispatch({'method': 'tools/call', 'params': {
                        'name': 'read_source_archive', 'arguments': {'context': name,
                        'path': SOURCE_ARCHIVE_MOUNT + '/platform-sources.jar',
                        'member': 'net/minecraft/Example.java'}}})
                    result = response['structuredContent']
                    self.assertEqual('// ' + name, result['content_utf8'])
                    self.assertEqual(name, result['context'])
                    loader = self.dispatch({'method': 'tools/call', 'params': {
                        'name': 'read_source_archive', 'arguments': {'context': name,
                        'source_kind': 'loader', 'path': SOURCE_ARCHIVE_MOUNT + '/artifact/loader-sources.jar',
                        'member': 'net/neoforged/EventHooks.java'}}})['structuredContent']
                    self.assertEqual('// loader ' + name, loader['content_utf8'])
                    self.assertEqual('loader', loader['source_kind'])

    def test_official_tool_can_use_newer_installed_java_without_source_execution(self):
        gradle = self.storage / 'cache/gradle/9.2.1'
        runtime = gradle / 'caches/modules-2/files-2.1/net.neoforged/neoform-runtime/2.0.31/artifact/neoform-runtime-2.0.31-all.jar'
        runtime.parent.mkdir(parents=True)
        runtime.write_bytes(b'official tool fixture')
        java = gradle / 'jdks/imported-25.0.4/bin' / ('java.exe' if os.name == 'nt' else 'java')
        java.parent.mkdir(parents=True)
        java.write_bytes(b'official Java fixture')
        self.assertEqual((runtime, java.parent.parent), _tools('21'))
        self.assertEqual((runtime, java.parent.parent), _tools('17'))

    def test_preparation_selects_gradle_jdk_by_bounded_release_metadata(self):
        gradle = self.storage / 'cache/gradle/9.2.1'
        runtime = gradle / 'caches/modules-2/files-2.1/net.neoforged/neoform-runtime/2.0.31/artifact/neoform-runtime-2.0.31-all.jar'
        runtime.parent.mkdir(parents=True)
        runtime.write_bytes(b'official tool fixture')
        managed = gradle / 'jdks/eclipse_adoptium-25-amd64-linux.2'
        candidates = (
            (managed, b'JAVA_VERSION="25.0.5.1"\r\n'),
            (gradle / 'jdks/eclipse_adoptium-25-ineligible', b'JAVA_VERSION="20.0.5"\n'),
            (gradle / 'jdks/oversize', b'JAVA_VERSION="21"\n' + b'x' * 65536),
        )
        for home, release in candidates:
            launcher = home / 'bin' / ('java.exe' if os.name == 'nt' else 'java')
            launcher.parent.mkdir(parents=True)
            launcher.write_bytes(b'official Java fixture')
            (home / 'release').write_bytes(release)
        if os.name != 'nt':
            linked = gradle / 'jdks/linked'
            (linked / 'bin').mkdir(parents=True)
            (linked / 'bin/java').write_bytes(b'official Java fixture')
            external = self.storage / 'external-release'
            external.write_text('JAVA_VERSION="21"\n')
            (linked / 'release').symlink_to(external)

        session = {'root': str(self.root), 'deadline_epoch': time.time() + 60,
                   'source_archive_contexts': static_source_contexts(self.root)}
        with patch('modport.handlers._sandboxed_build_command', return_value=['sandbox']) as build, \
                patch('modport.platform_runtime.capture_process', return_value=SimpleNamespace(
                    returncode=1, stdout=b'', stderr=b'bounded stop after selecting the JDK')):
            with self.assertRaisesRegex(RuntimeError, 'bounded stop after selecting the JDK'):
                prepare_original_sources(session)
        self.assertEqual(managed, build.call_args.kwargs['java_home'])
        self.assertEqual((runtime, managed), _tools('25'))

    def test_missing_loader_sources_do_not_request_inapplicable_preparation(self):
        self.cached_session = self.session()
        for context in ('original', 'target'):
            response = self.dispatch({'method': 'tools/call', 'params': {
                'name': 'read_source_archive', 'arguments': {'context': context,
                'source_kind': 'loader', 'path': SOURCE_ARCHIVE_MOUNT}}})
            self.assertTrue(response['isError'])
            detail = response['structuredContent']['detail']
            self.assertNotIn('prepare_source_archive', detail)
            self.assertIn('platform' if context == 'original' else 'unavailable', detail)

    def test_missing_loader_feedback_leads_to_embedded_platform_hook_body(self):
        context = static_source_contexts(self.root)['original']
        directory = Path(context['root'])
        directory.mkdir(parents=True)
        with zipfile.ZipFile(directory / 'platform-sources.jar', 'w') as archive:
            archive.writestr('net/neoforged/neoforge/event/EventHooks.java',
                             '// exact locked embedded hook body')
        self.cached_session = self.session()
        response = self.dispatch({'method': 'tools/call', 'params': {
            'name': 'read_source_archive', 'arguments': {'context': 'original',
            'source_kind': 'loader', 'path': SOURCE_ARCHIVE_MOUNT}}})
        self.assertTrue(response['isError'])
        self.assertIn('hook helpers, events and listeners', response['structuredContent']['detail'])
        response = self.dispatch({'method': 'tools/call', 'params': {
            'name': 'read_source_archive', 'arguments': {'context': 'original',
            'source_kind': 'platform', 'path': SOURCE_ARCHIVE_MOUNT + '/platform-sources.jar',
            'member': 'net/neoforged/neoforge/event/EventHooks.java'}}})
        self.assertEqual('// exact locked embedded hook body', response['structuredContent']['content_utf8'])

    def test_preparation_requires_locked_java_and_preserves_raw_failure(self):
        session = {'root': str(self.root), 'deadline_epoch': time.time() + 60,
                   'source_archive_contexts': static_source_contexts(self.root)}
        runtime = self.storage / 'runtime.jar'
        runtime.write_bytes(b'official tool fixture')
        with patch('modport.source_context._tools', return_value=(runtime, self.storage / 'jdk')) as tools, \
                patch('modport.handlers._sandboxed_build_command', return_value=['sandbox']) as sandbox, \
                patch('modport.platform_runtime.capture_process', return_value=SimpleNamespace(
                    returncode=1, stdout=b'', stderr=b'official upstream error')):
            with self.assertRaisesRegex(RuntimeError, 'official upstream error'):
                prepare_original_sources(session)
        tools.assert_called_once_with('21', source_storage_root=self.storage)
        argv = sandbox.call_args.args[2]
        self.assertIn('--neoforge=net.neoforged:neoforge:21.0.113-beta:userdev', argv)
        self.assertTrue(any(arg.startswith('--write-result=gameSourcesWithNeoForge:') for arg in argv))
        self.assertFalse(any('validate' in arg or 'recompile' in arg for arg in argv))
        with self.assertRaisesRegex(ValueError, 'source_java'):
            _tools(None)
        with self.assertRaisesRegex(RuntimeError, 'Java 99'):
            _tools('99')

    def test_original_platform_tool_can_provision_missing_jdk_in_private_storage(self):
        session = {'root': str(self.root), 'deadline_epoch': time.time() + 60,
                   'source_archive_contexts': static_source_contexts(self.root)}
        runtime = self.storage / 'cache/gradle/9.2.1/caches/modules-2/files-2.1/net.neoforged/neoform-runtime/2.0.31/artifact/neoform-runtime-2.0.31-all.jar'
        runtime.parent.mkdir(parents=True)
        runtime.write_bytes(b'official tool fixture')
        managed = self.storage / 'toolchains/jdks/temurin-21'

        def install(root, **options):
            self.assertEqual(self.storage, root)
            self.assertEqual(21, options['feature_version'])
            self.assertEqual('modport', options['scope'])
            self.assertTrue(options['managed_only'])
            self.assertFalse(options['update_os_user_env'])
            (managed / 'bin').mkdir(parents=True)
            (managed / 'release').write_text('JAVA_VERSION="21"\n')
            (managed / 'bin' / ('java.exe' if os.name == 'nt' else 'java')).touch()

        with patch('modport.java_installer.install_java_runtime', side_effect=install), \
                patch('modport.handlers._sandboxed_build_command', side_effect=RuntimeError('stop before launch')) as sandbox:
            with self.assertRaisesRegex(RuntimeError, 'stop before launch'):
                prepare_original_sources(session)
        self.assertEqual(managed, sandbox.call_args.kwargs['java_home'])

    def test_cancelled_sdk_assignment_cannot_start_preparation(self):
        owner = {'run_dir': str(self.root), 'run_id': 'run', 'task_id': 'review',
                 'state_path': str(sdk_state_db_path(self.root)), 'source_id': 'host',
                 'execution_id': 'execution', 'attempt': 1, 'fence': 4}
        row = SimpleNamespace(execution_id='execution', state='cancelled', fence=4,
                              task_id='review', lease_expires_at=time.time() + 60)
        report = SimpleNamespace(summaries=[row], snapshot_consistency='stable', observed_at=time.time())
        session = {'root': str(self.root), 'operation': {}, 'shared_environment_owner': owner,
                   'deadline_epoch': time.time() + 60,
                   'source_archive_contexts': static_source_contexts(self.root)}
        with patch('modport.lifecycle.read_run_availability', return_value=report), \
                patch('modport.platform_runtime.capture_process') as capture:
            with self.assertRaisesRegex(RuntimeError, "SDK execution state is 'cancelled'"):
                prepare_original_sources(session)
            capture.assert_not_called()
            row.state = 'running'
            _assert_active_owner(session)
            row.fence = 5
            with self.assertRaisesRegex(RuntimeError, 'fence 5 differs from bound fence 4'):
                _assert_active_owner(session)
            row.fence = 4
            row.task_id = 'another-task'
            with self.assertRaisesRegex(RuntimeError, "task 'another-task' differs from bound task 'review'"):
                _assert_active_owner(session)
            row.task_id = 'review'
            owner['task_id'] = None
            _assert_active_owner(session)
            for field, wrong, diagnostic in [
                ('task_id', None, 'did not return an execution task ID'),
                ('task_id', '', 'did not return an execution task ID'),
                ('lease_expires_at', None, 'did not return the execution lease expiry'),
                ('lease_expires_at', report.observed_at, 'lease expiry .* has passed'),
            ]:
                with self.subTest(field=field, wrong=wrong):
                    original = getattr(row, field)
                    setattr(row, field, wrong)
                    with self.assertRaisesRegex(RuntimeError, diagnostic):
                        _assert_active_owner(session)
                    setattr(row, field, original)
            report.summaries = []
            with self.assertRaisesRegex(RuntimeError, 'did not return the bound execution'):
                _assert_active_owner(session)
            report.snapshot_consistency = 'concurrent_change'
            with self.assertRaisesRegex(RuntimeError, 'SDK Run changed during the availability observation'):
                _assert_active_owner(session)

    def test_sdk_owner_without_recorder_task_reaches_mcp_with_active_authority(self):
        directory = Path(static_source_contexts(self.root)['original']['root'])
        directory.mkdir(parents=True)
        with zipfile.ZipFile(directory / 'minecraft-patched-21.0.113-beta-sources.jar', 'w') as archive:
            archive.writestr('net/minecraft/Example.java', '// original')
        workspace = self.root / 'workspaces/review'
        workspace.mkdir(parents=True, exist_ok=True)
        request = {'method': 'tools/call', 'params': {'name': 'prepare_source_archive', 'arguments': {}}}
        engine = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            engine.store.create_or_get_run('active-sdk-run', 'modport_migration_workflow', {'run_id': 'active-sdk-run'})
            for cancel in (False, True):
                suffix = 'cancel' if cancel else 'complete'
                task_id = 'sdk-review-' + suffix
                ticket_id = 'root/' + task_id
                command_id = f'active-sdk-run:{task_id}:1'
                engine.store.register_or_invalidate_ticket(
                    run_id='active-sdk-run', ticket_id=ticket_id, scope_path='root',
                    role=task_id, instance_key=None, kind='stage', reworkable=False,
                    owner_loop_key=None, input_digest='d-' + suffix, input_lineage=[], payload={},
                )
                engine.store.set_ticket_state('active-sdk-run', ticket_id, 'running')
                prepare_sandbox_tool(self.root, workspace, command_id, 30, allow_project_commands=False)
                descriptor = self.root / '.modport/sandbox-sessions' / command_id / 'session.json'
                session = json.loads(descriptor.read_text())
                owner = {
                    'run_dir': str(self.root),
                    'run_id': 'active-sdk-run',
                    'task_id': None,
                    'state_path': str(sdk_state_db_path(self.root.resolve())),
                    'source_id': f'modport-workflow-engine:{self.root.resolve()}',
                    'execution_id': command_id,
                    'attempt': 1,
                    'fence': 1,
                }
                session['shared_environment_owner'] = dict(owner)
                self.cached_session = session
                available = self.dispatch(request)
                self.assertFalse(available['isError'], repr(available))
                self.assertEqual('available', available['structuredContent']['status'])
                for field, wrong in [('task_id', 'wrong-task'), ('execution_id', 'another-execution'), ('fence', 2)]:
                    with self.subTest(field=field):
                        self.cached_session = {**session, 'shared_environment_owner': {**owner, field: wrong}}
                        rejected = self.dispatch(request)
                        self.assertTrue(rejected['isError'], repr(rejected))
                if cancel:
                    engine.store.set_ticket_state('active-sdk-run', ticket_id, 'cancelled')
                else:
                    engine.store.settle_ticket(
                        run_id='active-sdk-run', ticket_id=ticket_id, rev=1,
                        role=task_id, instance_key=None, input_digest='d-' + suffix,
                        input_lineage=(), data={'command_id': command_id, 'status': 'completed'},
                        artifacts={}, git_commit=None, session_id=None, invocation_id=None,
                    )
                self.cached_session = session
                rejected_after = self.dispatch(request)
                self.assertTrue(rejected_after['isError'], repr(rejected_after))
        finally:
            engine.close()

    def test_scrubbed_mcp_preparation_uses_explicit_host_storage(self):
        session = self.session()
        self.assertEqual(str(self.storage), session['source_archive_storage_root'])
        directory = Path(session['source_archive_contexts']['original']['root'])
        directory.mkdir(parents=True)
        with zipfile.ZipFile(directory / 'minecraft-patched-21.0.113-beta-sources.jar', 'w') as archive:
            archive.writestr('net/minecraft/Example.java', '// original')
        session.pop('operation', None)
        descriptor = self.root / 'host-diagnostic-session.json'
        descriptor.write_text(json.dumps(session))
        request = {'id': 1, 'method': 'tools/call', 'params': {
            'name': 'prepare_source_archive', 'arguments': {}}}
        command = [sys.executable, '-m', 'modport.opencode_shell_mcp', '--session', str(descriptor)]
        completed = subprocess.run(command, input=json.dumps(request) + '\n', text=True,
                                   capture_output=True, check=True, timeout=5)
        result = json.loads(completed.stdout)['result']
        self.assertFalse(result['isError'])
        self.assertEqual('available', result['structuredContent']['status'])
        self.assertEqual('1.21', result['structuredContent']['stack']['minecraft'])


# --- Source: test_analysis_stages.py ---
from pathlib import Path
import json
import tempfile
import unittest
from modport.analysis_stages import detect_source_preparation, discover_project_topology, validate_preparation
from tests.support.builders import make_run_root, make_step_context


class AnalysisTests(unittest.TestCase):
    def test_preparation_malformed_wire_types_have_actionable_diagnostics(self):
        for document, diagnostic in (
            ([], "preparation: expected JSON object"),
            ({"schema_version": True}, "schema_version 1"),
            ({"schema_version": 1, "version_evidence": {}}, "version_evidence: expected array"),
            ({"schema_version": 1, "version_evidence": ["source line"]}, "expected array of objects"),
        ):
            with self.subTest(document=document), self.assertRaisesRegex(ValueError, diagnostic):
                validate_preparation(document, Path("unused"), {})

    def test_source_versions_require_matching_source_lines_and_request(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "gradle.properties").write_text("forge_version=47.0.1\njava_version=17\n")
            data = {
                "schema_version": 1,
                "source_loader_version": "47.0.1",
                "source_java": "17",
                "version_evidence": [
                    {"field": field, "value": value, "path": "gradle.properties", "line": line}
                    for field, value, line in (("source_loader_version", "47.0.1", 1), ("source_java", "17", 2))
                ],
            }
            self.assertEqual(validate_preparation(data, root, {}), data)
            with self.assertRaisesRegex(ValueError, "conflicts"):
                validate_preparation(data, root, {"source_java": "21"})
            data["version_evidence"][0]["line"] = 2
            with self.assertRaisesRegex(ValueError, "matching"):
                validate_preparation(data, root, {})

    def test_step_preparation_and_step_project_init_extract_versions_and_topology(self):
        with tempfile.TemporaryDirectory() as directory:
            root, sha = make_run_root(
                Path(directory),
                run_id="prep-run",
                files={
                    "gradle.properties": "forge_version=47.3.0\njava_version=17\n",
                    "build.gradle": "java { toolchain { languageVersion = JavaLanguageVersion.of(17) } }\n",
                    "common/build.gradle": "plugins { id 'java' }\n",
                    "neoforge/build.gradle": "plugins { id 'java' }\n",
                    "gradlew": "#!/bin/sh\n",
                },
            )
            prep_ctx = make_step_context(
                root,
                ticket_id="source",
                role="source",
                base_sha=sha,
                input_artifacts={"source_meta": (json.dumps({"request": {}}), ".modport/in/source.json")},
            )
            prep_out = detect_source_preparation(prep_ctx.workspace, {})
            self.assertEqual("47.3.0", prep_out["source_loader_version"])
            self.assertEqual("17", prep_out["source_java"])
            self.assertGreaterEqual(prep_out["evidence_count"], 2)

            proj_ctx = make_step_context(root, ticket_id="codemod_prepare", role="codemod_prepare", base_sha=sha)
            proj_out = discover_project_topology(
                proj_ctx.workspace,
                source={"mod_id": "demo"},
                env={"minecraft_version": "26.1", "neoforge_version": "26.1.0.19-beta", "java_version": 25},
            )
            self.assertEqual(["common", "neoforge"], proj_out["subprojects"])
            self.assertTrue(proj_out["has_gradle_wrapper"])
            self.assertIn("common/build.gradle", proj_out["build_files"])


# --- Source: test_codemod.py ---
import json

from dataclasses import replace

from pathlib import Path

import shutil

import subprocess

import tempfile

import unittest

from unittest.mock import patch

from modport.codemod import (
    CodemodConflictError,
    CodemodRule,
    CodemodSecurityError,
    FORGE_1_20_1,
    NEOFORGE_26_1_2,
    RuleEvidence,
    StaleCodemodPlanError,
    VersionIdentity,
    apply_codemod,
    eventbus_import_rules,
    plan_codemod,
)

FIXTURES = Path(__file__).parent / "fixtures" / "codemod"

class CodemodTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "candidate"
        shutil.copytree(FIXTURES / "multimodule", self.root)

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def evidence():
        return (
            RuleEvidence(
                source="https://example.invalid/pinned-evidence",
                locator="exact fixture",
                supports="the fixture mapping only",
            ),
        )

    def test_builtin_rules_default_to_detect_only_and_report_evidence(self):
        source = self.root / "module-a/src/main/java/example/Primary.java"
        before = source.read_bytes()

        plan = plan_codemod(
            self.root,
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
        )
        report = plan.to_dict()

        self.assertEqual([], report["changes"])
        self.assertEqual(3, len(report["rules"]))
        self.assertTrue(all(rule["mode"] == "detect-only" for rule in report["rules"]))
        self.assertTrue(all(rule["evidence"] for rule in report["rules"]))
        self.assertEqual(3, sum(item["occurrences"] for item in report["skipped"]
                                if item["reason"] == "detect_only"))
        result = apply_codemod(self.root, plan)
        self.assertEqual(0, result.applied_changes)
        self.assertEqual(before, source.read_bytes())

    def test_v20_audited_imports_preserve_comments_and_are_idempotent(self):
        from modport.codemod import audited_import_rules
        rules = audited_import_rules(mode='transform')
        self.assertEqual(8, len(rules))
        path = self.root / 'Audited.java'
        path.write_text('\n'.join('import ' + rule.source_value + ';' for rule in rules)
                        + '\n// import net.minecraftforge.fml.common.Mod;\n')
        plan = plan_codemod(self.root, source_identity=FORGE_1_20_1,
                            target_identity=NEOFORGE_26_1_2, rules=rules)
        apply_codemod(self.root, plan)
        for rule in rules:
            self.assertIn('import ' + rule.target_value + ';', path.read_text())
        self.assertIn('// import net.minecraftforge.fml.common.Mod;', path.read_text())
        again = plan_codemod(self.root, source_identity=FORGE_1_20_1,
                             target_identity=NEOFORGE_26_1_2, rules=rules)
        self.assertEqual((), again.changes)

    def test_explicit_eventbus_transform_is_exact_multimodule_and_idempotent(self):
        plan = plan_codemod(
            self.root,
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            rules=eventbus_import_rules(mode="transform"),
        )

        self.assertEqual(2, len(plan.changes))
        self.assertEqual(64, len(plan.input_sha256))
        self.assertIn("net.neoforged.bus.api.SubscribeEvent", plan.patch)
        self.assertIn("net.neoforged.bus.api.IEventBus", plan.patch)
        self.assertTrue(all(change.before_sha256 != change.after_sha256
                            for change in plan.changes))

        result = apply_codemod(self.root, plan)
        self.assertEqual(2, result.applied_changes)
        primary = (self.root / "module-a/src/main/java/example/Primary.java").read_text()
        secondary = (self.root / "module-b/src/main/java/example/Secondary.java").read_text()
        self.assertIn("import net.neoforged.bus.api.SubscribeEvent;", primary)
        self.assertIn("import net.neoforged.bus.api.EventPriority;", primary)
        self.assertIn("import net.neoforged.bus.api.IEventBus;", secondary)
        self.assertIn("// import net.minecraftforge.eventbus.api.IEventBus;", primary)
        self.assertIn('"import net.minecraftforge.eventbus.api.SubscribeEvent;"', primary)
        self.assertIn("import net.minecraftforge.eventbus.api.EventPriority;\n            \"\"\"", primary)
        self.assertIn("/* import net.minecraftforge.eventbus.api.SubscribeEvent; */", secondary)
        self.assertIn('"net.minecraftforge.eventbus.api.IEventBus"', secondary)

        second = plan_codemod(
            self.root,
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            rules=eventbus_import_rules(mode="transform"),
        )
        self.assertEqual((), second.changes)
        self.assertTrue(all(item.reason == "source_not_found" for item in second.skipped))

    def test_identity_mismatch_never_writes(self):
        plan = plan_codemod(
            self.root,
            source_identity=VersionIdentity("1.20.2", "forge", "48.0.0"),
            target_identity=NEOFORGE_26_1_2,
            rules=eventbus_import_rules(mode="transform"),
        )

        self.assertEqual((), plan.changes)
        self.assertEqual(3, len(plan.skipped))
        self.assertTrue(all(item.reason == "identity_mismatch" for item in plan.skipped))

    def test_version_identity_rejects_ranges_wildcards_and_aliases(self):
        invalid_versions = (
            "47.+",
            "[47.0.1,48.0.0)",
            "(47.0.1,48.0.0]",
            "47.*",
            "latest",
        )
        for version in invalid_versions:
            with self.subTest(version=version):
                with self.assertRaisesRegex(ValueError, "exact|range"):
                    VersionIdentity("1.20.1", "forge", version)

    def test_explicit_resource_rename_rejects_conflicts_and_is_idempotent(self):
        source = "module-a/src/main/resources/data/forge/tags/blocks/example.json"
        target = "module-a/src/main/resources/data/c/tags/blocks/example.json"
        rule = CodemodRule(
            rule_id="rename-one-resource",
            kind="path_rename",
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            source_value=source,
            target_value=target,
            evidence=self.evidence(),
            mode="transform",
        )
        plan = plan_codemod(
            self.root,
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            rules=(rule,),
        )
        self.assertEqual("rename", plan.changes[0].kind)
        self.assertIn("rename from " + source, plan.patch)
        apply_codemod(self.root, plan)
        self.assertFalse((self.root / source).exists())
        self.assertTrue((self.root / target).is_file())

        repeated = plan_codemod(
            self.root,
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            rules=(rule,),
        )
        self.assertEqual((), repeated.changes)
        self.assertEqual("already_applied", repeated.skipped[0].reason)

        (self.root / source).parent.mkdir(parents=True, exist_ok=True)
        (self.root / source).write_text("{}\n", encoding="utf-8")
        with self.assertRaises(CodemodConflictError):
            plan_codemod(
                self.root,
                source_identity=FORGE_1_20_1,
                target_identity=NEOFORGE_26_1_2,
                rules=(rule,),
            )

    def test_json_field_mapping_is_explicit_and_conflict_safe(self):
        metadata = self.root / "metadata.json"
        shutil.copy2(FIXTURES / "json-field.json", metadata)
        rule = CodemodRule(
            rule_id="metadata-field",
            kind="json_field",
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            source_value="oldField",
            target_value="newField",
            evidence=self.evidence(),
            mode="transform",
            files=("metadata.json",),
            object_path=("loader",),
        )
        plan = plan_codemod(
            self.root,
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            rules=(rule,),
        )
        apply_codemod(self.root, plan)
        transformed = json.loads(metadata.read_text(encoding="utf-8"))
        self.assertEqual("value", transformed["loader"]["newField"])
        self.assertNotIn("oldField", transformed["loader"])
        self.assertTrue(transformed["loader"]["untouched"])

        metadata.write_text(
            '{"loader":{"oldField":1,"newField":2}}\n', encoding="utf-8"
        )
        with self.assertRaises(CodemodConflictError):
            plan_codemod(
                self.root,
                source_identity=FORGE_1_20_1,
                target_identity=NEOFORGE_26_1_2,
                rules=(rule,),
            )

    def test_apply_rejects_candidate_changes_after_plan(self):
        plan = plan_codemod(
            self.root,
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            rules=eventbus_import_rules(mode="transform"),
        )
        changed = self.root / "module-a/src/main/java/example/Primary.java"
        changed.write_text(changed.read_text() + "// concurrent edit\n", encoding="utf-8")

        with self.assertRaises(StaleCodemodPlanError):
            apply_codemod(self.root, plan)
        self.assertIn("net.minecraftforge.eventbus.api.SubscribeEvent", changed.read_text())

    def test_apply_rolls_back_prior_file_when_a_later_write_fails(self):
        import modport.codemod as codemod

        plan = plan_codemod(
            self.root,
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            rules=eventbus_import_rules(mode="transform"),
        )
        paths = [self.root / change.path for change in plan.changes]
        before = [path.read_bytes() for path in paths]
        original = codemod._atomic_write
        calls = 0

        def fail_second(path, data, mode):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("fixture write failure")
            return original(path, data, mode)

        with patch("modport.codemod._atomic_write", side_effect=fail_second):
            with self.assertRaisesRegex(OSError, "fixture write failure"):
                apply_codemod(self.root, plan)
        self.assertEqual(before, [path.read_bytes() for path in paths])

    def test_apply_uses_recomputed_bytes_not_private_plan_payload(self):
        plan = plan_codemod(
            self.root,
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            rules=eventbus_import_rules(mode="transform"),
        )
        poisoned_change = replace(plan.changes[0], _after=b"malicious replacement\n")
        poisoned = replace(plan, changes=(poisoned_change, *plan.changes[1:]))

        apply_codemod(self.root, poisoned)
        transformed = (self.root / poisoned_change.path).read_text(encoding="utf-8")
        self.assertNotIn("malicious replacement", transformed)
        self.assertIn("net.neoforged.bus.api", transformed)

    def test_rejects_symlinks_and_unsafe_paths(self):
        outside = Path(self.temporary.name) / "outside.java"
        outside.write_text("class Outside {}\n", encoding="utf-8")
        (self.root / "linked.java").symlink_to(outside)
        with self.assertRaises(CodemodSecurityError):
            plan_codemod(
                self.root,
                source_identity=FORGE_1_20_1,
                target_identity=NEOFORGE_26_1_2,
                rules=eventbus_import_rules(),
            )
        with self.assertRaises(CodemodSecurityError):
            CodemodRule(
                rule_id="unsafe",
                kind="path_rename",
                source_identity=FORGE_1_20_1,
                target_identity=NEOFORGE_26_1_2,
                source_value="../outside.java",
                target_value="inside.java",
            )

    def test_transform_requires_evidence_and_existing_target_import_is_skipped(self):
        with self.assertRaisesRegex(ValueError, "require explicit evidence"):
            CodemodRule(
                rule_id="unsupported-transform",
                kind="java_import",
                source_identity=FORGE_1_20_1,
                target_identity=NEOFORGE_26_1_2,
                source_value="a.b.Source",
                target_value="a.b.Target",
                mode="transform",
            )

        source = self.root / "Duplicate.java"
        source.write_text(
            "import net.minecraftforge.eventbus.api.IEventBus;\n"
            "import net.neoforged.bus.api.IEventBus;\n",
            encoding="utf-8",
        )
        rule = next(rule for rule in eventbus_import_rules(mode="transform")
                    if rule.source_value.endswith("IEventBus"))
        rule = replace(rule, files=("Duplicate.java",))
        plan = plan_codemod(
            self.root,
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            rules=(rule,),
        )
        self.assertEqual((), plan.changes)
        self.assertEqual("target_import_present", plan.skipped[0].reason)

    def test_git_candidates_must_be_clean_and_plan_records_head(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        subprocess.run(
            [
                "git", "-C", str(self.root),
                "-c", "user.name=Codemod Test",
                "-c", "user.email=codemod@example.invalid",
                "commit", "-qm", "fixture",
            ],
            check=True,
        )
        plan = plan_codemod(
            self.root,
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            rules=eventbus_import_rules(),
        )
        self.assertRegex(plan.candidate_revision or "", r"^[0-9a-f]{40}$")

        (self.root / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        with self.assertRaisesRegex(CodemodConflictError, "candidate is dirty"):
            plan_codemod(
                self.root,
                source_identity=FORGE_1_20_1,
                target_identity=NEOFORGE_26_1_2,
                rules=eventbus_import_rules(),
            )

    def test_non_git_workspace_nested_inside_outer_git_repo_returns_no_revision_and_applies(self):
        outer = Path(self.temporary.name) / "outer-repo"
        outer.mkdir()
        subprocess.run(["git", "init", "-q", str(outer)], check=True)
        (outer / "README.md").write_text("outer\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(outer), "add", "README.md"], check=True)
        subprocess.run(
            [
                "git", "-C", str(outer),
                "-c", "user.name=Codemod Test",
                "-c", "user.email=codemod@example.invalid",
                "commit", "-qm", "outer init",
            ],
            check=True,
        )

        nested = outer / "runs" / "ephemeral-ws"
        java_file = nested / "src/main/java/example/Nested.java"
        java_file.parent.mkdir(parents=True)
        java_file.write_text(
            "package example;\nimport net.minecraftforge.eventbus.api.IEventBus;\nclass Nested {}\n",
            encoding="utf-8",
        )

        plan = plan_codemod(
            nested,
            source_identity=FORGE_1_20_1,
            target_identity=NEOFORGE_26_1_2,
            rules=eventbus_import_rules(mode="transform"),
        )
        self.assertIsNone(plan.candidate_revision)
        self.assertEqual(1, len(plan.changes))

        applied = apply_codemod(nested, plan)
        self.assertEqual(1, applied.applied_changes)
        self.assertIn("net.neoforged.bus.api.IEventBus", java_file.read_text(encoding="utf-8"))


# --- Source: test_graph_rag.py ---
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from modport import wiki_knowledge
from modport.graph_rag import (
    ingest_wiki_pages,
    query_context_graph,
    run_graph_path,
    sync_run_graph,
    wiki_graph_path,
)
from modport.knowledge_library import project_entries
from modport.opencode_shell_mcp import _dispatch


def _seed_run_artifacts(root: Path) -> None:
    (root / "artifacts").mkdir(parents=True, exist_ok=True)
    (root / "artifacts" / "development-plan.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tasks": [
                    {
                        "id": "portal-logic",
                        "objective": "Migrate PortalBlock and SubscribeEvent listener",
                        "owned_paths": ["src/main/java/com/example/PortalBlock.java"],
                        "dependencies": [],
                        "issue_ids": ["I-001"],
                        "acceptance": ["Compiles cleanly"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


class GraphRagTests(unittest.TestCase):
    def test_run_traceability_ingestion_and_multihop_query(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            _seed_run_artifacts(root)
            stats = sync_run_graph(root)
            self.assertGreater(stats["nodes"], 0)
            self.assertGreater(stats["edges"], 0)
            self.assertEqual(stats, sync_run_graph(root))

            res = query_context_graph(run_graph_path(root), seed_ids=["portal-logic"], hops=2, limit=20)
            node_ids = {n["node_id"] for n in res["nodes"]}
            self.assertIn("task:portal-logic", node_ids)
            self.assertIn("file:src/main/java/com/example/PortalBlock.java", node_ids)

    def test_wiki_triples_pack_cache_graph_and_symbol_bridging(self):
        entry = {
            "id": "neoforge.eventbus.package",
            "category": "events",
            "summary": "SubscribeEvent moved to net.neoforged.bus.api.SubscribeEvent",
            "applicability": "Mods using Forge @SubscribeEvent",
            "migration": "Replace net.minecraftforge.eventbus.api.SubscribeEvent with net.neoforged.bus.api.SubscribeEvent",
            "compat": "Use NeoForge bus annotations",
            "verification": "Verify event subscriber class compiles",
            "evidence": [
                {
                    "source": "https://docs.neoforged.net/docs/concepts/events",
                    "locator": "EventBus section",
                    "supports": "Package move",
                }
            ],
            "triples": [
                {
                    "subject": "net.minecraftforge.eventbus.api.SubscribeEvent",
                    "predicate": "replaced_by",
                    "object": "net.neoforged.bus.api.SubscribeEvent",
                }
            ],
        }
        validated = project_entries([entry])
        self.assertEqual(1, len(validated))

        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "wiki-lib"
            page_dir = lib / "platform"
            page_dir.mkdir(parents=True)
            page_doc = {
                "schema_version": 1,
                "id": "events-26.1",
                "kind": "platform",
                "source": {"minecraft": "1.20.1", "loader": "forge", "loader_version": "47.4.0"},
                "target": {"minecraft": "26.1", "loader": "neoforge", "loader_version": "26.1.0.19-beta"},
                "entries": validated,
            }
            (page_dir / "events-26.1.json").write_text(json.dumps(page_doc), encoding="utf-8")
            pack_zip = base / "pack.zip"
            wiki_knowledge.build_pack(lib, pack_zip, revision="research-v1")

            cache_root = base / "wiki-cache"
            imported = wiki_knowledge.import_pack(pack_zip, cache_root=cache_root)
            self.assertEqual("available", imported["status"])
            current = json.loads((cache_root / "current.json").read_text(encoding="utf-8"))
            self.assertTrue(wiki_graph_path(cache_root / current["path"]).is_file())

            run_root = base / "run"
            _seed_run_artifacts(run_root)
            refs = wiki_knowledge.prepare_references(
                run_root,
                {"platform": {"source": page_doc["source"], "target": page_doc["target"]}},
                cache_root=cache_root,
                offline=True,
            )
            self.assertIn("wiki:platform", refs)

            q_res = query_context_graph(
                run_graph_path(run_root),
                query="net.neoforged.bus.api.SubscribeEvent",
                domain="wiki",
                hops=1,
                limit=16,
            )
            q_ids = {n["node_id"] for n in q_res["nodes"]}
            self.assertIn("wiki:platform:events-26.1:neoforge.eventbus.package", q_ids)
            self.assertIn("concept:net.minecraftforge.eventbus.api.SubscribeEvent", q_ids)

    def test_mcp_query_context_graph_and_artifact_compile_filter(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            _seed_run_artifacts(root)
            page_sample = {
                "schema_version": 1,
                "id": "sample",
                "kind": "java",
                "source": {"java": "17"},
                "target": {"java": "25"},
                "entries": [
                    {
                        "id": "java.test",
                        "category": "api",
                        "summary": "Java 25 record update",
                        "applicability": "Uses records",
                        "migration": "Use PortalBlock helper",
                        "compat": "Keep signature",
                        "verification": "Compile check",
                        "evidence": [{"source": "https://openjdk.org/", "locator": "JEP", "supports": "Spec"}],
                    }
                ],
            }
            ingest_wiki_pages(run_graph_path(root), [page_sample])
            session = {"root": str(root), "workspace": str(root / "worktree"), "command_id": "c-1", "deadline_epoch": 9e9}

            out = io.StringIO()
            with redirect_stdout(out):
                _dispatch(session, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                _dispatch(
                    session,
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "query_context_graph",
                            "arguments": {"seed_ids": ["portal-logic"], "hops": 2, "limit": 20},
                        },
                    },
                )
            out_lines = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
            tool_names = [t["name"] for t in out_lines[0]["result"]["tools"]]
            self.assertIn("query_context_graph", tool_names)
            payload = json.loads(out_lines[1]["result"]["content"][0]["text"])
            self.assertEqual(["task:portal-logic"], payload["seeds"])

            out_ac = io.StringIO()
            with redirect_stdout(out_ac):
                _dispatch({**session, "kind": "artifact_compile"}, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
            ac_tools = [t["name"] for t in json.loads(out_ac.getvalue())["result"]["tools"]]
            self.assertEqual(["compile_artifact_harness"], ac_tools)

    def test_phase3_patched_target_minecraft_artifacts_discovery_and_query_filter(self):
        from modport.shared_environment import _provenance_path, static_source_contexts

        with tempfile.TemporaryDirectory() as temporary:
            tmp = Path(temporary)
            storage = tmp / "storage"
            run = tmp / "run"
            ws = run / "workspaces" / "coder-u1"
            ws.mkdir(parents=True)
            (run / "artifacts").mkdir(parents=True)
            repo_url = "https://github.com/example/Charm.git"
            (run / "artifacts" / "locked-manifest.json").write_text(
                json.dumps(
                    {
                        "gradle_version": "9.2.1",
                        "minecraft_version": "26.3",
                        "neoforge_version": "26.3.0.119",
                        "java_version": 25,
                        "request": {
                            "source_repository": repo_url,
                            "source_minecraft": "1.21",
                            "source_loader": "fabric",
                            "source_loader_version": "0.15.11",
                            "source_java": "21",
                        },
                    }
                ),
                encoding="utf-8",
            )
            proj_art_dir = (
                _provenance_path(storage / "cache" / "projects", repo_url)
                / "26.3"
                / "neoforge-26.3.0.119"
                / "build"
                / "minecraft-artifacts"
                / "variant"
            )
            proj_art_dir.mkdir(parents=True)
            patched_jar = proj_art_dir / "minecraft-patched-26.3.0.119-sources.jar"
            with zipfile.ZipFile(patched_jar, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("net/minecraft/client/gui/GuiGraphicsExtractor.java", "class GuiGraphicsExtractor {}\n")
                zf.writestr("net/minecraft/world/level/Level.java", "class Level {}\n")

            with patch.dict(os.environ, {"MODPORT_STORAGE_ROOT": str(storage)}):
                contexts = static_source_contexts(run)
                self.assertIn("project_artifacts_root", contexts["target"])
                session = {
                    "deadline_epoch": time.time() + 30,
                    "source_archive_contexts": contexts,
                    "workspace": str(ws),
                    "allow_project_command": False,
                }
                disc = _read_source_archive(session, SOURCE_ARCHIVE_MOUNT)
                self.assertEqual(
                    [SOURCE_ARCHIVE_MOUNT + "/variant/minecraft-patched-26.3.0.119-sources.jar"],
                    [row["path"] for row in disc["archives"]],
                )
                filtered = _read_source_archive(
                    session,
                    disc["archives"][0]["path"],
                    query="GuiGraphics",
                )
                self.assertEqual(1, filtered["total_members"])
                self.assertEqual(
                    ["net/minecraft/client/gui/GuiGraphicsExtractor.java"],
                    [m["member"] for m in filtered["members"]],
                )
                sliced = _read_source_archive(
                    session,
                    disc["archives"][0]["path"],
                    member="net/minecraft/client/gui/GuiGraphicsExtractor.java",
                )
                self.assertIn("GuiGraphicsExtractor", sliced["content_utf8"])


if __name__ == "__main__":
    unittest.main()
