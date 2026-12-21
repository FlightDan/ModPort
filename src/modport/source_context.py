"""Prepare original platform source text without executing an original mod.

NeoFormRuntime is an official standalone source preparation tool. Only its
sources result is requested: no recompilation, project Gradle, game or harness.
The resulting text is diagnostic research input, never runtime acceptance.
"""
from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
import shutil
import time
from uuid import uuid4

from .platform_files import FileLock, atomic_write, safe_open
from .shared_environment import _safe_path, static_source_contexts, storage_root


NFRT_VERSION = '2.0.31'
# Official 2.0.31 Main.class uses class-file major 65 (Java 21).
NFRT_JAVA_MINIMUM = 21


def _assert_active_owner(session):
    """A persisted tool descriptor is not current SDK execution authority."""
    if session.get('operation') is None and session.get('shared_environment_owner') is None:
        return  # Explicit host diagnostic preparation, outside an agent assignment.
    from .lifecycle import read_run_availability
    from .shared_environment import _owner
    owner = _owner(session.get('shared_environment_owner'))
    if owner is None or Path(owner['run_dir']) != Path(session['root']):
        raise ValueError('source preparation requires the active host SDK execution binding')
    report = read_run_availability(Path(owner['run_dir']), owner['run_id'],
                                   sample_limit=1000, effect_scan_limit=0)
    execution = next((row for row in report.summaries
                      if row.execution_id == owner['execution_id']), None)
    # The optional activity recorder may not publish a task identity. In that
    # case the exact active SDK execution supplies its authoritative binding;
    # the operation's artifact task identity is not execution authority.
    task_id = owner.get('task_id')
    if report.snapshot_consistency == 'concurrent_change':
        reason = 'SDK Run changed during the availability observation'
    elif execution is None:
        reason = 'SDK availability did not return the bound execution'
    elif execution.state != 'running':
        reason = f'SDK execution state is {execution.state!r}'
    elif execution.fence != owner['fence']:
        reason = f'SDK execution fence {execution.fence} differs from bound fence {owner["fence"]}'
    elif not isinstance(execution.task_id, str) or not execution.task_id:
        reason = 'SDK availability did not return an execution task ID'
    elif task_id is not None and execution.task_id != task_id:
        reason = f'SDK execution task {execution.task_id!r} differs from bound task {task_id!r}'
    elif execution.lease_expires_at is None:
        reason = 'SDK availability did not return the execution lease expiry'
    elif execution.lease_expires_at <= report.observed_at:
        reason = f'SDK lease expiry {execution.lease_expires_at} has passed at {report.observed_at}'
    else:
        return
    raise RuntimeError('source preparation SDK execution is cancelled, stale or not authoritatively running. '
                       + reason)


