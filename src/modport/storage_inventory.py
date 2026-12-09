"""Read-only storage classification and conservative derived-copy inventory.

The host supplies lifecycle/consumption facts from public SDK observations.
This module neither opens SDK stores nor reads file bodies, hashes, archives,
or deletes files. Estimates cover regular-file allocation, not directory blocks.
"""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import os
from pathlib import Path, PurePosixPath
import stat
from typing import Iterable, Mapping


_DERIVED_ROOTS = {
    'artifacts/host-candidate-views': 'candidate_view',
    'artifacts/goal-checks': 'goal_snapshot',
}


def _relative(value):
    if not isinstance(value, str) or not value or '\\' in value:
        raise ValueError('inventory references must be contained relative paths')
    path = PurePosixPath(value)
    if (path.is_absolute() or path.as_posix() != value
            or any(part in {'.', '..'} for part in path.parts)):
        raise ValueError('inventory references must be contained relative paths')
    return value


def _strings(values: Iterable[str] | None):
    if values is None:
        return None
    if isinstance(values, (str, bytes)):
        raise ValueError('inventory identities must be collections')
    result = frozenset(values)
    if any(not isinstance(value, str) or not value for value in result):
        raise ValueError('inventory identities must be nonempty strings')
    return result


def _group(relative):
    parts = PurePosixPath(relative).parts
    if len(parts) >= 3:
        parent = '/'.join(parts[:2])
        if parent in _DERIVED_ROOTS:
            return '/'.join(parts[:3]), _DERIVED_ROOTS[parent]
    return None, None


def storage_purpose(relative):
    """Assign each file one purpose so totals never sum parent/child rows."""
    path = PurePosixPath(relative)
    parts = path.parts
    group, purpose = _group(relative)
    if group:
        return purpose
    if '.sdk' in parts and 'blobs' in parts:
        return 'evidence'
    if '.sdk' in parts and 'workspaces' in parts:
        return 'author_workspaces'
    if any(part == '.git' or part.endswith('.git') for part in parts):
        return 'git_objects'
    if any(part.endswith(('.sqlite3', '.sqlite3-wal', '.sqlite3-shm')) for part in parts):
        return 'sdk_or_host_state'
    if 'target-sessions' in parts and path.suffix in {'.java', '.kt', '.groovy', '.gradle', '.kts'}:
        return 'harness_inputs'
    if 'target-sessions' in parts or 'runtime' in parts or 'quarantined-runtime' in parts:
        return 'runtime'
    if any(part in {'logs', 'audit-logs'} for part in parts):
        return 'logs'
    if any(part in {'reports', 'audit-report', 'audit-blobs', 'evidence'} for part in parts):
        return 'evidence'
    if parts[:2] == ('workspaces', 'repair-bases'):
        return 'repair_baselines'
    if parts[:1] == ('workspaces',):
        return 'author_workspaces'
    if any(part in {'toolchains', 'dependency-cache', '.gradle', '.cache', 'build', 'node_modules'} for part in parts):
        return 'dependencies_or_generated'
    if parts[:1] in {('source',), ('baseline',), ('source-snapshots',)}:
        return 'source_or_product'
    return 'other'


