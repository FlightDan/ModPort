"""Completed Run-local JDK installations shared through read-only mounts.

The host supplies quiescent source caches and exclusive maintenance ownership.
Gradle homes, daemons, dependency metadata and download archives stay private.
"""
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

from .derived_storage_reclamation import _LOCK, _MaintenanceOwnership, _metadata, _root
from .platform_files import atomic_write


_MANIFEST = 'completed-jdks.json'


def _walk_error(error):
    raise error


def _namespace(home):
    """Inspect code without following an external link or crossing devices."""
    home = Path(home).absolute()
    if home.resolve() != home or not home.is_dir():
        raise ValueError('JDK installation path is redirected')
    device = home.stat().st_dev
    result = {'': _metadata(home.lstat())}
    for current, directories, files in os.walk(home, followlinks=False, onerror=_walk_error):
        for name in directories + files:
            path = Path(current) / name
            info = path.lstat()
            if info.st_dev != device:
                raise ValueError('JDK installation crosses a filesystem')
            if stat.S_ISLNK(info.st_mode):
                target = path.resolve(strict=True)
                if not target.is_relative_to(home):
                    raise ValueError('JDK installation contains an external link')
            elif not stat.S_ISDIR(info.st_mode) and not stat.S_ISREG(info.st_mode):
                raise ValueError('JDK installation contains a special file')
            elif stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                raise ValueError('JDK installation contains a hardlinked file')
            result[path.relative_to(home).as_posix()] = _metadata(info)
    return result


def _release(home, major):
    release = home / 'release'
    executable = home / 'bin' / ('java.exe' if os.name == 'nt' else 'java')
    for path in (release, executable):
        info = path.lstat()
        if path.resolve() != path.absolute() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('JDK release or executable is not a private regular file')
    if release.stat().st_size > 64 * 1024:
        raise ValueError('JDK release metadata exceeds limit')
    if os.name != 'nt' and not executable.stat().st_mode & 0o111:
        raise ValueError('JDK Java launcher is not executable')
    fields = dict(re.findall(r'^([A-Z_]+)="([^"\r\n]*)"$', release.read_text(encoding='utf-8'), re.MULTILINE))
    if not re.fullmatch(str(major) + r'(?:\.[0-9]+)*(?:[+_-][A-Za-z0-9.+_-]+)?', fields.get('JAVA_VERSION', '')):
        raise ValueError('JDK release does not match requested Java major')
    return {key: fields[key] for key in ('JAVA_VERSION', 'IMPLEMENTOR', 'IMPLEMENTOR_VERSION',
                'JAVA_RUNTIME_VERSION', 'OS_ARCH', 'OS_NAME') if key in fields}


def _readonly(home):
    namespace = _namespace(home)
    return all(stat.S_ISLNK(info[2]) or not info[2] & 0o222 for info in namespace.values())


