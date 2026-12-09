"""Conservative host maintenance for unused derived snapshot payloads.

SDK authority and reference discovery belong to the host. This module never opens
SDK stores, runs project code, hashes content, or modifies frozen provenance.
Preview is read-only. Apply requires the host's shared producer/maintenance lock
and freshly loaded lifecycle facts; unknown facts remain protected.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import uuid
from typing import Mapping

from .platform_files import (LOCK_EX, LOCK_NB, LOCK_SH, LOCK_UN, atomic_write,
                             flock, safe_open, _open_posix_directory)
from .source_selection import SourceSelection
from .storage_inventory import _group, _relative, _strings

_LOCK = '.derived-storage-maintenance.lock'
_SOURCE_EXTENSIONS = {'.java', '.kt', '.groovy', '.gradle', '.kts', '.py', '.sh',
                      '.bat', '.cmd', '.ps1', '.md', '.json', '.jsonl', '.yaml', '.yml',
                      '.toml', '.xml', '.properties', '.cfg', '.txt', '.csv', '.png',
                      '.jpg', '.jpeg', '.gif', '.ogg', '.wav', '.nbt'}
_SOURCE_PARTS = {'src', 'source', 'sources', 'resources', 'config', 'configuration'}
_DECLARATION_NAMES = {'gradlew', 'gradlew.bat', 'makefile', 'dockerfile', 'license', 'notice',
                      'cmakelists.txt', 'package-lock.json', 'yarn.lock', 'pnpm-lock.yaml'}
_EVIDENCE_PARTS = {'evidence', 'reports', 'goal-reports', 'logs', 'audit-logs',
                   'audit-report', 'audit-blobs', 'quarantined-runtime', 'world', 'worlds', 'saves',
                   'screenshots', 'test-results'}


def _root(value):
    root = Path(value).absolute()
    if root.resolve() != root or not root.is_dir():
        raise ValueError('maintenance root must be a real directory without links')
    return root


@dataclass
class _MaintenanceOwnership:
    root: str
    exclusive: bool
    descriptor: int
    active: bool = True


@contextmanager
def maintenance_ownership(root, *, exclusive=False, blocking=False):
    """Producers hold shared ownership; maintenance holds exclusive ownership.

    Host integration must cover the whole producer lifetime, including child
    processes. An advisory lock alone does not prove unintegrated writers stopped.
    """
    root = _root(root)
    descriptor = safe_open(root, _LOCK, os.O_CREAT | os.O_RDWR)
    try:
        flock(descriptor, (LOCK_EX if exclusive else LOCK_SH) | (0 if blocking else LOCK_NB))
        ownership = _MaintenanceOwnership(str(root), exclusive, descriptor)
        try:
            yield ownership
        finally:
            ownership.active = False
    finally:
        flock(descriptor, LOCK_UN)
        os.close(descriptor)


def _overlap(left, right):
    return left == right or left.startswith(right + '/') or right.startswith(left + '/')


class _ReferenceIndex:
    """Match ancestor/descendant references with work proportional to path depth."""

    def __init__(self, references, group):
        # Retained originals are already merged globally by _facts. Filter only
        # after that merge, so a different copy can protect this group's payload.
        self.references = frozenset(ref for ref in references if _overlap(group, ref))
        self.ancestors = set()
        for reference in self.references:
            value = reference
            while value:
                self.ancestors.add(value)
                value = value.rpartition('/')[0]

    def overlaps(self, value):
        if value in self.ancestors:
            return True
        while value:
            if value in self.references:
                return True
            value = value.rpartition('/')[0]
        return False


def _metadata(info):
    # Filesystem race checks only: no content identity or new provenance gate.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_nlink, getattr(info, 'st_blocks', None))


def _scan(path, device):
    """Record the namespace through descriptors without following links."""
    rows = {}
    parent = _open_posix_directory(path.parent)
    try:
        def visit(name, descriptor, relative):
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if info.st_dev != device or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError('linked, mounted or special entry')
            if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                raise ValueError('shared file allocation')
            rows[relative] = _metadata(info)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=descriptor)
                try:
                    if _metadata(os.fstat(child)) != _metadata(info):
                        raise ValueError('directory changed during observation')
                    for entry in sorted(os.listdir(child)):
                        visit(entry, child, relative + '/' + entry if relative else entry)
                finally:
                    os.close(child)
        visit(path.name, parent, '')
    finally:
        os.close(parent)
    return rows


def _retained(relative, selection):
    parts = tuple(part.casefold() for part in Path(relative).parts)
    return (any(part in _SOURCE_PARTS for part in parts)
            or Path(relative).name.casefold() in _DECLARATION_NAMES
            or any(part == '.git' or part.endswith('.git') or part in _EVIDENCE_PARTS for part in parts)
            or Path(relative).suffix.casefold() in _SOURCE_EXTENSIONS
            or relative in selection.test_source_files
            or relative.startswith('.modport/harness/')
            or relative.endswith(('.log', '.sqlite3', '.sqlite3-wal', '.sqlite3-shm')))


def _facts(root, lifecycle):
    if not isinstance(lifecycle, Mapping):
        raise ValueError('host lifecycle observation must be an object')
    settled = _strings(lifecycle.get('settled_execution_ids'))
    active = _strings(lifecycle.get('active_execution_ids'))
    refs = _strings(lifecycle.get('protected_refs'))
    refs = None if refs is None else frozenset(_relative(value) for value in refs)
    supplied = lifecycle.get('derived_copies', {})
    if not isinstance(supplied, Mapping):
        raise ValueError('derived-copy lifecycle facts must be an object')
    if refs is not None:
        retained_refs = set(refs)
        for facts in supplied.values():
            values = facts.get('retained_original_refs') if isinstance(facts, Mapping) else None
            if isinstance(values, (list, tuple)):
                for value in values:
                    try:
                        retained_refs.add(_relative(value))
                    except ValueError:
                        pass  # The owning copy is protected by fact validation below.
        refs = frozenset(retained_refs)
    result = {}
    for relative, facts in supplied.items():
        _relative(relative)
        group, _ = _group(relative)
        if group != relative or not isinstance(facts, Mapping):
            raise ValueError('facts must name exact recognized snapshot directories')
        execution = facts.get('execution_id')
        reasons = []
        if settled is None or not isinstance(execution, str) or execution not in settled:
            reasons.append('execution_not_proven_settled')
        if active is None:
            reasons.append('execution_activity_unknown')
        elif isinstance(execution, str) and execution in active:
            reasons.append('execution_active')
        if refs is None:
            reasons.append('protected_references_unknown')
        for field in ('cleanup_confirmed', 'downstream_accounted', 'evidence_preserved',
                      'redundant_runtime_confirmed'):
            if facts.get(field) is not True:
                reasons.append(field + '_not_proven')
        retained = facts.get('retained_original_refs')
        if not isinstance(retained, (list, tuple)) or not retained:
            reasons.append('retained_originals_unknown')
        else:
            try:
                for ref in retained:
                    value = _relative(ref)
                    path = root / value
                    if path.resolve() != path or not path.exists() or _overlap(value, relative):
                        reasons.append('retained_original_missing_or_unsafe')
                        break
            except (OSError, ValueError):
                reasons.append('retained_original_missing_or_unsafe')
        if lifecycle.get('reference_scan_complete') is not True:
            reasons.append('reference_scan_incomplete')
        result[relative] = (facts, reasons)
    return result, refs


def preview_derived_reclamation(root, *, lifecycle_loader):
    """List maximal unreferenced generated subtrees; retain source and evidence.

    Loader is called here and again during apply. It supplies public SDK terminal
    attempt/cleanup facts, active/frozen references, and downstream/serial reuse
    accounting. Historical manifests remain unchanged, with removals recorded in
    separate maintenance receipts. Whole-copy deletion is deliberately unsupported.
    """
    root = _root(root)
    lifecycle = lifecycle_loader()
    facts_by_group, protected = _facts(root, lifecycle)
    candidates, groups = [], []
    for group, (facts, reasons) in sorted(facts_by_group.items()):
        reference_index = None if protected is None else _ReferenceIndex(protected, group)
        workspace = root / group / 'workspace'
        if workspace.resolve() != workspace or not workspace.is_dir():
            reasons = [*reasons, 'workspace_missing_or_redirected']
        if protected is not None and any(group == ref or group.startswith(ref + '/')
                                         or group + '/workspace' == ref for ref in reference_index.references):
            reasons = [*reasons, 'whole_snapshot_referenced']
        row = {'path': group, 'execution_id': facts.get('execution_id'),
               'status': 'protected' if reasons else 'eligible_for_generated_pruning',
               'reasons': reasons}
        groups.append(row)
        if reasons:
            continue
        selection = SourceSelection.from_workspace(workspace, purpose='candidate')
        device = root.stat().st_dev
        try:
            rows = _scan(workspace, device)
        except (OSError, ValueError) as error:
            row.update(status='protected', reasons=['unsafe_or_incomplete_snapshot'], detail=str(error))
            continue
        children_by_parent = {}
        for relative in rows:
            if relative:
                children_by_parent.setdefault(str(Path(relative).parent), []).append(relative)
        removable, totals = {}, {}
        for relative, metadata in sorted(rows.items(), key=lambda item: item[0].count('/'), reverse=True):
            full = group + '/workspace' + ('/' + relative if relative else '')
            mode = metadata[2]
            if stat.S_ISREG(mode):
                totals[relative] = (metadata[3], metadata[6] * 512 if metadata[6] is not None else None, 1)
            else:
                child_totals = [totals[path] for path in children_by_parent.get(relative, [])]
                totals[relative] = (sum(value[0] for value in child_totals),
                                    None if any(value[1] is None for value in child_totals) else sum(value[1] for value in child_totals),
                                    sum(value[2] for value in child_totals))
            if not relative or (reference_index is not None and reference_index.overlaps(full)):
                removable[relative] = False
            elif _retained(relative, selection):
                removable[relative] = False
            elif stat.S_ISDIR(mode):
                children = children_by_parent.get(relative, [])
                removable[relative] = bool(children) and all(removable[path] for path in children)
            else:
                removable[relative] = selection.exclusion(relative) is not None
        selected = [path for path, allowed in removable.items() if allowed
                    and not removable.get(str(Path(path).parent), False)]
        for relative in sorted(selected):
            full = group + '/workspace/' + relative
            logical, allocated, files = totals[relative]
            candidates.append({'path': full, 'group': group, 'execution_id': facts['execution_id'],
                               'logical_bytes': logical, 'allocated_bytes': allocated,
                               'observed_entry_stat': list(rows[relative]),
                               'files': files,
                               'retained_original_refs': list(facts['retained_original_refs']),
                               'reason': 'settled_unused_redundant_generated_snapshot_payload'})
    return {'schema_version': 1, 'mode': 'read_only', 'root': str(root),
            'observed_at': datetime.now(timezone.utc).isoformat(),
            'sdk_snapshot': lifecycle.get('sdk_snapshot'), 'groups': groups,
            'pruning_scope': 'generated_payload_only_preserve_source_git_harness_evidence',
            'candidates': candidates, 'estimated_reclaimable_bytes': None if any(row['allocated_bytes'] is None for row in candidates) else sum(row['allocated_bytes'] for row in candidates),
            'actually_reclaimed_bytes': None}


def _delete_tree(parent, name, device, accounting, expected, removed_record, relative=''):
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if _metadata(info) != expected.get(relative):
        raise ValueError('payload changed during deletion')
    if info.st_dev != device:
        raise ValueError('mounted entry cannot be removed')
    if stat.S_ISREG(info.st_mode):
        if info.st_nlink != 1:
            raise ValueError('shared allocation cannot be removed')
        os.unlink(name, dir_fd=parent)
        accounting['allocated_bytes'] += info.st_blocks * 512
        accounting['files'] += 1
        removed_record.write(json.dumps(relative) + '\n')
        return
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError('linked or special entry cannot be removed')
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if _metadata(os.fstat(descriptor)) != _metadata(info):
            raise ValueError('directory changed before deletion')
        for child in sorted(os.listdir(descriptor)):
            _delete_tree(descriptor, child, device, accounting, expected, removed_record,
                         relative + '/' + child if relative else child)
    finally:
        os.close(descriptor)
    final = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if (final.st_dev, final.st_ino, final.st_mode) != (info.st_dev, info.st_ino, info.st_mode):
        raise ValueError('directory changed before removal')
    os.rmdir(name, dir_fd=parent)
    removed_record.write(json.dumps(relative) + '\n')


def apply_derived_reclamation(root, preview, *, lifecycle_loader, maintenance):
    """Recheck authority, references and namespace before each detached deletion.

    POSIX descriptor anchoring is required. Native Windows apply stays unavailable
    until its deletion path has native validation. Receipts are durable before
    detach; failed deletion retains quarantine and records removed paths separately.
    Removed allocation is measured from file blocks; physical freeing remains
    unknown without evidence about open readers and shared filesystem extents.
    """
    root = _root(root)
    if os.name != 'posix':
        raise ValueError('derived reclamation apply requires validated POSIX anchored deletion')
    if (not isinstance(maintenance, _MaintenanceOwnership) or maintenance.root != str(root)
            or maintenance.exclusive is not True or maintenance.active is not True):
        raise ValueError('apply requires live exclusive host maintenance ownership')
    lock_info = os.fstat(maintenance.descriptor)
    named_lock = (root / _LOCK).lstat()
    if (lock_info.st_dev, lock_info.st_ino) != (named_lock.st_dev, named_lock.st_ino):
        raise ValueError('maintenance lock was replaced')
    if preview.get('root') != str(root) or preview.get('schema_version') != 1:
        raise ValueError('preview belongs to another root or protocol')
    receipt_id = uuid.uuid4().hex
    directory = root / 'artifacts' / 'storage' / 'derived-reclamation' / receipt_id
    if directory.parent.resolve() != directory.parent.absolute():
        raise ValueError('unsafe receipt directory')
    directory.mkdir(parents=True, mode=0o700)
    receipt = {'schema_version': 1, 'root': str(root), 'receipt_id': receipt_id,
               'started_at': datetime.now(timezone.utc).isoformat(), 'status': 'running',
               'actually_reclaimed_bytes': None, 'removed_allocated_bytes': 0,
               'allocation_scope': 'unlinked_regular_file_blocks',
               'filesystem_free_bytes_before': os.statvfs(root).f_bavail * os.statvfs(root).f_frsize,
               'entries': []}
    def publish():
        atomic_write(directory / 'receipt.json', (json.dumps(receipt, sort_keys=True) + '\n').encode())
    publish()
    for planned in preview.get('candidates', []):
        relative = _relative(planned['path'])
        group, _ = _group(relative)
        if not group or not relative.startswith(group + '/workspace/'):
            raise ValueError('preview path is outside recognized derived workspace')
        try:
            lifecycle = lifecycle_loader()
        except Exception as error:
            receipt['status'] = 'lifecycle_recheck_failed'
            receipt['entries'].append({'path': relative, 'status': 'protected_after_recheck',
                                       'error': str(error)})
            publish()
            break
        if not isinstance(lifecycle, Mapping) or lifecycle.get('writers_excluded') is not True:
            receipt['status'] = 'producer_exclusion_unproven'
            receipt['entries'].append({'path': relative, 'status': 'protected_after_recheck',
                                       'reason': 'host producer exclusion is not proven'})
            publish()
            break
        try:
            all_facts, all_references = _facts(root, lifecycle)
            facts, reasons = all_facts.get(group, ({}, ['derived_copy_not_observed']))
            if all_references is not None and _ReferenceIndex(all_references, group).overlaps(relative):
                reasons = [*reasons, 'referenced_or_protected']
            matching = None if reasons or facts.get('execution_id') != planned['execution_id'] else facts
        except (OSError, ValueError, TypeError) as error:
            receipt['status'] = 'lifecycle_recheck_failed'
            receipt['entries'].append({'path': relative, 'status': 'protected_after_recheck',
                                       'error': str(error)})
            publish()
            break
        if matching is None:
            receipt['entries'].append({'path': relative, 'status': 'protected_after_recheck'})
            publish()
            continue
        path = root / relative
        accounting = {'allocated_bytes': 0, 'files': 0}
        entry = None
        parent = quarantine_parent = None
        try:
            before = _scan(path, root.stat().st_dev)
            if list(before['']) != planned.get('observed_entry_stat'):
                raise ValueError('snapshot changed since preview')
            workspace = root / group / 'workspace'
            selection = SourceSelection.from_workspace(workspace, purpose='candidate')
            payload_relative = path.relative_to(workspace).as_posix()
            for name, metadata in before.items():
                value = payload_relative + ('/' + name if name else '')
                if _retained(value, selection) or (stat.S_ISREG(metadata[2]) and selection.exclusion(value) is None):
                    raise ValueError('source, configuration or evidence appeared in payload')
            parent = _open_posix_directory(path.parent)
            quarantine_parent = _open_posix_directory(directory)
            quarantine = str(len(receipt['entries'])) + '-payload'
            namespace_name = str(len(receipt['entries'])) + '-namespace.json'
            removed_name = str(len(receipt['entries'])) + '-removed-paths.jsonl'
            atomic_write(directory / namespace_name, (json.dumps({name: list(value) for name, value in before.items()}, sort_keys=True) + '\n').encode())
            entry = {'path': relative, 'execution_id': planned['execution_id'],
                     'status': 'prepared', 'quarantine': str((directory / quarantine).relative_to(root)),
                     'namespace_record': str(directory / namespace_name),
                     'removed_paths_record': str(directory / removed_name),
                     'removed_paths_complete': False,
                     'source_and_evidence': 'retained_in_original_snapshot',
                     'retained_original_refs': list(matching['retained_original_refs']),
                     'original_capture_complete': True}
            receipt['entries'].append(entry)
            publish()
            try:
                if _scan(path, root.stat().st_dev) != before:
                    raise ValueError('snapshot changed before detach')
                if _metadata(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) != before['']:
                    raise ValueError('anchored payload changed before detach')
                os.rename(path.name, quarantine, src_dir_fd=parent, dst_dir_fd=quarantine_parent)
                entry.update(status='detached', original_capture_complete=False)
                os.fsync(parent)
                os.fsync(quarantine_parent)
                publish()
                # Renaming the root can alter its size; all descendant metadata
                # remains checked, and the root inode must remain the same.
                detached = _scan(directory / quarantine, root.stat().st_dev)
                if detached != before:
                    raise ValueError('detached payload changed')
                removed_fd = os.open(removed_name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=quarantine_parent)
                with os.fdopen(removed_fd, 'w', encoding='utf-8') as removed_record:
                    try:
                        _delete_tree(quarantine_parent, quarantine, root.stat().st_dev, accounting, before, removed_record)
                    finally:
                        removed_record.flush()
                        os.fsync(removed_record.fileno())
                os.fsync(quarantine_parent)
                entry.update(status='removed', removed_allocated_bytes=accounting['allocated_bytes'],
                             actually_reclaimed_bytes=None, removed_files=accounting['files'], removed_paths_complete=True)
                receipt['removed_allocated_bytes'] = sum(row.get('removed_allocated_bytes', 0) for row in receipt['entries'])
            finally:
                os.close(parent)
                parent = None
                os.close(quarantine_parent)
                quarantine_parent = None
        except (OSError, ValueError) as error:
            receipt['status'] = 'partial_failure'
            failure = {'path': relative, 'status': 'failed', 'error': str(error),
                       'actually_reclaimed_bytes': None, 'removed_allocated_bytes': accounting['allocated_bytes'],
                       'removed_files': accounting['files'], 'removed_paths_complete': False}
            if entry is not None:
                entry.update(failure)
            else:
                receipt['entries'].append(failure)
            receipt['removed_allocated_bytes'] = sum(row.get('removed_allocated_bytes', 0) for row in receipt['entries'])
            publish()
            break
        finally:
            if parent is not None:
                os.close(parent)
            if quarantine_parent is not None:
                os.close(quarantine_parent)
        publish()
    if receipt['status'] == 'running':
        receipt['status'] = 'completed'
    receipt['finished_at'] = datetime.now(timezone.utc).isoformat()
    receipt['filesystem_free_bytes_after'] = os.statvfs(root).f_bavail * os.statvfs(root).f_frsize
    receipt['filesystem_free_delta_bytes'] = receipt['filesystem_free_bytes_after'] - receipt['filesystem_free_bytes_before']
    receipt['receipt_path'] = str(directory / 'receipt.json')
    publish()
    return receipt