def _jdk_major(home):
    try:
        descriptor = safe_open(home, 'release', os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        # Older imported layouts also encode the Java major in the home name.
        imported = re.match(r'imported-([1-9][0-9]{0,2})(?:[.-]|$)', home.name)
        return int(imported[1]) if imported else 0
    with os.fdopen(descriptor, 'rb') as stream:
        maximum = 64 * 1024
        release = stream.read(maximum + 1)
    if len(release) > maximum:
        return 0
    match = re.search(rb'^JAVA_VERSION="([1-9][0-9]{0,2})(?:\.[0-9]+)*'
                      rb'(?:[+_-][A-Za-z0-9.+_-]+)?"\r?$', release, re.MULTILINE)
    return int(match[1]) if match else 0


class _MissingSourceJdk(RuntimeError):
    def __init__(self, major):
        super().__init__(f'original source preparation requires Java {major}')
        self.major = major


def _tools(java_version, *, source_storage_root=None):
    """Use already installed official toolchain artifacts; never project tools."""
    if not isinstance(java_version, str) or not re.fullmatch(r'[1-9][0-9]*', java_version):
        raise ValueError('original source preparation requires a locked source_java major version')
    required_major = max(NFRT_JAVA_MINIMUM, int(java_version))
    storage = _safe_path(source_storage_root) if source_storage_root is not None else storage_root()
    cache = _safe_path(storage / 'cache/gradle')
    runtimes, java_homes = [], []
    executable = 'java.exe' if os.name == 'nt' else 'java'
    if cache.is_dir():
        for gradle in sorted(cache.iterdir()):
            directory = (gradle / 'caches/modules-2/files-2.1/net.neoforged/neoform-runtime' /
                         NFRT_VERSION)
            if directory.is_dir():
                runtimes.extend(directory.glob(f'*/neoform-runtime-{NFRT_VERSION}-all.jar'))
            try:
                jdks = _safe_path(gradle / 'jdks')
            except (OSError, ValueError):
                continue
            for home in jdks.glob('*'):
                try:
                    launcher = _safe_path(home / 'bin' / executable)
                    major = _jdk_major(home) if launcher.is_file() else 0
                except (OSError, ValueError):
                    continue
                if major >= required_major:
                    java_homes.append((major, home))
    if not java_homes:
        managed_candidates = [storage / 'jdks', storage / 'toolchains/jdks']
        data_root_env = os.environ.get('MODPORT_DATA_ROOT')
        if data_root_env and source_storage_root is None:
            managed_candidates.extend([Path(data_root_env) / 'jdks', Path(data_root_env) / 'toolchains/jdks'])
        for raw_managed in managed_candidates:
            try:
                managed_jdks = _safe_path(raw_managed)
            except (OSError, ValueError):
                continue
            if not managed_jdks.is_dir():
                continue
            for home in sorted(managed_jdks.glob('*')):
                try:
                    launcher = _safe_path(home / 'bin' / executable)
                    major = _jdk_major(home) if launcher.is_file() else 0
                except (OSError, ValueError):
                    continue
                if major >= required_major:
                    java_homes.append((major, home))
    runtimes = [p for p in runtimes if p.is_file() and _safe_path(p) == p]
    if runtimes and not java_homes:
        raise _MissingSourceJdk(required_major)
    if not runtimes:
        raise RuntimeError('original source preparation requires installed official '
                           f'NeoFormRuntime {NFRT_VERSION} and Java {required_major} toolchain artifacts')
    return runtimes[0], min(java_homes)[1]


def prepare_original_sources(session):
    """Host-selected exact original stack, bounded by the active assignment."""
    from .handlers import _sandboxed_build_command
    from .platform_runtime import capture_process

    root = _safe_path(session['root'])
    storage = _safe_path(session.get('source_archive_storage_root', storage_root()))
    bound = session.get('operation')
    payload = bound.get('payload', {}) if isinstance(bound, dict) else None
    expected = static_source_contexts(root, payload=payload,
                                      source_storage_root=storage).get('original')
    context = session.get('source_archive_contexts', {}).get('original')
    immutable = ('root', 'minecraft', 'loader', 'loader_version', 'java')
    if (not expected or not isinstance(context, dict)
            or any(context.get(key) != expected.get(key) for key in immutable)):
        raise ValueError('original source preparation differs from the locked request')
    if context['loader'] not in {'neoforge', 'forge'}:
        raise ValueError('standalone original source preparation supports Forge and NeoForge')
    if context['loader'] == 'forge':
        version = context['loader_version']
        forge_version = version if version.startswith(context['minecraft'] + '-') else (
            context['minecraft'] + '-' + version)
        loader_artifact = 'net.minecraftforge:forge:' + forge_version + ':userdev'
        repositories = ['--add-repository=https://maven.minecraftforge.net/',
                        '--add-repository=https://libraries.minecraft.net/',
                        '--add-repository=https://repo1.maven.org/maven2/']
    else:
        loader_artifact = 'net.neoforged:neoforge:' + context['loader_version'] + ':userdev'
        repositories = []
    deadline = session.get('deadline_epoch')
    if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
            or not math.isfinite(deadline)):
        raise ValueError('source preparation requires the original finite assignment deadline')
    timeout = min(1800, deadline - time.time())
    if timeout <= 0:
        raise TimeoutError('assignment deadline exhausted before source preparation')
    _assert_active_owner(session)
    directory = _safe_path(context['root'])
    directory.mkdir(parents=True, exist_ok=True)
    filename = f"minecraft-patched-{context['loader_version']}-sources.jar"
    target = directory / filename
    result = {'context': 'original', 'stack': {k: context[k] for k in immutable[1:] if k in context},
              'path': '/modport-minecraft-artifacts/' + filename,
              'acceptance_status': 'unverified', 'source_runtime_tested': False}
    if target.is_file():
        _safe_path(target)
        return {**result, 'status': 'available', 'archive_bytes': target.stat().st_size}
    # A concurrent preparer must not share a mutable tool workspace. Occupancy
    # is returned as a raw preparation error and never authorizes another copy.
    with FileLock(directory / 'preparation.lock', blocking=False):
        if target.is_file():
            return {**result, 'status': 'available', 'archive_bytes': target.stat().st_size}
        try:
            runtime, java_home = _tools(context.get('java'), source_storage_root=storage)
        except _MissingSourceJdk as missing:
            from .java_installer import install_java_runtime

            class AssignmentCancellation:
                def is_set(self):
                    return time.time() >= deadline

            _assert_active_owner(session)
            install_java_runtime(storage, scope='modport', feature_version=missing.major,
                                 managed_only=True, update_os_user_env=False,
                                 cancel_event=AssignmentCancellation())
            _assert_active_owner(session)
            runtime, java_home = _tools(context.get('java'), source_storage_root=storage)
            timeout = min(timeout, deadline - time.time())
            if timeout <= 0:
                raise TimeoutError('assignment deadline exhausted during source JDK installation')
        workspace = root / 'workspaces/source-context' / uuid4().hex
        workspace.mkdir(parents=True)
        shutil.copyfile(runtime, workspace / 'neoform-runtime.jar')
        args = ['/java-home/bin/java', '-Xmx3G', '-jar', '/workspace/neoform-runtime.jar',
                'run', '--dist=joined',
                *repositories, '--neoforge=' + loader_artifact,
                '--home-dir=/gradle-cache/neoformruntime', '--disable-cache-maintenance',
                '--write-result=gameSourcesWithNeoForge:/workspace/' + filename]
        command = _sandboxed_build_command(root, workspace, args,
            cache_name='original-source-cache', java_home=java_home,
            environment={'JAVA_TOOL_OPTIONS': '-XX:ActiveProcessorCount=4'},
            timeout_seconds=timeout)
        # Preserve descendant containment and occupied-cache diagnostics through
        # the same host wrapper used by ordinary sandbox commands.
        from .shared_environment import SharedEnvironmentLayout, prepare_leased_command
        layout = SharedEnvironmentLayout(storage, storage / 'cache', None, None,
                                         directory, None, None, None)
        command = prepare_leased_command(command, layout=layout, cwd=workspace,
            spec_path=workspace / 'lease-command.json', deadline_epoch=deadline,
            owner=session.get('shared_environment_owner'))
        log = root / 'artifacts/source-context' / (workspace.name + '.log')
        log.parent.mkdir(parents=True, exist_ok=True)
        # Publish progress while the tool works; a quiet source preparation can
        # be diagnosed from its exact process and current output, not a heartbeat.
        with log.open('xb') as stream:
            def append_output(channel, chunk):
                stream.write(chunk)
                stream.flush()
            _assert_active_owner(session)
            timeout = min(timeout, deadline - time.time())
            if timeout <= 0:
                raise TimeoutError('assignment deadline exhausted before source preparation launch')
            from .shared_environment import effective_storage_root_env
            storage_override = effective_storage_root_env()
            child_env = (
                {**os.environ, 'MODPORT_STORAGE_ROOT': storage_override}
                if storage_override and os.environ.get('MODPORT_STORAGE_ROOT') != storage_override
                else None
            )
            captured = capture_process(command, cwd=workspace, timeout=timeout,
                                       environment=child_env,
                                       max_output_bytes=131072, on_chunk=append_output)
        output = (captured.stdout + captured.stderr).decode('utf-8', errors='replace')
        prepared = workspace / filename
        if captured.returncode != 0 or not prepared.is_file():
            raise RuntimeError(f'original source preparation failed (exit={captured.returncode}); '
                               f'raw log: {log.relative_to(root)}; ' + output[-8192:])
        if prepared.is_symlink() or not 0 < prepared.stat().st_size <= 256 * 1024 * 1024:
            raise ValueError('prepared original source archive is not a bounded regular file')
        temporary = directory / ('.publishing-' + workspace.name)
        shutil.copyfile(prepared, temporary)
        os.replace(temporary, target)
        provenance = {**result, 'status': 'prepared', 'log_path': str(log.relative_to(root)),
                      'tool': f'net.neoforged:neoform-runtime:{NFRT_VERSION}:all',
                      'loader_artifact': loader_artifact,
                      'archive_bytes': target.stat().st_size}
        atomic_write(directory / 'preparation.json', json.dumps(provenance, indent=2).encode())
        return provenance
