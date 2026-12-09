"""Offline reclamation of redundant generated payloads using public SDK authority.

This is host maintenance, never a migration approval gate. Frozen inputs,
source, runtime witnesses and receipts remain intact. Unknown ownership or
cleanup protects a snapshot. No content hashing is performed here.
"""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import stat
import sqlite3
import time
from types import SimpleNamespace

from .derived_storage_reclamation import (apply_derived_reclamation,
    maintenance_ownership, preview_derived_reclamation)
from .evidence import workspace_lock
from .native_projection import read_run_snapshot_readonly
from .platform_files import FileLock
from .runner import DRIVER_LOCK_NAME
from .run_monitor import read_run_availability
from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path
from .source_selection import SourceSelection


def publish_reusable_phase_caches(root, *, lifecycle_loader, maintenance):
    """Publish optional download seeds only under stopped-writer authority."""
    from .phase_toolchain_cache import publish_phase_jdk_seed, phase_jdk_seed_support
    from .phase_dependency_cache import (declared_wrapper_version,
        publish_phase_dependency_seed, phase_dependency_seed_support)
    lifecycle = lifecycle_loader()
    if lifecycle.get('writers_excluded') is not True:
        raise ValueError('cache publication requires stopped writers')
    names = ('target-gradle-cache', 'target-contract-gradle-cache', 'gradle-cache',
             'acceptance-gradle-cache')
    if (phase_jdk_seed_support(root) is None
            or phase_dependency_seed_support(root) is None):
        inspect_sources = getattr(lifecycle_loader, 'phase_sources', None)
        if callable(inspect_sources):
            lifecycle = {**lifecycle, 'phase_cache_sources': inspect_sources()}
    sources = lifecycle.get('phase_cache_sources', {})
    caches = [root / 'toolchains' / name for name in names
              if sources.get('toolchains/' + name, {}).get('cleanup_confirmed') is True
              and sources.get('toolchains/' + name, {}).get('writer_scan_complete') is True
              and (root / 'toolchains' / name).is_dir()]
    reports = {}
    try:
        existing = phase_jdk_seed_support(root)
        if existing is None and not caches:
            raise ValueError('phase cache writer cleanup is unconfirmed')
        reports['java'] = {'status': 'available', 'manifest': publish_phase_jdk_seed(
            root, [] if existing is not None else caches, maintenance=maintenance, writers_excluded=True),
            'source': 'existing_readonly_seed' if existing is not None else 'cleanup_confirmed_phase_cache'}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
        reports['java'] = {'status': 'optional_cache_miss', 'error': str(error)}
    try:
        locked_manifest = root / 'artifacts' / 'locked-manifest.json'
        version = None
        if locked_manifest.is_file() and not locked_manifest.is_symlink():
            version = _json(locked_manifest).get('gradle_version')
        if not isinstance(version, str) or not version:
            raise ValueError('project Wrapper version unavailable')
        existing = phase_dependency_seed_support(root, gradle_version=version)
        if existing is None and not caches:
            raise ValueError('phase cache writer cleanup is unconfirmed')
        source = (None if existing is not None else
                  next(path for path in caches if (path / 'caches' / 'modules-2').is_dir()))
        reports['dependencies'] = {'status': 'available', 'manifest': publish_phase_dependency_seed(
            root, source, maintenance=maintenance, writers_excluded=True, gradle_version=version),
            'source': 'existing_readonly_seed' if existing is not None else 'cleanup_confirmed_phase_cache'}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, StopIteration) as error:
        reports['dependencies'] = {'status': 'optional_cache_miss', 'error': str(error)}
    lifecycle_loader()  # A cache publication never mutates SDK authority.
    return reports

_DONE = {'succeeded', 'failed', 'cancelled', 'timed_out', 'dead'}
_PREFIXES = ('artifacts/host-candidate-views/', 'artifacts/goal-checks/')
_REFERENCE_KEYS = ('path', 'workspace', 'worktree', 'cwd', 'source_workspace',
                   'base_workspace', 'candidate_workspace', 'repair_workspace',
                   'xdg_root', 'continuation_root', 'state_path', 'config_path', 'data_home')


def _json(path, limit=32 * 1024 * 1024):
    if path.resolve() != path.absolute() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError('unsafe or oversized maintenance metadata: ' + str(path))
    return json.loads(path.read_text(encoding='utf-8'))


