"""Select source inputs without carrying prior execution output into new copies.

Credential and filesystem safety policies remain the responsibility of callers.
Declarations select exact harness files, never a whole mixed runtime directory.
"""
from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
from typing import Mapping


GENERATED_DIRECTORIES = frozenset({
    '.cache', '.gradle', '.m2', '.mypy_cache', '.pytest_cache', '.ruff_cache',
    '.tox', '.venv', '__pycache__', 'build', 'dist', 'node_modules', 'out',
    'target', 'venv',
})
SOURCE_COPY_PURPOSES = frozenset({'candidate', 'goal', 'repair', 'development', 'continuation',
                                  'build_staging', 'cleanup'})
_SOURCE_SUFFIXES = frozenset({'.java', '.kt', '.groovy', '.gradle', '.kts'})


def declared_test_sources(contract):
    """Read valid source path declarations without adding contract approval gates."""
    sources = set()
    evidence = contract.get('test_evidence', {}) if isinstance(contract, Mapping) else {}
    if not isinstance(evidence, Mapping):
        return frozenset()
    for declaration in evidence.values():
        if not isinstance(declaration, Mapping):
            continue
        values = declaration.get('test_source_files', ())
        if not isinstance(values, (list, tuple)):
            continue
        for value in values:
            if not isinstance(value, str) or '\\' in value:
                continue
            path = PurePosixPath(value)
            if (path.as_posix() == value and not path.is_absolute()
                    and len(path.parts) > 1 and path.parts[0] == '.modport'
                    and not any(part in {'.', '..', '.git'} for part in path.parts)
                    and path.suffix in _SOURCE_SUFFIXES):
                sources.add(value)
    return frozenset(sources)


@dataclass(frozen=True)
class SourceSelection:
    purpose: str
    test_source_files: frozenset[str] = frozenset()

    def __post_init__(self):
        if self.purpose not in SOURCE_COPY_PURPOSES:
            raise ValueError('unknown source copy purpose: ' + self.purpose)

    @classmethod
    def from_workspace(cls, workspace, *, purpose):
        workspace = Path(workspace).absolute()
        contract = workspace / '.modport' / 'functional-contract.json'
        try:
            # Selection never follows a contract symlink or reads large runtime files.
            if (contract.resolve() != contract or not contract.is_file()
                    or contract.stat().st_size > 4 * 1024 * 1024):
                return cls(purpose)
            value = json.loads(contract.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return cls(purpose)
        return cls(purpose, declared_test_sources(value))

    def exclusion(self, relative, *, directory=False):
        parts = PurePosixPath(relative).parts
        lowered = tuple(part.casefold() for part in parts)
        if '.sdk-workspace-id' in lowered or '.agentappinfo' in lowered:
            return 'sdk_workspace_identity'
        # Names after src can be legitimate Java/package names.
        before_source = lowered[:lowered.index('src')] if 'src' in lowered else lowered
        if any(part in GENERATED_DIRECTORIES for part in before_source):
            return 'generated_output'
        if lowered[:1] != ('.modport',):
            return None
        if len(lowered) > 1 and lowered[1] in {'runtime', 'evidence', 'goal-reports', 'logs', 'cache', 'run',
                                              'run-client', 'run-server'}:
            return 'runtime_output'
        if any(part in {'runtime', 'cache', 'run', 'logs', 'run-client', 'run-server'}
               for part in before_source[1:]):
            return 'runtime_output'
        if lowered[:2] == ('.modport', 'target-sessions'):
            value = PurePosixPath(relative).as_posix()
            if value in self.test_source_files:
                return None
            if directory and any(source.startswith(value + '/') for source in self.test_source_files):
                return None
            return 'runtime_output'
        return None
