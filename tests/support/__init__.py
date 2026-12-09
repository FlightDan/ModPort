"""Shared test support library for ModPort unit, contract, fault-injection, and robustness suites."""
from __future__ import annotations

from .builders import (
    init_git_repo,
    make_decision,
    make_run_root,
    make_step_context,
    write_artifact_json,
)
from .handoff_contracts import DEGENERATE_HANDOFF_CASES, HandoffMutationCase, mutate_snapshot_payload
from .sse_fault_server import (
    SSEFaultServer,
    SSEScriptedResponse,
    json_error_response,
    sse_text_chunks,
    sse_tool_call_chunks,
)
from .stage_fakes import Clock, FixtureHandler, SlowFixture, registry, write_fixture_declared_artifacts

__all__ = (
    "Clock",
    "DEGENERATE_HANDOFF_CASES",
    "FixtureHandler",
    "HandoffMutationCase",
    "SSEFaultServer",
    "SSEScriptedResponse",
    "SlowFixture",
    "init_git_repo",
    "json_error_response",
    "make_decision",
    "make_run_root",
    "make_step_context",
    "mutate_snapshot_payload",
    "registry",
    "sse_text_chunks",
    "sse_tool_call_chunks",
    "write_artifact_json",
    "write_fixture_declared_artifacts",
)