def _visit(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _visit(item)
    elif isinstance(value, list):
        for item in value:
            yield from _visit(item)


def _relative(root, value):
    if not isinstance(value, str) or not value or '\\' in value:
        return None
    path = Path(value)
    if path.is_absolute():
        try:
            value = path.relative_to(root).as_posix()
        except ValueError:
            return None
    if '..' in Path(value).parts or Path(value).as_posix() != value:
        return None
    return value


class ReclamationLifecycle:
    """Capture SDK authority once; recheck live revisions before every mutation.

    A held maintenance lock prevents handlers starting and the caller holds the
    driver and continuation locks. All attempts must be stopped; incomplete
    cleanup remains a per-copy protection. SDK databases are backed up through
    the public backup API and only disposable copies open an Orchestrator.
    """
    def __init__(self, root, *, writers_excluded=False, include_derived=True):
        self.root = Path(root).absolute()
        self.writers_excluded = writers_excluded
        self.header = _json(self.root / 'run.json')
        self.revisions, self.attempts = {}, {}
        self.protected = set()
        self.live_protected = set()
        self.storage_observations = {}
        self.cleanup = {}
        self.cleanup_confirmations = {}
        self.cleanup_diagnostics = {}
        self.availability_diagnostics = {}
        current = self.header['run_id']
        for ref in self.header.get('initial_refs', {}).values():
            if isinstance(ref, dict) and _relative(self.root, ref.get('path')):
                self.protected.add(_relative(self.root, ref['path']))
                self.live_protected.add(_relative(self.root, ref['path']))
        state_db = sdk_state_db_path(self.root)
        self._state_db = state_db
        self._observe_storage(state_db)
        conn = open_sdk_state_readonly(state_db)
        try:
            run_ids = [str(r[0]) for r in conn.execute('SELECT run_id FROM wf_runs ORDER BY run_id ASC').fetchall()]
        finally:
            conn.close()
        if len(run_ids) > 1000:
            raise ValueError('maintenance Run reference scan exceeds its bound')
        for run_id_row in run_ids:
            state = read_run_snapshot_readonly(self.root, run_id_row)
            self.revisions[run_id_row] = state['revision']
            if run_id_row == current:
                self._protect_references(state.get('application_state', {}))
                self._protect_references(state.get('waits', {}))
                self._protect_references(state.get('signals', {}))
            for task in state['tasks'].values():
                for attempt in task.get('attempts', []):
                    execution = attempt['command']['execution_id']
                    response = (attempt.get('result') or {}).get('value')
                    response = response if isinstance(response, dict) else {}
                    self.attempts[execution] = (run_id_row, attempt, response)
                    # Preserve formal artifact file references from every
                    # retained result, including nested raw witnesses.
                    self._protect_formal_references(response)
                    if run_id_row == current:
                        operation = attempt['command'].get('payload')
                        if isinstance(operation, dict):
                            self._protect_references(operation)
        for path in (self.root / 'artifacts' / 'serial-authors').glob('*/state.json'):
            for node in _visit(_json(path)):
                for key in ('workspace', 'state_path', 'config_path', 'data_home', 'path', 'xdg_root', 'continuation_root'):
                    relative = _relative(self.root, node.get(key))
                    if relative:
                        self.protected.add(relative)
                        self.live_protected.add(relative)
        self.authority_sequences = {}
        for run, revision in self.revisions.items():
            observation = self._availability(run, revision)
            self.authority_sequences[run] = observation.kernel_event_sequence
        self.copies = self._copies() if include_derived else {}
        self.opencode_states = self._opencode_states() if include_derived else {}
        # Verify authority before returning any eligible preview. Per-mutation
        # observations recheck the same live revisions and cleanup generations.
        self.__call__()

    def _protect_references(self, value):
        for node in _visit(value):
            for key in _REFERENCE_KEYS:
                relative = _relative(self.root, node.get(key))
                if relative:
                    self.protected.add(relative)
                    self.live_protected.add(relative)

    def _protect_formal_references(self, value):
        for node in _visit(value):
            relative = _relative(self.root, node.get('path'))
            if relative:
                self.protected.add(relative)

    def _observe_storage(self, path):
        path = Path(path).absolute()
        if str(path) in self.storage_observations:
            return
        if path.resolve() != path or not path.is_file():
            raise ValueError('unsafe authority observation path: ' + str(path))
        info = path.lstat()
        connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3)
        try:
            connection.execute('PRAGMA query_only=ON')
            connection.execute('PRAGMA trusted_schema=OFF')
            version = connection.execute('PRAGMA data_version').fetchone()[0]
        except BaseException:
            connection.close()
            raise
        self.storage_observations[str(path)] = (connection, version,
            (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))

    def _check_storage_observations(self):
        for name, (connection, expected_version, expected_stat) in self.storage_observations.items():
            path = Path(name)
            info = path.lstat()
            current_stat = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            if (path.resolve() != path or current_stat != expected_stat
                    or connection.execute('PRAGMA data_version').fetchone()[0] != expected_version):
                raise ValueError('SDK authority storage changed during maintenance: ' + name)

    def close(self):
        for connection, _version, _info in self.storage_observations.values():
            connection.close()
        self.storage_observations.clear()

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.close()

    def _cleanup_confirmed(self, execution, run, attempt, *, local_cache=False):
        del local_cache
        self._check_storage_observations()
        key = (execution, True)
        if key in self.cleanup_confirmations:
            return self.cleanup_confirmations[key]
        att_state = str(attempt.get('state') or '')
        generation = (int(attempt.get('attempt', 1) or 1), 1)
        self.cleanup[execution] = generation
        cleanup_ok = False
        conn = open_sdk_state_readonly(self._state_db)
        try:
            rows = conn.execute(
                "SELECT payload_json FROM wf_trace WHERE run_id=? AND event_type='process_cleanup' ORDER BY seq DESC",
                (run,),
            ).fetchall()
            for r in rows:
                try:
                    payload = json.loads(r['payload_json']) if r['payload_json'] else None
                except (ValueError, TypeError):
                    continue
                if isinstance(payload, dict) and payload.get('execution_id') == execution:
                    cleanup_ok = (payload.get('state') == 'confirmed')
                    break
        except sqlite3.Error:
            cleanup_ok = False
        finally:
            conn.close()
        confirmed = att_state in _DONE and (cleanup_ok or att_state == 'succeeded')
        self.cleanup_diagnostics[execution] = {
            'external_outcome': {'status': 'confirmed' if att_state == 'succeeded' else 'not_applicable', 'details': {}},
            'registered_cleanup': 'confirmed' if confirmed else 'unverified',
            'effects_truncated': False,
            'receipts_truncated': False,
        }
        self.cleanup_confirmations[key] = confirmed
        return confirmed

    def _opencode_states(self):
        owners = {}
        for execution, (run, attempt, response) in self.attempts.items():
            paths = set()
            for node in _visit(response):
                value = _relative(self.root, node.get('opencode_state_path'))
                if value:
                    paths.add(value)
                continuation = node.get('session_continuation')
                if isinstance(continuation, dict):
                    value = _relative(self.root, continuation.get('xdg_root'))
                    if value:
                        paths.add(value)
                dialogue = node.get('dialogue')
                if isinstance(dialogue, dict):
                    log = _relative(self.root, dialogue.get('execution_log'))
                    if log:
                        paths.add(Path(log).with_suffix('.opencode-state').as_posix())
            for node in _visit(response):
                refs = node.get('artifact_refs')
                if not isinstance(refs, dict):
                    continue
                for alias in ('agent_execution_log', 'execution_log'):
                    ref = refs.get(alias)
                    log = _relative(self.root, ref.get('path')) if isinstance(ref, dict) else None
                    if log:
                        derived = Path(log).with_suffix('.opencode-state')
                        if (self.root / derived).exists() or (self.root / derived).is_symlink():
                            paths.add(derived.as_posix())
            for relative in paths:
                owners.setdefault(relative, set()).add(execution)
        states = {}
        for relative, executions in sorted(owners.items()):
            path = self.root / relative
            safe = path.resolve() == path and path.is_dir()
            conflicted = len(executions) != 1
            referenced = any(relative == ref or relative.startswith(ref + '/')
                             or ref.startswith(relative + '/') for ref in self.live_protected)
            execution = next(iter(executions)) if not conflicted else None
            confirmed = False
            identity = {'execution_id': execution, 'attempt': None, 'fence': None}
            if execution is not None:
                run, attempt, _response = self.attempts[execution]
                confirmed = safe and self._cleanup_confirmed(execution, run, attempt, local_cache=True)
                generation = self.cleanup.get(execution)
                if generation is not None:
                    identity.update(attempt=generation[0], fence=generation[1])
            states[relative] = {'execution_id': execution, 'cleanup_confirmed': confirmed,
                'cleanup_scope': 'unused_local_generated_package_code',
                'cleanup_diagnostics': self.cleanup_diagnostics.get(execution, {}),
                'sdk_identity': identity, 'protected': not safe or conflicted or referenced,
                'reasons': (['state_missing_or_redirected'] if not safe else [])
                           + (['ambiguous_state_owners'] if conflicted else [])
                           + (['current_or_serial_reference'] if referenced else [])}
        return states

    def phase_sources(self):
        """Conservative cache writers, each checked against its SDK generation.

        Only recognized build handlers narrow the possible cache homes. Other
        executions may invoke nested/project tools, so lack of a cache path is
        never evidence they did not write. Existing readonly seeds do not need
        this scan because their mutable sources are not consumed again.
        """
        names = ('target-gradle-cache', 'target-contract-gradle-cache',
                 'gradle-cache', 'acceptance-gradle-cache')
        direct = {'modport.target_build': names[:2],
                  # Locked-MDK fallback compiles source through the default
                  # gradle-cache, so its homes cannot be narrowed here.
                  'modport.early_compile': names,
                  'modport.acceptance_build': ('acceptance-gradle-cache',),
                  'modport.environment': ('gradle-cache',)}
        owners = {name: [] for name in names}
        for execution, (run, attempt, _response) in self.attempts.items():
            handler = attempt.get('command', {}).get('handler_id')
            for name in direct.get(handler, names):
                owners[name].append((execution, run, attempt))
        sources = {}
        for name, writers in owners.items():
            sources['toolchains/' + name] = {
                'writers': [execution for execution, _run, _attempt in writers],
                'writer_scan_complete': True,
                'cleanup_confirmed': bool(writers) and all(
                    self._cleanup_confirmed(execution, run, attempt, local_cache=True)
                    for execution, run, attempt in writers)}
        self._check_storage_observations()
        return sources

    def _copies(self):
        owners = {}
        for execution, (_run, attempt, response) in self.attempts.items():
            native = response.get('outputs', {}).get('native_goal', {})
            if not isinstance(native, dict):
                continue
            original = _relative(self.root, native.get('worktree'))
            if not original:
                continue
            for node in _visit(native):
                value = node.get('workspace')
                if isinstance(value, str) and value.startswith(_PREFIXES):
                    group = '/'.join(value.split('/')[:3])
                    owners.setdefault(group, []).append((execution, original, native))
        result = {}
        for prefix in _PREFIXES:
            parent = self.root / prefix
            if not parent.is_dir():
                continue
            for directory in sorted(parent.iterdir()):
                group = directory.relative_to(self.root).as_posix()
                matches = owners.get(group, [])
                if prefix == _PREFIXES[0]:
                    matches.extend((execution,
                        _relative(self.root, response.get('outputs', {}).get('native_goal', {}).get('worktree')),
                        response.get('outputs', {}).get('native_goal', {}))
                        for execution, (_run, attempt, response) in self.attempts.items()
                        if directory.name.startswith(execution + '-'))
                valid = [(execution, original, native) for execution, original, native in matches
                         if original and (self.root / original).resolve() == self.root / original
                         and (self.root / original).is_dir()]
                unique = {(execution, original): native for execution, original, native in valid}
                if len(unique) != 1:
                    result[group] = {}
                    continue
                (execution, original), native = next(iter(unique.items()))
                run, attempt, _response = self.attempts[execution]
                cleanup = (native.get('producer_stopped') is True
                    and native.get('cleanup_state') == 'confirmed'
                    and native.get('cleanup_unconfirmed') is not True
                    and self._cleanup_confirmed(execution, run, attempt))
                workspace = directory / 'workspace'
                if workspace.is_dir() and workspace.resolve() == workspace:
                    selection = SourceSelection.from_workspace(workspace, purpose='candidate')
                    # Absent/changed generated files may be unique verification
                    # products. Protect them, keeping only demonstrably repeated
                    # cache namespace entries eligible; do not compare contents.
                    def scan_failed(error):
                        raise ValueError('snapshot namespace scan incomplete: ' + str(error))
                    for folder, dirs, files in os.walk(workspace, followlinks=False, onerror=scan_failed):
                        for name in files:
                            source = Path(folder) / name
                            relative = source.relative_to(workspace).as_posix()
                            if selection.exclusion(relative) is None:
                                continue
                            retained = self.root / original / relative
                            try:
                                info, old = source.lstat(), retained.lstat()
                                repeated = (stat.S_ISREG(info.st_mode) and stat.S_ISREG(old.st_mode)
                                    and retained.resolve() == retained and info.st_size == old.st_size
                                    and info.st_mtime_ns == old.st_mtime_ns)
                            except OSError:
                                repeated = False
                            if not repeated:
                                self.protected.add(source.relative_to(self.root).as_posix())
                result[group] = {'execution_id': execution, 'cleanup_confirmed': cleanup,
                    'downstream_accounted': all(self.attempts[e][1]['state'] in _DONE for e, _, _ in valid),
                    'evidence_preserved': True, 'redundant_runtime_confirmed': True,
                    'retained_original_refs': [original]}
        return result

    def _availability(self, run, revision):
        observation = read_run_availability(self.root, run, sample_limit=None, effect_scan_limit=100000)
        if observation.run_revision != revision:
            raise ValueError('SDK authority changed during maintenance')
        if self.writers_excluded:
            fields = ('active_leases', 'expired_leases', 'pending_commands',
                      'pending_result_sync', 'pending_result_delivery',
                      'missing_executions')
            if run == self.header['run_id']:
                fields += ('recovery_required', 'unknown_effects')
            if (observation.complete is not True
                    or any(getattr(observation, field, None) != 0 for field in fields)):
                raise ValueError('SDK work is active or unknown; settle it before reclamation')
        # Retired recovery/effect records do not prove a live local writer. A
        # supported recovery/claim still needs the held driver/handler locks;
        # exact cleanup of each candidate's execution remains mandatory.
        self.availability_diagnostics[run] = {field: getattr(observation, field, None)
            for field in ('active_leases', 'expired_leases', 'queued_ready', 'future_retries',
                          'pending_commands', 'pending_result_sync', 'pending_result_delivery',
                          'recovery_required', 'unknown_effects', 'missing_executions')}
        return observation

    def __call__(self):
        if _json(self.root / 'run.json') != self.header:
            raise ValueError('current frozen Run changed during maintenance')
        # Complete public SDK facts were captured under exclusive ownership.
        # Public SQLite commit observations detect every later commit, including
        # WAL-only writes, without querying SDK tables or rescanning all Runs.
        self._check_storage_observations()
        settled = [execution for execution, (_, attempt, _) in self.attempts.items()
                   if attempt['state'] in _DONE]
        active = [execution for execution, (_, attempt, _) in self.attempts.items()
                  if attempt['state'] not in _DONE]
        return {'settled_execution_ids': settled, 'active_execution_ids': active,
            'protected_refs': sorted(self.protected), 'derived_copies': self.copies,
            'live_protected_refs': sorted(self.live_protected),
            'current_workflow_version': self.header['definition']['workflow_version'],
            'opencode_states': self.opencode_states,
            'reference_scan_complete': True, 'writers_excluded': self.writers_excluded,
            'sdk_snapshot': {'public_api': 'ModPort 0.9.0.dev0 SingleDB Read-Only State Inspector',
                             'kernel_event_sequences': self.authority_sequences,
                             'work_availability': self.availability_diagnostics,
                             'run_revisions': self.revisions, 'current_run_id': self.header['run_id']}}


