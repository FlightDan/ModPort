"""Select source inputs without carrying prior execution output into new copies.

Credential and filesystem safety policies remain the responsibility of callers.
"""
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


GENERATED_DIRECTORIES = frozenset({
    '.cache', '.gradle', '.m2', '.mypy_cache', '.pytest_cache', '.ruff_cache',
    '.tox', '.venv', '__pycache__', 'build', 'dist', 'node_modules', 'out',
    'target', 'venv',
})
SOURCE_COPY_PURPOSES = frozenset({'candidate', 'goal', 'repair', 'development', 'continuation',
                                  'build_staging', 'cleanup'})


@dataclass(frozen=True)
class SourceSelection:
    purpose: str
    test_source_files: frozenset[str] = frozenset()

    def __post_init__(self):
        if self.purpose not in SOURCE_COPY_PURPOSES:
            raise ValueError('unknown source copy purpose: ' + self.purpose)

    @classmethod
    def from_workspace(cls, workspace, *, purpose):
        Path(workspace).absolute()
        return cls(purpose)

    def exclusion(self, relative, *, directory=False):
        del directory
        parts = PurePosixPath(relative).parts
        lowered = tuple(part.casefold() for part in parts)
        if '.sdk-workspace-id' in lowered or '.agentappinfo' in lowered:
            return 'sdk_workspace_identity'
        before_source = lowered[:lowered.index('src')] if 'src' in lowered else lowered
        if any(part in GENERATED_DIRECTORIES for part in before_source):
            return 'generated_output'
        if lowered[:1] != ('.modport',):
            return None
        if len(lowered) > 1 and lowered[1] in {'runtime', 'evidence', 'goal-reports', 'logs', 'cache', 'run',
                                              'run-client', 'run-server', 'target-sessions'}:
            return 'runtime_output'
        if any(part in {'runtime', 'cache', 'run', 'logs', 'run-client', 'run-server'}
               for part in before_source[1:]):
            return 'runtime_output'
        return None