def inventory_run_storage(root, *, settled_execution_ids=None, active_execution_ids=None,
                          protected_refs=None, derived_copies=None, sdk_snapshot=None,
                          lifecycle_loader=None):
    """Return classified sizes and a derived-copy reclamation preview.

    ``derived_copies`` maps exact relative copy directories to host-owned facts:
    execution_id, cleanup_confirmed, source_reconstructable, evidence_preserved,
    downstream_accounted. Missing facts protect the copy. ``protected_refs=None``
    means reference reachability is unknown. Settled IDs must be authoritative;
    ``sdk_snapshot`` is optional observation provenance, never an inferred state.
    ``lifecycle_loader`` supplies fresh public SDK/reference facts and exposes a
    separate generated-payload preview; its byte estimate does not overlap-add
    whole-copy estimates. No amount is an actual freed-space claim; no deletion occurs.
    """
    lifecycle = None
    if lifecycle_loader is not None:
        lifecycle = lifecycle_loader()
        if not isinstance(lifecycle, Mapping):
            raise ValueError('host lifecycle observation must be an object')
        settled_execution_ids = lifecycle.get('settled_execution_ids')
        active_execution_ids = lifecycle.get('active_execution_ids')
        protected_refs = lifecycle.get('protected_refs')
        derived_copies = lifecycle.get('derived_copies')
        sdk_snapshot = lifecycle.get('sdk_snapshot')
    root = Path(root).absolute()
    if root.resolve() != root or not root.is_dir():
        raise ValueError('storage inventory root must be a real directory without symlinks')
    settled = _strings(settled_execution_ids)
    active = _strings(active_execution_ids)
    protected_values = _strings(protected_refs)
    protected = None if protected_values is None else frozenset(
        _relative(value) for value in protected_values)
    supplied = {} if derived_copies is None else dict(derived_copies)
    for value, facts in supplied.items():
        _relative(value)
        group, _purpose = _group(value)
        if group != value or not isinstance(facts, Mapping):
            raise ValueError('derived-copy facts must name exact recognized copy directories')
    if protected is not None:
        retained = set(protected)
        for facts in supplied.values():
            refs = facts.get('retained_original_refs', ())
            if isinstance(refs, (list, tuple)):
                for value in refs:
                    try:
                        retained.add(_relative(value))
                    except ValueError:
                        pass  # Invalid declarations cannot add a removable reference.
        protected = frozenset(retained)

    groups, inodes, diagnostics = {}, {}, []
    categories = defaultdict(lambda: {'logical_bytes': 0, 'allocated_bytes': 0,
                                      'files': 0, 'allocation_known': True})
    pending = [root]
    files = links = namespace_bytes = 0
    while pending:
        directory = pending.pop()
        if directory.resolve() != directory:
            diagnostics.append({'path': directory.relative_to(root).as_posix(),
                                'reason': 'directory_changed_or_symlinked'})
            continue
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError as error:
            diagnostics.append({'path': directory.relative_to(root).as_posix(),
                                'reason': 'unreadable_directory', 'error': type(error).__name__})
            continue
        children = []
        for entry in entries:
            path = Path(entry.path)
            relative = path.relative_to(root).as_posix()
            group, purpose = _group(relative)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as error:
                diagnostics.append({'path': relative, 'reason': 'unreadable_entry',
                                    'error': type(error).__name__})
                continue
            if group == relative and stat.S_ISDIR(info.st_mode):
                groups[group] = {'path': group, 'purpose': purpose, 'logical_bytes': 0,
                                 'allocated_bytes': 0, 'unique_logical_bytes': 0, 'files': 0,
                                 'allocation_known': True}
            if stat.S_ISDIR(info.st_mode):
                children.append(path)
                continue
            if not stat.S_ISREG(info.st_mode):
                diagnostics.append({'path': relative, 'reason': 'symlink_or_special_file'})
                continue
            files += 1
            namespace_bytes += info.st_size
            allocated = info.st_blocks * 512 if hasattr(info, 'st_blocks') else None
            if group in groups:
                groups[group]['logical_bytes'] += info.st_size
                groups[group]['files'] += 1
            key = (info.st_dev, info.st_ino)
            if key in inodes:
                links += 1
                inodes[key]['links'].append((relative, group))
                continue
            inodes[key] = {'size': info.st_size, 'allocated': allocated,
                           'nlink': info.st_nlink, 'links': [(relative, group)]}
            category = categories[storage_purpose(relative)]
            category['logical_bytes'] += info.st_size
            category['files'] += 1
            if allocated is None:
                category['allocation_known'] = False
            else:
                category['allocated_bytes'] += allocated
            if group in groups:
                groups[group]['unique_logical_bytes'] += info.st_size
                if allocated is None:
                    groups[group]['allocation_known'] = False
                else:
                    groups[group]['allocated_bytes'] += allocated
        pending.extend(reversed(children))

    incomplete = bool(diagnostics)
    for group, row in groups.items():
        facts = supplied.get(group, {})
        execution = facts.get('execution_id')
        reasons = []
        if settled is None or not isinstance(execution, str) or execution not in settled:
            reasons.append('execution_not_proven_settled')
        if active is None:
            reasons.append('execution_activity_unknown')
        elif execution in active:
            reasons.append('execution_active')
        if protected is None:
            reasons.append('protected_references_unknown')
        elif any(ref == group or ref.startswith(group + '/') or group.startswith(ref + '/')
                 for ref in protected):
            reasons.append('referenced_or_protected')
        for field in ('cleanup_confirmed', 'source_reconstructable', 'evidence_preserved', 'downstream_accounted'):
            if facts.get(field) is not True:
                reasons.append(field + '_not_proven')
        if lifecycle is not None and lifecycle.get('reference_scan_complete') is not True:
            reasons.append('reference_scan_incomplete')
        if incomplete:
            reasons.append('inventory_incomplete')
        row.update(execution_id=execution, status='protected' if reasons else 'reclaimable',
                   reasons=reasons or ['settled_unused_reconstructable_copy'],
                   estimated_reclaimable_bytes=0)
        if not row.pop('allocation_known'):
            row['allocated_bytes'] = None

    estimate = 0
    allocation_estimate_known = True
    for inode in inodes.values():
        owning_groups = {group for _path, group in inode['links']}
        removable = owning_groups and None not in owning_groups and all(
            groups[group]['status'] == 'reclaimable' for group in owning_groups)
        if not removable:
            continue
        if len(inode['links']) != inode['nlink']:
            for group in owning_groups:
                if 'external_or_unobserved_hardlinks' not in groups[group]['reasons']:
                    groups[group]['reasons'].append('external_or_unobserved_hardlinks')
            continue
        if inode['allocated'] is None:
            allocation_estimate_known = False
            for group in owning_groups:
                groups[group]['estimated_reclaimable_bytes'] = None
            continue
        estimate += inode['allocated']
        owner = sorted(owning_groups)[0]
        if groups[owner]['estimated_reclaimable_bytes'] is not None:
            groups[owner]['estimated_reclaimable_bytes'] += inode['allocated']

    allocation_known = True
    for row in categories.values():
        if not row.pop('allocation_known'):
            allocation_known = False
            row['allocated_bytes'] = None
    generated = None
    if lifecycle is not None:
        from .derived_storage_reclamation import preview_derived_reclamation
        generated = preview_derived_reclamation(root, lifecycle_loader=lambda: lifecycle)
    return {'schema_version': 1, 'mode': 'read_only', 'root': str(root),
            'observed_at': datetime.now(timezone.utc).isoformat(),
            'sdk_snapshot': None if sdk_snapshot is None else dict(sdk_snapshot),
            'complete': not incomplete, 'allocation_scope': 'regular_file_data',
            'copy_logical_scope': 'namespace_file_sizes',
            'copy_allocation_scope': 'unique_inode_attribution',
            'logical_bytes': sum(inode['size'] for inode in inodes.values()),
            'namespace_logical_bytes': namespace_bytes,
            'allocated_bytes': sum(inode['allocated'] or 0 for inode in inodes.values()) if allocation_known else None,
            'files': files, 'unique_files': len(inodes), 'hardlink_aliases': links,
            'categories': dict(categories), 'derived_copies': list(groups.values()),
            'estimated_reclaimable_bytes': estimate if allocation_estimate_known else None,
            'actually_reclaimed_bytes': None, 'diagnostics': diagnostics,
            'generated_reclamation': generated,
            'copy_status_counts': dict(Counter(row['status'] for row in groups.values()))}