def _manifest(seed, major):
    if seed.resolve() != seed.absolute() or not seed.is_dir() or seed.stat().st_mode & 0o222:
        raise ValueError('completed JDK seed root is not read-only')
    metadata = seed / _MANIFEST
    if metadata.resolve() != metadata.absolute() or not metadata.is_file() or metadata.stat().st_size > 64 * 1024:
        raise ValueError('completed JDK manifest unavailable')
    info = metadata.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o222:
        raise ValueError('completed JDK manifest is not read-only regular metadata')
    value = json.loads(metadata.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('completed JDK manifest is not an object')
    if value.get('schema_version') != 1 or value.get('java_major') != major or not value.get('installations'):
        raise ValueError('completed JDK manifest invalid')
    for item in value['installations']:
        relative = Path(item['home'])
        if relative.is_absolute() or '..' in relative.parts or len(relative.parts) != 1:
            raise ValueError('completed JDK home escapes seed')
        home = seed / relative
        if _release(home, major) != item['release'] or not _readonly(home):
            raise ValueError('completed JDK seed is unavailable for read-only reuse')
    return value


def publish_phase_jdk_seed(root, completed_source_caches, *, maintenance, writers_excluded, java_major=21):
    """Copy completed JDKs once; sources must have no live SDK/build writer.

    ``completed_source_caches`` is host authority, not an inferred terminal state.
    Call only after matching public SDK cleanup and host driver quiescence.
    """
    root = _root(root)
    if os.name != 'posix':
        raise ValueError('shared JDK publication requires validated POSIX maintenance')
    if (not isinstance(maintenance, _MaintenanceOwnership) or maintenance.root != str(root)
            or not maintenance.exclusive or not maintenance.active or writers_excluded is not True):
        raise ValueError('completed JDK publication requires exclusive quiescent maintenance')
    locked, named = os.fstat(maintenance.descriptor), (root / _LOCK).lstat()
    if (locked.st_dev, locked.st_ino) != (named.st_dev, named.st_ino):
        raise ValueError('maintenance lock replaced')
    seed = root / 'toolchains' / 'shared-java'
    if seed.exists():
        return _manifest(seed, java_major)
    if seed.resolve() != seed.absolute():
        raise ValueError('shared JDK seed path is redirected')
    seed.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='.pending-shared-java-', dir=seed.parent))
    installations, releases = [], set()
    try:
        for cache in completed_source_caches:
            cache = Path(cache).absolute()
            if cache.parent != root / 'toolchains' or cache.resolve() != cache or not cache.is_dir():
                raise ValueError('completed source cache is not a direct Run toolchain directory')
            jdks = cache / 'jdks'
            if not jdks.exists():
                continue
            if jdks.resolve() != jdks.absolute() or not jdks.is_dir():
                raise ValueError('completed source JDK directory is redirected')
            for source in sorted(jdks.iterdir()):
                if source.is_symlink():
                    raise ValueError('completed source JDK home is a link')
                if not source.is_dir():
                    continue  # Archives and reservation locks are not code.
                try:
                    release = _release(source, java_major)
                except (FileNotFoundError, ValueError):
                    continue
                identity = tuple(sorted(release.items()))
                if identity in releases:
                    continue
                before = _namespace(source)
                name = 'jdk-' + str(len(installations))
                destination = temporary / name
                shutil.copytree(source, destination, symlinks=True)
                _namespace(destination)
                if _namespace(source) != before:
                    raise ValueError('completed source JDK changed during publication')
                for current, directories, files in os.walk(destination, followlinks=False, onerror=_walk_error):
                    for filename in files:
                        path = Path(current) / filename
                        if not path.is_symlink():
                            os.chmod(path, 0o555 if path.stat().st_mode & 0o111 else 0o444)
                            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                            try:
                                os.fsync(descriptor)
                            finally:
                                os.close(descriptor)
                    for dirname in directories:
                        path = Path(current) / dirname
                        if not path.is_symlink():
                            os.chmod(path, 0o555)
                    os.chmod(current, 0o555)
                    descriptor = os.open(current, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
                installations.append({'home': name, 'release': release,
                    'source': source.relative_to(root).as_posix()})
                releases.add(identity)
        if not installations:
            raise ValueError('no completed matching Java installation supplied')
        value = {'schema_version': 1, 'java_major': java_major, 'installations': installations}
        atomic_write(temporary / _MANIFEST, (json.dumps(value, sort_keys=True) + '\n').encode())
        os.chmod(temporary / _MANIFEST, 0o444)
        os.chmod(temporary, 0o555)
        _manifest(temporary, java_major)
        os.rename(temporary, seed)
        parent = os.open(seed.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
        return value
    finally:
        if temporary.exists():
            for current, directories, files in os.walk(temporary, followlinks=False, onerror=_walk_error):
                os.chmod(current, 0o700)
            shutil.rmtree(temporary)


def phase_jdk_seed_support(root, *, sandbox_base='/modport-shared-jdks', java_major=21):
    """Optional reuse support for direct and nested Gradle invocations.

    The caller must mount ``seed_root`` read-only and forward ``gradle_arguments``
    at process launch through both direct and nested host launcher protocols.
    Init-script property edits are too late for Gradle9.2.1 toolchain discovery.
    For native mounts supply their actual mapped absolute seed path.
    """
    root = _root(root)
    seed = root / 'toolchains' / 'shared-java'
    try:
        value = _manifest(seed, java_major)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None
    base = Path(sandbox_base)
    if not base.is_absolute() or any(character in str(base) for character in ('\n', '\r', '\x00', ',')):
        raise ValueError('invalid sandbox JDK installation path')
    paths = [str(base / item['home']) for item in value['installations']]
    return {'seed_root': seed, 'installation_paths': paths,
            'gradle_arguments': ['-Dorg.gradle.java.installations.paths=' + ','.join(paths)]}