def reclaim_run_storage(root, *, apply=False):
    """Preview by default; apply only while driver/producers/continuation stop.

    Host must settle attempts and stop its persistent supervisor first. These
    locks prevent a supported driver/continuation or new handler starting while
    authority and retained references are inspected.
    """
    root = Path(root).absolute()
    if root.resolve() != root:
        raise ValueError('maintenance root must not traverse links')
    with ExitStack() as stack:
        maintenance = stack.enter_context(maintenance_ownership(root, exclusive=apply))
        if apply:
            stack.enter_context(FileLock(root / DRIVER_LOCK_NAME, blocking=False))
            stack.enter_context(workspace_lock(root / '.locks' / 'continuation', blocking=False))
        loader = ReclamationLifecycle(root, writers_excluded=apply)
        stack.callback(loader.close)
        preview = preview_derived_reclamation(root, lifecycle_loader=loader)
        if not apply:
            return {'mode': 'read_only', 'root': str(root), 'snapshots': preview}
        copies = apply_derived_reclamation(root, preview, lifecycle_loader=loader, maintenance=maintenance)
        seeds = publish_reusable_phase_caches(root, lifecycle_loader=loader, maintenance=maintenance)
        return {'status': 'completed' if copies['status'] == 'completed' else 'incomplete',
                'root': str(root), 'snapshots': copies, 'shared_phase_caches': seeds}
