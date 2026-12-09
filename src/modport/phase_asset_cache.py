"""Completed Minecraft objects shared through read-only sandbox mounts.

Indexes and Gradle metadata stay private. Object names come from existing asset
indexes; no content digest is computed. A seed is selected only for an index
whose complete object inventory is present, so new versions retain downloads in
their private writable cache. Publication requires host stopped-writer authority.
"""
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

from .derived_storage_reclamation import _LOCK, _MaintenanceOwnership, _root
from .phase_toolchain_cache import _namespace, _walk_error
from .platform_files import atomic_write


_MANIFEST = 'completed-assets.json'
_MAX_METADATA = 64 * 1024 * 1024
_MAX_OBJECTS = 100_000
_INDEX_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]*\Z')
_OBJECT_NAME = re.compile(r'[0-9a-f]{40}\Z')


def _json(path):
    path = Path(path).absolute()
    if path.resolve() != path:
        raise ValueError('asset metadata path is redirected')
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_METADATA:
            raise ValueError('asset metadata must be bounded regular JSON')
        with os.fdopen(descriptor, 'rb', closefd=False) as stream:
            data = stream.read(_MAX_METADATA + 1)
        if len(data) > _MAX_METADATA:
            raise ValueError('asset metadata exceeds limit')
        return json.loads(data)
    finally:
        os.close(descriptor)


def _inventory(index):
    entries = index.get('objects') if isinstance(index, dict) else None
    if not isinstance(entries, dict) or not entries or len(entries) > _MAX_OBJECTS:
        raise ValueError('asset index object inventory is unavailable')
    result = {}
    for item in entries.values():
        if not isinstance(item, dict):
            raise ValueError('asset index object is invalid')
        name, size = item.get('hash'), item.get('size')
        if (not isinstance(name, str) or not _OBJECT_NAME.fullmatch(name)
                or type(size) is not int or size < 0 or size > 2 * 1024 ** 3):
            raise ValueError('asset index object name or size is invalid')
        if name in result and result[name] != size:
            raise ValueError('asset index has conflicting object sizes')
        result[name] = size
    return result


def _complete(objects, inventory, *, readonly=False):
    if objects.resolve() != objects.absolute() or not objects.is_dir():
        return False
    for name, size in inventory.items():
        path = objects / name[:2] / name
        if path.resolve() != path.absolute():
            return False
        try:
            info = path.lstat()
        except OSError:
            return False
        if (not stat.S_ISREG(info.st_mode) or info.st_size != size
                or info.st_nlink != 1 or (readonly and info.st_mode & 0o222)):
            return False
    return True


def _manifest(seed):
    if (seed.resolve() != seed.absolute() or not seed.is_dir()
            or seed.stat().st_mode & 0o222):
        raise ValueError('completed asset seed is not read-only')
    value = _json(seed / _MANIFEST)
    info = (seed / _MANIFEST).lstat()
    if info.st_nlink != 1 or info.st_mode & 0o222:
        raise ValueError('completed asset metadata is writable or linked')
    if (not isinstance(value, dict) or value.get('schema_version') != 1
            or value.get('kind') != 'completed-minecraft-objects'
            or not isinstance(value.get('indexes'), dict) or not value['indexes']):
        raise ValueError('completed asset metadata is invalid')
    objects = seed / 'objects'
    for number in range(256):
        prefix = objects / f'{number:02x}'
        if (prefix.resolve() != prefix.absolute() or not prefix.is_dir()
                or prefix.stat().st_mode & 0o222):
            raise ValueError('completed asset prefix is unavailable')
    if not objects.is_dir() or objects.stat().st_mode & 0o222:
        raise ValueError('completed asset objects directory is writable')
    for index_id, index in value['indexes'].items():
        if not isinstance(index_id, str) or not _INDEX_ID.fullmatch(index_id):
            raise ValueError('completed asset index identifier is invalid')
        inventory = _inventory(index)
        if not _complete(objects, inventory, readonly=True):
            raise ValueError('completed asset corpus is unavailable')
    return value


