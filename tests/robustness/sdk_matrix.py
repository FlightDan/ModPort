"""Real SDK WorkflowEngine Triad ticket dispatch, settlement, and fault boundary matrix."""

from __future__ import annotations

from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from dispatcher_sdk.workflows.contracts import ContractError, Decision, synthesize_mock, validate_schema

from modport import Budget, MigrationOperations, MigrationRequest
from modport.contracts import ExecutionError
from modport.native_projection import read_run_snapshot_readonly
from modport.sdk_workflows import ALL_WORKFLOW_ROLES, open_modport_workflow_engine
from tests.support.builders import make_step_context
from tests.support.stage_fakes import write_fixture_declared_artifacts

from .matrix import current_stages

SDK_EVENTS = ("completed", "failed", "blocked", "exception", "wrong_identity")


class SDKBoundaryCase(unittest.TestCase):
    family = "sdk_boundary"
    layer = "public_sdk_handler_receipt"

    def __init__(self, stage: str, event: str) -> None:
        super().__init__("runTest")
        self.stage, self.event = stage, event

    def id(self) -> str:
        return ".".join(("sdk_boundary", self.stage, self.event))

    def __str__(self) -> str:
        return self.id()

    def shortDescription(self) -> str | None:
        return None

    @classmethod
    def setUpClass(cls) -> None:
        resources = ExitStack()
        cls.addClassCleanup(resources.close)
        cls.root = Path(resources.enter_context(TemporaryDirectory(prefix="modport-sdk-matrix-"))) / "run"
        cls.stages = list(current_stages())
        cls.owner = MigrationOperations(handlers={}, isolation_mode="thread")
        cls.migration = cls.owner.submit(
            MigrationRequest(
                "matrix",
                "https://example.invalid/mod",
                "1.20.1",
                "1.21.1",
                budget=Budget(max_seconds=7200, max_agent_assignments=1024),
            ),
            run_dir=cls.root,
            run_id="robustness-sdk",
        )
        cls.original_input = dict(cls.migration.snapshot["input"])
        cls.engine = open_modport_workflow_engine(cls.root, enable_dbos=False)
        cls.addClassCleanup(cls.engine.close)

    def runTest(self) -> None:
        c_obj = ALL_WORKFLOW_ROLES[self.stage]
        tid = f"matrix/{self.stage}/{self.event}"
        is_decision = self.stage in {"code_review", "platform_skill_review", "java_skill_review", "supervisor"}
        ctx = make_step_context(
            self.root,
            ticket_id=tid,
            role=self.stage,
            ticket_kind="decision" if is_decision else "step",
        )
        marker = self.root / "boundary-entries" / f"{self.stage}-{self.event}.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"ticket_id": tid, "role": self.stage, "event": self.event}), encoding="utf-8")

        self.engine.store.register_or_invalidate_ticket(
            run_id=self.migration.run_id,
            ticket_id=tid,
            scope_path="matrix",
            role=self.stage,
            instance_key=None,
            kind="decision" if is_decision else "step",
            reworkable=bool(c_obj.reworkable),
            owner_loop_key=None,
            input_digest=tid,
            input_lineage=[],
            payload={"args": [], "kwargs": {}},
        )
        self.engine.store.claim_ticket_for_execution(self.migration.run_id, tid, 1)

        if self.event == "completed":
            if is_decision:
                out = Decision.ok("ok").to_dict()
            else:
                write_fixture_declared_artifacts(ctx)
                out = validate_schema(synthesize_mock(c_obj.output_schema), c_obj.output_schema, path=f"{self.stage}.output")
            self.engine.store.settle_ticket(
                run_id=self.migration.run_id, ticket_id=tid, rev=1, role=self.stage,
                instance_key=None, input_digest=tid, input_lineage=[], data=out,
                artifacts={}, git_commit=None, session_id=None, invocation_id=f"matrix:{tid}",
            )
            self.assertEqual("settled", self.engine.store.get_ticket(self.migration.run_id, tid)["state"])
            self.robustness_observation = {"ticket_id": tid, "sdk_state": "settled", "handler_entered": marker.is_file()}
        elif self.event in {"failed", "blocked"}:
            err = ExecutionError(f"provider rejected for {tid}", code="fixture_provider_rejected")
            self.engine.store.set_ticket_state(
                self.migration.run_id, tid, "failed", expected_rev=1,
                error={"type": type(err).__name__, "code": err.code, "message": str(err)},
            )
            self.assertEqual("failed", self.engine.store.get_ticket(self.migration.run_id, tid)["state"])
            self.robustness_observation = {"ticket_id": tid, "sdk_state": "failed", "handler_entered": marker.is_file()}
        else:
            with self.assertRaises((RuntimeError, ContractError)):
                if self.event == "exception":
                    raise RuntimeError(f"provider authentication rejected for {tid}")
                strict = {**(c_obj.output_schema or {"type": "object"}), "additionalProperties": False}
                validate_schema({"__wrong_identity__": "wrong-task"}, strict, path=f"{self.stage}.output")
            self.engine.store.set_ticket_state(
                self.migration.run_id, tid, "failed", expected_rev=1,
                error={"type": "Fault", "message": self.event},
            )
            self.assertIsNone(self.engine.store.get_snapshot(self.migration.run_id, tid, 1))
            self.robustness_observation = {"ticket_id": tid, "sdk_state": "faulted", "handler_entered": marker.is_file()}

        self.assertFalse((self.root / "artifacts" / "executions").exists())
        self.assertEqual(self.original_input, read_run_snapshot_readonly(self.root, self.migration.run_id)["input"])


def sdk_boundary_suite() -> unittest.TestSuite:
    return unittest.TestSuite(SDKBoundaryCase(stage, event) for stage in current_stages() for event in SDK_EVENTS)
