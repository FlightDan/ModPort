"""Host-owned target environments outside source workspaces."""
import threading
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from .platform_files import assert_no_reparse, make_private_directory


TARGET_RUNTIME_ENV = 'MODPORT_TARGET_RUNTIME_DIR'
TARGET_RUNTIME_MOUNT = '/modport-runtime'
COW_WRITABLE_STAGES = frozenset({'target_verify'})
_PENDING = threading.local()


def _op_attr(operation, key, default=None):
    if isinstance(operation, dict):
        return operation.get(key, default)
    return getattr(operation, key, default)


def cow_runtime_writable(operation):
    stage_id = _op_attr(operation, 'stage_id', '')
    options = _op_attr(operation, 'options') or {}
    return (stage_id in COW_WRITABLE_STAGES
            or bool(options.get('cow_runtime_writable')))


def clear_pending_runtime_tx():
    """Discard any unconsumed pending runtime transaction on the current thread."""
    spec, _PENDING.spec = getattr(_PENDING, 'spec', None), None
    if isinstance(spec, dict):
        from .runtime_cow import discard_unlaunched_tx, release_readonly_pin
        if spec.get('readonly') is True:
            release_readonly_pin(spec['scope_root'], spec.get('nonce'))
        elif spec.get('tx_dir'):
            discard_unlaunched_tx(spec)


def consume_pending_runtime_tx(*, expected_execution_id=None):
    """Hand the transaction opened for the command just built to its lease wrapper."""
    value, _PENDING.spec = getattr(_PENDING, 'spec', None), None
    if (
        expected_execution_id is not None
        and isinstance(value, dict)
        and value.get('execution_id') != expected_execution_id
    ):
        return None
    return value


def reject_runtime_override(environment):
    """The target output grant belongs to the host, never a caller override."""
    if any(isinstance(key, str) and key.casefold() == TARGET_RUNTIME_ENV.casefold()
           for key in (environment or {})):
        raise ValueError('target runtime directory is host-owned and cannot be overridden')


def prepare_target_runtime(root, operation, *, environment=None, native=False):
    """Return ``(directory_or_None, effective_environment)`` for one build.

    Linux mounts the returned directory writable at TARGET_RUNTIME_MOUNT.
    Windows grants that alias but passes its native directory in the environment.
    Call after platform/external-workspace delegation so each actual invocation
    receives the versioned shared environment. Earlier frozen commands retain their layout.
    """
    reject_runtime_override(environment)
    effective = dict(environment or {})
    if operation is None:
        return None, effective
    root = Path(root).absolute()
    op_run_dir = _op_attr(operation, 'run_dir', root)
    if (root.resolve() != root or not root.is_dir()
            or Path(op_run_dir).absolute() != root):
        raise ValueError('target runtime must belong to the active Run directory')
    stage_id = _op_attr(operation, 'stage_id', '')
    payload = _op_attr(operation, 'payload') or {}
    options = _op_attr(operation, 'options') or {}
    command_id = _op_attr(operation, 'command_id', '')
    if stage_id != 'target_partial_build':
        from .shared_environment import shared_environment_layout, _shared_directory, shared_environment_lease
        layout = shared_environment_layout(root, payload=payload, options=options)
        if layout.environment_root is not None:
            directory = _shared_directory(layout.storage_root, layout.environment_root)
            if not native and not options.get('host_runtime_recovery'):
                from .runtime_cow import begin_runtime_tx, runtime_scope, tx_to_spec
                import secrets
                import time
                scope = runtime_scope(regression_scope=(payload.get('regression_scope') or {}).get('scope_id'))
                writable = cow_runtime_writable(operation)
                raw_dl = options.get('deadline_epoch')
                lease_dl = float(raw_dl) if isinstance(raw_dl, (int, float)) and not isinstance(raw_dl, bool) else (time.time() + 300.0)
                with shared_environment_lease(
                    layout.storage_root,
                    (),
                    deadline_epoch=lease_dl,
                    shared_paths=(layout.environment_root,),
                ):
                    tx = begin_runtime_tx(
                        directory,
                        scope,
                        execution_id=command_id or 'step',
                        nonce=secrets.token_hex(8),
                        readonly=not writable,
                        reset_world=layout.reset_world,
                        pin_reader=not writable,
                        deadline_epoch=lease_dl,
                        run_root=root,
                    )
                spec_doc = tx_to_spec(tx, root)
                if options.get('discard_runtime_tx'):
                    spec_doc['discard_tx'] = True
                probe_ver = options.get('probe_verification')
                if isinstance(probe_ver, dict):
                    spec_doc['probe_verification'] = dict(probe_ver)
                _PENDING.spec = spec_doc
                effective[TARGET_RUNTIME_ENV] = TARGET_RUNTIME_MOUNT
                return tx.mount_source, effective
            effective[TARGET_RUNTIME_ENV] = str(directory) if native else TARGET_RUNTIME_MOUNT
            return directory, effective
    if (not isinstance(command_id, str) or not command_id
            or any(ord(character) < 32 for character in command_id)):
        raise ValueError('target runtime requires the active command identity')
    component = quote(command_id, safe='')
    if component in {'.', '..'}:
        component = component.replace('.', '%2E')
    current = root
    assert_no_reparse(current)
    for name in ('runtime', 'target', component):
        child = current / name
        # Check existing ancestors before creating descendants: a rejected
        # link must never cause writes outside the Run during preparation.
        if child.exists() or child.is_symlink():
            assert_no_reparse(child)
            if not child.is_dir():
                raise ValueError('target runtime parent must be a regular directory')
        current = make_private_directory(child)
    directory = current / ('invocation-' + uuid4().hex)
    directory.mkdir(mode=0o700)
    assert_no_reparse(directory)
    effective[TARGET_RUNTIME_ENV] = str(directory) if native else TARGET_RUNTIME_MOUNT
    return directory, effective