def publish_phase_asset_seed(root, completed_asset_roots, *, maintenance, writers_excluded):
    """Copy complete indexed objects from host-proven quiescent asset roots.

    Missing or incomplete indexes publish nothing. Sources may belong to phase
    toolchains or historical private runtime homes inside this Run. The caller
    must establish cleanup for every supplied root before calling this method.
    """
    root = _root(root)
    if (os.name != 'posix' or not isinstance(maintenance, _MaintenanceOwnership)
            or maintenance.root != str(root) or not maintenance.exclusive
            or not maintenance.active or writers_excluded is not True):
        raise ValueError('asset publication requires exclusive quiescent maintenance')
    locked, named = os.fstat(maintenance.descriptor), (root / _LOCK).lstat()
    if (locked.st_dev, locked.st_ino) != (named.st_dev, named.st_ino):
        raise ValueError('maintenance lock replaced')
    seed = root / 'toolchains' / 'shared-minecraft-assets'
    if seed.exists() or seed.is_symlink():
        return _manifest(seed)
    if seed.resolve() != seed.absolute():
        raise ValueError('asset seed path is redirected')
    indexes, sources, observations = {}, {}, []
    for assets in completed_asset_roots:
        assets = Path(assets).absolute()
        if not assets.is_relative_to(root) or assets.resolve() != assets:
            raise ValueError('completed asset source is redirected or outside Run')
        if not assets.exists():
            continue
        before = _namespace(assets)
        if any(stat.S_ISLNK(info[2]) for info in before.values()):
            raise ValueError('completed asset source contains a link')
        observations.append((assets, before))
        for path in sorted((assets / 'indexes').glob('*.json')):
            if not _INDEX_ID.fullmatch(path.stem):
                continue
            try:
                index = _json(path)
                inventory = _inventory(index)
            except (OSError, ValueError, UnicodeError):
                continue
            if not _complete(assets / 'objects', inventory):
                continue
            # Same identifier can be retained only once. Selection against an
            # actual private index still checks its own required object sizes.
            if path.stem in indexes:
                continue
            if any(name in sources and sources[name][1] != size for name, size in inventory.items()):
                continue
            indexes[path.stem] = {'objects': {
                name: {'hash': name, 'size': size} for name, size in inventory.items()}}
            for name, size in inventory.items():
                sources.setdefault(name, (assets / 'objects' / name[:2] / name, size))
    if not indexes:
        return None
    seed.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='.pending-shared-assets-', dir=seed.parent))
    try:
        objects = temporary / 'objects'
        objects.mkdir()
        for number in range(256):
            (objects / f'{number:02x}').mkdir()
        for name, (source, size) in sources.items():
            destination = objects / name[:2] / name
            shutil.copyfile(source, destination)
            if destination.stat().st_size != size:
                raise ValueError('completed asset object copy is incomplete')
            destination.chmod(0o444)
        for assets, before in observations:
            if _namespace(assets) != before:
                raise ValueError('completed asset source changed during publication')
        value = {'schema_version': 1, 'kind': 'completed-minecraft-objects', 'indexes': indexes}
        encoded = (json.dumps(value, sort_keys=True) + '\n').encode()
        if len(encoded) > _MAX_METADATA:
            raise ValueError('completed asset inventory exceeds limit')
        atomic_write(temporary / _MANIFEST, encoded)
        (temporary / _MANIFEST).chmod(0o444)
        for current, directories, files in os.walk(temporary, followlinks=False, onerror=_walk_error):
            for name in files:
                descriptor = os.open(Path(current) / name, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            os.chmod(current, 0o555)
            descriptor = os.open(current, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        _manifest(temporary)
        os.rename(temporary, seed)
        descriptor = os.open(seed.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return value
    finally:
        if temporary.exists():
            for current, directories, files in os.walk(temporary, followlinks=False, onerror=_walk_error):
                os.chmod(current, 0o700)
            shutil.rmtree(temporary)


def phase_asset_seed_support(root, *, asset_index_path=None, index_id=None):
    """Return objects to mount read-only only for the current complete index.

    Prefer the actual private index. Before it exists, the host may supply its
    identifier from the current pinned version manifest. Unknown, incomplete,
    redirected or writable seeds are optional misses, never execution gates.
    """
    try:
        root = _root(root)
        seed = root / 'toolchains' / 'shared-minecraft-assets'
        value = _manifest(seed)
        if asset_index_path is not None:
            inventory = _inventory(_json(asset_index_path))
        elif isinstance(index_id, str) and index_id in value['indexes']:
            inventory = _inventory(value['indexes'][index_id])
        else:
            return None
        if not _complete(seed / 'objects', inventory, readonly=True):
            return None
        return {'objects_root': seed / 'objects',
                'complete_index_ids': sorted(value['indexes'])}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, UnicodeError):
        return None


def phase_asset_seed_for_cache(root, cache):
    """Choose the target's index from its locked Minecraft version metadata.

    Read existing local metadata only; a cache miss retains the normal download
    path. Never guess that an arbitrary completed index belongs to this target.
    """
    try:
        root, cache = _root(root), Path(cache).absolute()
        if cache.parent != root / 'toolchains' or cache.resolve() != cache:
            return None
        locked = _json(root / 'artifacts/locked-manifest.json')
        if not isinstance(locked, dict):
            return None
        minecraft = locked.get('minecraft_version')
        if not isinstance(minecraft, str) or not _INDEX_ID.fullmatch(minecraft):
            return None
        homes = [cache, *(root / 'toolchains' / name for name in (
            'target-gradle-cache', 'gradle-cache', 'target-contract-gradle-cache',
            'acceptance-gradle-cache'))]
        for home in homes:
            path = home / 'caches/neoformruntime/artifacts' / (
                'minecraft_' + minecraft + '_version_manifest.json')
            if not path.exists():
                continue
            version = _json(path)
            if not isinstance(version, dict) or version.get('id') != minecraft:
                continue
            index = version.get('assetIndex')
            if not isinstance(index, dict):
                continue
            index_id = index.get('id')
            if not isinstance(index_id, str) or not _INDEX_ID.fullmatch(index_id):
                continue
            private = cache / 'caches/neoformruntime/assets/indexes' / (index_id + '.json')
            return phase_asset_seed_support(root, asset_index_path=private) if private.exists() else (
                phase_asset_seed_support(root, index_id=index_id))
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, UnicodeError):
        pass
    return None
