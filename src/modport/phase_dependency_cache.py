"""Completed Run-local Gradle dependencies shared through read-only mounts.

Only modules-2 downloads/metadata are copied. Mutable locks, GC markers and all
other phase-home state remain private. Publication uses host cleanup authority.
"""
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

from .derived_storage_reclamation import _LOCK, _MaintenanceOwnership, _root
from .environment_build_cache import gradle_cache_compatibility
from .phase_toolchain_cache import _namespace, _walk_error
from .platform_files import atomic_write


_MANIFEST = 'completed-dependencies.json'


def _mutable(name):
    return name == 'gc.properties' or name == 'lock' or name.endswith(('.lock', '.lck'))


def _dependency_namespace(modules, *, omit_mutable=False):
    namespace = _namespace(modules)
    if any(stat.S_ISLNK(info[2]) for info in namespace.values()):
        raise ValueError('Gradle dependency seed contains a link')
    retained = {relative: info for relative, info in namespace.items()
                if not any(_mutable(part) for part in Path(relative).parts)}
    if not omit_mutable and len(retained) != len(namespace):
        raise ValueError('completed dependency cache contains mutable markers')
    return retained


def _manifest(seed, gradle_version):
    if seed.resolve() != seed.absolute() or not seed.is_dir() or seed.stat().st_mode & 0o222:
        raise ValueError('completed dependency seed root is not read-only')
    path = seed / _MANIFEST
    info = path.lstat()
    if (path.resolve() != path.absolute() or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1 or info.st_mode & 0o222 or info.st_size > 64 * 1024):
        raise ValueError('completed dependency metadata unavailable')
    value = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(value, dict) or value.get('schema_version') != 1
            or value.get('kind') != 'completed-gradle-modules-2'
            or not isinstance(value.get('gradle_version'), str)):
        raise ValueError('completed dependency metadata invalid')
    compatibility = gradle_cache_compatibility(value['gradle_version'])
    if value.get('compatibility') != compatibility:
        raise ValueError('completed dependency metadata format is inconsistent')
    if gradle_version is not None and gradle_cache_compatibility(gradle_version) != compatibility:
        raise ValueError('completed dependency cache uses another Gradle metadata format')
    modules = seed / 'modules-2'
    namespace = _dependency_namespace(modules)
    if (not (modules / 'files-2.1').is_dir()
            or not (modules / compatibility.removeprefix('modules-2-')).is_dir()
            or not any(stat.S_ISREG(info[2]) for info in namespace.values())):
        raise ValueError('completed dependency cache is empty')
    if any(info[2] & 0o222 for info in namespace.values()):
        raise ValueError('completed dependency cache is writable')
    return value


def publish_phase_dependency_seed(root, completed_source_cache, *, maintenance,
                                  writers_excluded, gradle_version='9.2.1'):
    """Publish once from a cache with host-proven stopped/cleaned SDK writers."""
    root = _root(root)
    if os.name != 'posix':
        raise ValueError('dependency publication requires validated POSIX maintenance')
    if (not isinstance(maintenance, _MaintenanceOwnership) or maintenance.root != str(root)
            or not maintenance.exclusive or not maintenance.active or writers_excluded is not True):
        raise ValueError('dependency publication requires exclusive quiescent maintenance')
    locked, named = os.fstat(maintenance.descriptor), (root / _LOCK).lstat()
    if (locked.st_dev, locked.st_ino) != (named.st_dev, named.st_ino):
        raise ValueError('maintenance lock replaced')
    compatibility = gradle_cache_compatibility(gradle_version)
    seed = root / 'toolchains' / 'shared-gradle-dependencies'
    if seed.exists():
        return _manifest(seed, gradle_version)
    if seed.resolve() != seed.absolute():
        raise ValueError('dependency seed path is redirected')
    if completed_source_cache is None:
        raise ValueError('completed dependency source cleanup is unconfirmed')
    cache = Path(completed_source_cache).absolute()
    if cache.parent != root / 'toolchains' or cache.resolve() != cache or not cache.is_dir():
        raise ValueError('completed dependency source is not a direct Run toolchain cache')
    modules = cache / 'caches' / 'modules-2'
    before = _dependency_namespace(modules, omit_mutable=True)
    if (not (modules / 'files-2.1').is_dir()
            or not (modules / compatibility.removeprefix('modules-2-')).is_dir()
            or not any(stat.S_ISREG(info[2]) for info in before.values())):
        raise ValueError('completed dependency source is empty')
    seed.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='.pending-shared-dependencies-', dir=seed.parent))
    try:
        destination = temporary / 'modules-2'
        shutil.copytree(modules, destination,
                        ignore=lambda directory, names: [name for name in names if _mutable(name)])
        copied = _dependency_namespace(destination)
        if copied.keys() != before.keys() or any(copied[name][3] != before[name][3]
                for name in before if stat.S_ISREG(before[name][2])):
            raise ValueError('completed dependency copy is incomplete')
        if _dependency_namespace(modules, omit_mutable=True) != before:
            raise ValueError('completed dependency source changed during publication')
        for current, directories, files in os.walk(destination, followlinks=False, onerror=_walk_error):
            for name in files:
                path = Path(current) / name
                os.chmod(path, 0o444)
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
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
        value = {'schema_version': 1, 'kind': 'completed-gradle-modules-2',
                 'gradle_version': gradle_version, 'compatibility': compatibility,
                 'source': modules.relative_to(root).as_posix()}
        atomic_write(temporary / _MANIFEST, (json.dumps(value, sort_keys=True) + '\n').encode())
        os.chmod(temporary / _MANIFEST, 0o444)
        os.chmod(temporary, 0o555)
        _manifest(temporary, gradle_version)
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


def phase_dependency_seed_support(root, *, gradle_version=None):
    """Return optional seed root containing modules-2; caller mounts read-only.

    Assign its mapped root to GRADLE_RO_DEP_CACHE. Keep GRADLE_USER_HOME private.
    Bad/missing/incompatible optional seeds are cache misses, never build gates.
    """
    root = _root(root)
    seed = root / 'toolchains' / 'shared-gradle-dependencies'
    try:
        _manifest(seed, gradle_version)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None
    return seed


def declared_wrapper_version(workspace):
    """Read the effective distribution URL, ignoring historical comments."""
    properties = Path(workspace) / 'gradle' / 'wrapper' / 'gradle-wrapper.properties'
    try:
        if (properties.resolve() != properties.absolute() or not properties.is_file()
                or properties.stat().st_size > 256 * 1024):
            return None
        declarations = re.findall(r'^\s*distributionUrl\s*[=:]\s*(.*?)\s*$',
                                  properties.read_text(encoding='utf-8'), re.MULTILINE)
        if not declarations:
            return None
        match = re.search(r'gradle-([0-9.]+)-(?:bin|all)\.zip', declarations[-1])
        if match is None:
            return None
        return match.group(1)
    except (OSError, ValueError, UnicodeError, RuntimeError):
        return None


def phase_dependency_seed_for_workspace(root, workspace):
    """Select only against the project's declared Wrapper metadata format."""
    version = declared_wrapper_version(workspace)
    return phase_dependency_seed_support(root, gradle_version=version) if version else None
