"""Parameterized matrix cells exercising empty/degenerate Triad stage handoffs."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from dispatcher_sdk.agents.ports import RuntimeRequest
from dispatcher_sdk.core.errors import AdapterError
from dispatcher_sdk.workflows import Decision
from dispatcher_sdk.workflows.contracts import ContractError, validate_schema

from modport.agent_runtime import StructuredRoleAdapter
from modport.development import step_implementation
from modport.execution_plan import _fallback_report, normalize_execution_plan
from modport.triad_contracts import AGENT_ROLES, STEPS
from tests.support.builders import make_run_root, make_step_context
from tests.support.handoff_contracts import DEGENERATE_HANDOFF_CASES, mutate_snapshot_payload


class HandoffContractCase(unittest.TestCase):
    """One parameterized stage-handoff boundary mutation cell."""

    family = "handoff_contract"
    layer = "stage_handoff_payload"

    def __init__(self, spec) -> None:
        super().__init__("runTest")
        self.spec = spec

    def id(self) -> str:
        return f"handoff_contract.{self.spec.case_id}"

    def __str__(self) -> str:
        return self.id()

    def shortDescription(self) -> str | None:
        return None

    def runTest(self) -> None:  # noqa: N802
        cid = self.spec.case_id
        mutated = mutate_snapshot_payload(self.spec.mutation)
        if cid == "empty_list_implementation_snapshot":
            with self.assertRaises(ContractError):
                validate_schema(mutated, STEPS["implementation"].output_schema, path="implementation.output")
        elif cid == "empty_plan_tasks_fallback":
            with TemporaryDirectory(prefix="modport-hc-plan-") as raw:
                root, sha = make_run_root(Path(raw), run_id="hc-plan", with_git=True)
                ctx = make_step_context(
                    root,
                    ticket_id="root/implementation",
                    role="implementation",
                    base_sha=sha,
                    input_artifacts={
                        "development_plan": (json.dumps({"tasks": []}), ".modport/in/development-plan.json"),
                        "migration_plan_doc": ("# Plan\n", ".modport/in/migration-plan.md"),
                        "migration_inventory": (json.dumps({"issues": []}), ".modport/in/migration-inventory.json"),
                        "locked_manifest": (json.dumps({"java_version": 21}), ".modport/in/locked-manifest.json"),
                    },
                )
                with self.assertRaisesRegex(ValueError, "non-empty tasks"):
                    step_implementation.fn(ctx, plan={"task_count": 1, "task_ids": ["unit_core"]}, inventory={}, env={})
                norm_fallback = normalize_execution_plan({"tasks": []})
                self.assertGreaterEqual(len(norm_fallback["tasks"]), 1)
                self.assertEqual("Objective only", _fallback_report([], "Objective only"))
        elif cid == "null_task_dependencies":
            norm = normalize_execution_plan(mutated)
            self.assertEqual([], norm["tasks"][0]["dependencies"])
        elif cid == "empty_outputs_dict_preserved":
            with self.assertRaises(ContractError):
                validate_schema({}, AGENT_ROLES["coder"].output_schema, path="coder.output")
        elif cid == "non_mapping_last_message_json":
            adapter = StructuredRoleAdapter()
            req = RuntimeRequest(
                invocation_id="inv-1", agent="supervisor", config={}, prompt="decide",
                input={}, workspace="/tmp", state_dir="/tmp", session_id=None,
                deadline=None, metadata={"decision_context": {"loop_key": "l1"}},
            )
            with self.assertRaises(AdapterError):
                adapter._finalize_output(req, "[]")
        elif cid == "missing_supervisor_incident_details":
            dec = Decision.retry(reason="dependency_rate_limited")
            self.assertEqual("retry", dec.action)
            self.assertEqual("dependency_rate_limited", dec.reason)
        elif cid == "multi_unit_coder_goal_isolation":
            with TemporaryDirectory(prefix="modport-hc-iso-") as raw:
                root, sha = make_run_root(Path(raw), run_id="iso-run", with_git=True)
                ctx_u2 = make_step_context(root, ticket_id="coder[u2]", role="coder", instance_key="u2", base_sha=sha)
                self.assertFalse((ctx_u2.workspace / ".modport/in/coder-goal.json").exists())
        elif cid == "non_coder_rework_context_propagation":
            with TemporaryDirectory(prefix="modport-hc-rw-") as raw:
                root, sha = make_run_root(Path(raw), run_id="rw-hc", with_git=True)
                ctx = make_step_context(
                    root,
                    ticket_id="platform_diff",
                    role="platform_diff",
                    rev=2,
                    base_sha=sha,
                    session_id="sess-platform-diff-1",
                    rework_feedback={"instructions": "Fix it"},
                )
                self.assertEqual({"instructions": "Fix it"}, ctx.rework_feedback)
                self.assertEqual("sess-platform-diff-1", ctx.session_id)
                self.assertEqual("keyed", AGENT_ROLES["platform_diff"].session_mode)
        else:
            self.fail(f"Unhandled handoff contract case {cid!r}")


def handoff_contract_suite() -> unittest.TestSuite:
    """Return executable unit cells for all declarative handoff mutation contracts."""
    return unittest.TestSuite([HandoffContractCase(spec) for spec in DEGENERATE_HANDOFF_CASES])
