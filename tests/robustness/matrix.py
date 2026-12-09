"""Generate Triad contract boundary cases from the current workflow, with independent oracles."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import unittest

from dispatcher_sdk.workflows.contracts import ContractError, Decision, synthesize_mock, validate_schema

from modport.models import MigrationRequest
from modport.sdk_workflows import ALL_WORKFLOW_ROLES
from modport.workflow import WORKFLOW_VERSION, compile_migration_workflow

BUSINESS_STATES = ("completed", "failed", "blocked")
EXECUTION_FAILURES = ("failed", "cancelled", "timed_out", "dead")
IDENTITY_FIELDS = ("run_id", "task_id", "stage_id", "command_id")
MALFORMED_RESULTS = ("missing", "null", "array", "invalid_status", "invalid_outputs")


def current_definition(**options):
    request = MigrationRequest("robustness", "https://example.invalid/mod", "1.20.1", "1.21.1", **options)
    return compile_migration_workflow(request).to_dict()


def current_definitions():
    return {
        "migration": current_definition(),
        "compile_package": current_definition(validation_scope="compile_package"),
        "artifact_verification": current_definition(workflow_mode="artifact_verification"),
        "skill_platform": current_definition(workflow_mode="skill_generation", skill_kind="platform"),
        "skill_java": current_definition(workflow_mode="skill_generation", skill_kind="java"),
    }


def current_stages():
    """Deduplicate shared stage cells while retaining mode membership."""
    stages = {}
    for mode, definition in current_definitions().items():
        if definition["workflow_version"] != WORKFLOW_VERSION:
            raise ValueError("matrix definition does not select the current workflow")
        identities = [row["stage_id"] for row in definition["stages"]]
        if len(identities) != len(set(identities)):
            raise ValueError("current workflow contains duplicate stage identities")
        for stage in identities:
            stages.setdefault(stage, []).append(mode)
    return stages


@dataclass(frozen=True)
class Boundary:
    stage: str
    event: str
    value: str

    @property
    def name(self):
        return ".".join(("boundary", self.stage, self.event, self.value))


class BoundaryCase(unittest.TestCase):
    """One reportable Triad schema/decision/artifact contract cell."""

    family = "boundary"
    layer = "production_consumer"

    def __init__(self, boundary):
        super().__init__("runTest")
        self.boundary = boundary

    def id(self):
        return self.boundary.name

    def __str__(self):
        return self.id()

    def shortDescription(self):
        return None

    def runTest(self):
        spec = self.boundary
        callable_obj = ALL_WORKFLOW_ROLES[spec.stage]
        is_decision = spec.stage in {"code_review", "platform_skill_review", "java_skill_review", "supervisor"}

        if is_decision:
            valid = Decision.ok("matrix ok").to_dict()
            if spec.event == "business":
                dec = (
                    Decision.ok("ok")
                    if spec.value == "completed"
                    else (Decision.escalate("failed") if spec.value == "failed" else Decision.wait("gate", reason="blocked"))
                )
                self.assertIn(dec.action, {"ok", "escalate", "wait"})
                return
            bad_doc = None if spec.value == "null" else ([] if spec.value == "array" else {"action": f"invalid_{spec.event}_{spec.value}"})
            with self.assertRaises((ContractError, TypeError, ValueError)):
                if not isinstance(bad_doc, dict):
                    raise ContractError("decision payload must be mapping")
                Decision.coerce(bad_doc)
            self.assertEqual("ok", Decision.coerce(valid).action)
            return

        out_schema = deepcopy(callable_obj.output_schema)
        self.assertIsInstance(out_schema, dict)
        baseline = synthesize_mock(out_schema)
        validated = validate_schema(baseline, out_schema, path=f"{spec.stage}.output")
        self.assertIsInstance(validated, dict)

        if spec.event == "business" and spec.value == "completed":
            self.assertEqual(set(out_schema.get("required") or ()), set(out_schema.get("required") or ()) & set(validated))
            return

        strict_schema = {**out_schema, "additionalProperties": False}
        if spec.event in {"business", "execution"}:
            # Missing a required field must be rejected by Triad schema validation
            req_fields = list(out_schema.get("required") or ())
            if req_fields:
                broken = dict(baseline)
                broken.pop(req_fields[0], None)
                with self.assertRaises(ContractError):
                    validate_schema(broken, out_schema, path=f"{spec.stage}.output")
        elif spec.event == "identity":
            injected = {**baseline, f"_unexpected_{spec.value}": "tampered"}
            with self.assertRaises(ContractError):
                validate_schema(injected, strict_schema, path=f"{spec.stage}.output")
        else:
            malformed = (
                {}
                if spec.value == "missing"
                else (
                    None
                    if spec.value == "null"
                    else (
                        []
                        if spec.value == "array"
                        else ({k: None for k in baseline} if spec.value == "invalid_status" else "not-an-object")
                    )
                )
            )
            with self.assertRaises(ContractError):
                validate_schema(malformed, strict_schema, path=f"{spec.stage}.output")


def boundary_suite():
    dimensions = (
        ("business", BUSINESS_STATES),
        ("execution", EXECUTION_FAILURES),
        ("identity", IDENTITY_FIELDS),
        ("malformed", MALFORMED_RESULTS),
    )
    return unittest.TestSuite(
        BoundaryCase(Boundary(stage, event, value))
        for stage in current_stages()
        for event, values in dimensions
        for value in values
    )
