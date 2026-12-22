import ctypes
import os
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock
from zipfile import ZipFile

from modport import windows_sandbox as sandbox
from modport.platform_files import UnsafePathError, assert_host_owned, make_private_directory


class WindowsVolumeTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'requires native Windows file replacement and AppContainer')
    def test_mutable_cache_leaf_can_be_replaced_while_mount_is_pinned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = make_private_directory(root / 'cache')
            old = cache / 'existing'
            old.write_bytes(b'old')
            # Reproduce the OWNER RIGHTS trustee inherited by imported JDKs.
            subprocess.run([Path(os.environ['SystemRoot']) / 'System32/icacls.exe',
                            str(old), '/grant', '*S-1-3-4:(F)'], check=True, capture_output=True)
            assert_host_owned(old)
            private = root / 'records'
            command = Path(os.environ['SystemRoot']) / 'System32/cmd.exe'
            spec = sandbox.WindowsSandboxSpec(
                [command, '/d', '/c', 'echo ready'], cache, private,
                [sandbox.SandboxMount(cache, '/gradle-cache', False)], network_policy='none')
            replaced = []

            def replace_during_grant(stream, data):
                # Exercise MoveFileEx with the launcher's real handles still open.
                if stream == 'stdout' and data and not replaced:
                    # An additional writable AppContainer SID must still fail.
                    with self.assertRaises(UnsafePathError):
                        assert_host_owned(old)
                    new = cache / 'download'
                    new.write_bytes(b'updated')
                    os.replace(new, old)
                    replaced.append(True)

            result = sandbox.run_windows_sandbox(spec, timeout=15, on_chunk=replace_during_grant)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertTrue(replaced)
            self.assertEqual(b'updated', old.read_bytes())
            assert_host_owned(old)

    @unittest.skipUnless(os.name == 'nt', 'requires native Windows AppContainer')
    def test_make_private_directory_preserves_active_appcontainer_grant_during_sandbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = make_private_directory(root / 'cache')
            private = root / 'records'
            command = Path(os.environ['SystemRoot']) / 'System32/cmd.exe'
            script = (
                'echo ready& '
                '(for /l %i in (1,1,40) do @if not exist go.txt ping -n 2 127.0.0.1 >nul)& '
                'mkdir outer\\nested& '
                'echo ok> outer\\nested\\file.txt'
            )
            spec = sandbox.WindowsSandboxSpec(
                [command, '/d', '/c', script], cache, private,
                [sandbox.SandboxMount(cache, '/gradle-cache', False)], network_policy='none')
            touched = []

            def resecure_during_run(stream, data):
                if stream == 'stdout' and b'ready' in data and not touched:
                    make_private_directory(cache)
                    (cache / 'go.txt').write_text('go', encoding='utf-8')
                    touched.append(True)

            result = sandbox.run_windows_sandbox(spec, timeout=30, on_chunk=resecure_during_run)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertTrue(touched)
            self.assertTrue((cache / 'outer/nested/file.txt').is_file())
            assert_host_owned(cache)

    def test_only_queries_local_mount_drives_once(self):
        kernel = Mock()
        queried = []

        def query(root, label, size, serial, length, flags, filesystem, capacity):
            self.assertEqual((label, size, serial, capacity), (None, 0, None, 261))
            queried.append(root)
            ctypes.cast(length, ctypes.POINTER(sandbox.DWORD))[0] = 255 if root == 'C:\\' else 127
            ctypes.cast(flags, ctypes.POINTER(sandbox.DWORD))[0] = 0x80080000 if root == 'C:\\' else 0
            filesystem.value = 'NTFS'
            return 1

        kernel.GetVolumeInformationW.side_effect = query
        paths = [PureWindowsPath(p) for p in ('d:/jdk', 'C:/profile', 'D:/gradle')]
        self.assertEqual('C:255:80080000:NTFS,D:127:00000000:NTFS', sandbox._volume_metadata(kernel, paths))
        self.assertEqual(['C:\\', 'D:\\'], queried)

    def test_invalid_volume_does_not_fall_back_to_a_guessed_limit(self):
        kernel = Mock()
        for path in ('//server/share/cache', 'relative', 'C:/cache'):
            with self.subTest(path=path), self.assertRaises(sandbox.SandboxUnavailableError):
                sandbox._volume_metadata(kernel, [PureWindowsPath(path)])
        kernel.GetVolumeInformationW.assert_called_once()

    def test_options_keep_worker_settings_and_quote_paths(self):
        options = sandbox._java_options('-Xmx1G', Path('temp dir'), Path('private dir/agent.jar'), 'D:127')
        self.assertEqual(f'-Xmx1G "-Djava.io.tmpdir=temp dir" "-javaagent:{Path("private dir/agent.jar")}=D:127"',
                         options)
        with self.assertRaises(sandbox.SandboxUnavailableError):
            sandbox._java_options('', Path('tmp'), Path('bad=dir/agent.jar'), 'C:255')

    def test_agent_keeps_asm_off_the_application_classpath(self):
        with ZipFile(Path(sandbox.__file__).parent / 'windows_java/volume-agent.jar') as jar:
            self.assertIn(b'Premain-Class: modport.windows.VolumeAgent', jar.read('META-INF/MANIFEST.MF'))
            self.assertIn('META-INF/modport/org/objectweb/asm/ClassReader.class', jar.namelist())
            self.assertFalse(any(name.startswith('org/objectweb/') for name in jar.namelist()))

    @unittest.skipUnless(os.name == 'nt' and os.getenv('GRADLE_HOME') and os.getenv('JAVA_HOME'),
                         'requires native Windows and local Gradle and JDK distributions')
    def test_sandbox_gradle_help_with_empty_user_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Keep ACL grants off the installed toolchains.
            java = Path(shutil.copytree(os.environ['JAVA_HOME'], root / 'jdk'))
            gradle = Path(shutil.copytree(os.environ['GRADLE_HOME'], root / 'gradle'))
            work, cache, private = root / 'empty', root / 'cache', root / 'private records'
            work.mkdir()
            cache.mkdir()
            cli, = (gradle / 'lib').glob('gradle-gradle-cli-main-*.jar')
            spec = sandbox.WindowsSandboxSpec(
                [java / 'bin/java.exe', '-cp', cli, 'org.gradle.launcher.GradleMain',
                 '--offline', '--no-daemon', '--full-stacktrace', 'help'],
                work, private, [sandbox.SandboxMount(work, '/workspace', False),
                                sandbox.SandboxMount(cache, '/gradle-cache', False),
                                sandbox.SandboxMount(gradle, '/gradle-dist'),
                                sandbox.SandboxMount(java, '/java-home')],
                java_home=java, network_policy='none')
            result = sandbox.run_windows_sandbox(spec, timeout=90)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn(b'BUILD SUCCESSFUL', result.stdout)
            self.assertFalse(list(private.glob('volume-*.jar')))
