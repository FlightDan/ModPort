"""Shared, protected readability guidance for current target authoring."""

from pathlib import Path
from typing import Any, Mapping


AUTHORING_STAGES = frozenset({
    'coder', 'implementation', 'target_revise', 'development_prepare',
    'goal_prepare', 'test_design', 'artifact_test_design',
    'code_cleanup', 'final_cleanup',
})
CLEANUP_STAGES = frozenset({'code_cleanup', 'final_cleanup'})
SKILL_PATH = 'artifacts/rules/debug-skills/code-simplifier/SKILL.md'
CORE_REQUIREMENTS = (
    'Readability and standards: preserve observable behavior, public APIs, registrations, '
    'resources, persistence, networking, frozen IDs and assertions; follow repo and locked '
    'Java/Minecraft/NeoForge conventions; inspect dynamic refs before deleting code; never '
    'weaken tests or add unsolicited hash/checksum/fingerprint gates.'
)


def requirements(command: Any, root: Path) -> str:
    """Return concise authoring readability rules; link cleanup skill only for cleanup stages."""
    authoring = (
        command.stage_id in AUTHORING_STAGES
        or (command.stage_id == 'agent_rework'
            and isinstance(command.payload.get('development_task'), Mapping))
    )
    if not authoring:
        return ''
    text = '\n' + CORE_REQUIREMENTS + '\n'
    if command.stage_id in CLEANUP_STAGES:
        text += (
            'Read the Run-local cleanup skill with modport_sandbox_read_run_artifact: '
            + str(root / SKILL_PATH) + '.\n'
        )
    return text


def append_readability(prompt: str, command: Any, root: Path) -> str:
    """Reinforce a turn without duplicating already-present readability rules."""
    guidance = requirements(command, root)
    if not guidance or guidance in prompt:
        return prompt
    return prompt + guidance
