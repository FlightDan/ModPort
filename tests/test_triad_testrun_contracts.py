"""True zero-token Triad contract dry-runs across all workflow modes plus negative contract-break gates."""

from __future__ import annotations

from copy import deepcopy
import unittest
from unittest.mock import patch

from dispatcher_sdk.workflows import Role, StepHandle, testrun_workflow

from modport.sdk_workflows import modport_migration_workflow
from modport.triad_contracts import AGENT_ROLES, STEPS, expected_roles_for_mode


class TriadTestrunContractTests(unittest.TestCase):
    def test_all_workflow_modes_pass_true_testrun_with_rework_and_zero_diagnostics(self) -> None:
        cases = [
            ("migration", "full", True, 1),
            ("migration", "full", False, 1),
            ("migration", "compile_package", True, 1),
            ("migration", "compile_package", False, 1),
            ("artifact_verification", "artifact_verification", True, 0),
            ("skill_generation", "skill_generation", True, 2),
        ]
        for mode, scope, exact, expected_min_reworks in cases:
            with self.subTest(mode=mode, scope=scope, exact=exact):
                req = {
                    "run_id": f"dryrun-{mode}-{scope}-{exact}",
                    "workflow_mode": mode,
                    "validation_scope": scope,
                    "exact_scan_versions": exact,
                    "max_rework_rounds": 4,
                }
                res = testrun_workflow(
                    modport_migration_workflow,
                    req,
                    expected_roles=expected_roles_for_mode(mode, scope, exact),
                    mock_steps=True,
                    exercise_rework=True,
                )
                self.assertEqual("succeeded", res.status, f"diagnostics={res.diagnostics}")
                self.assertEqual([], res.diagnostics)
                self.assertGreaterEqual(res.rework_count, expected_min_reworks)
                if mode == "migration":
                    arch_sessions = {n.session_id for n in res.nodes if n.role == "architect"}
                    self.assertEqual(1, len(arch_sessions), f"architect phases must share 1 session: {arch_sessions}")

    def test_candidate_handoff_fast_forward_passes_testrun_with_rework_and_zero_diagnostics(self) -> None:
        for scope, expected_min_reworks in (("full", 1), ("compile_package", 1)):
            with self.subTest(validation_scope=scope):
                req = {
                    "run_id": f"dryrun-handoff-{scope}",
                    "workflow_mode": "migration",
                    "validation_scope": scope,
                    "exact_scan_versions": True,
                    "handoff_candidate": True,
                    "max_rework_rounds": 4,
                }
                res = testrun_workflow(
                    modport_migration_workflow,
                    req,
                    expected_roles=expected_roles_for_mode("migration", scope, True, handoff_candidate=True),
                    mock_steps=True,
                    exercise_rework=True,
                )
                self.assertEqual("succeeded", res.status, f"diagnostics={res.diagnostics}")
                self.assertEqual([], res.diagnostics)
                self.assertGreaterEqual(res.rework_count, expected_min_reworks)

    def test_negative_missing_output_field_is_caught_by_downstream_input_schema(self) -> None:
        orig_step = STEPS["source"]
        broken_out = deepcopy(orig_step.output_schema)
        broken_out["properties"].pop("source_commit", None)
        if "source_commit" in broken_out.get("required", []):
            broken_out["required"].remove("source_commit")
        broken_out["additionalProperties"] = False
        mutated = StepHandle(
            orig_step.fn,
            name=orig_step.name,
            input_schema=orig_step.input_schema,
            output_schema=broken_out,
            declared_artifacts=orig_step.declared_artifacts,
            consumed_artifacts=orig_step.consumed_artifacts,
            produces_git_commit=orig_step.produces_git_commit,
            requires_git_commit=orig_step.requires_git_commit,
            reworkable=False,
            session_mode="new",
        )
        with patch("modport.sdk_workflows.step_source", mutated):
            res = testrun_workflow(
                modport_migration_workflow,
                {
                    "run_id": "neg-schema",
                    "workflow_mode": "artifact_verification",
                    "validation_scope": "artifact_verification",
                    "exact_scan_versions": True,
                    "max_rework_rounds": 1,
                },
                expected_roles=expected_roles_for_mode("artifact_verification", "artifact_verification", True),
                mock_steps=True,
                exercise_rework=True,
            )
        self.assertEqual("failed", res.status)
        self.assertTrue(any(d.code == "broken_handoff" and "source_commit" in d.message for d in res.diagnostics), res.diagnostics)

    def test_negative_undeclared_upstream_artifact_is_caught_by_consumed_artifacts(self) -> None:
        orig_env = STEPS["environment"]
        reduced_decls = {k: v for k, v in orig_env.declared_artifacts.items() if k != "locked_manifest"}
        mutated = StepHandle(
            orig_env.fn,
            name=orig_env.name,
            input_schema=orig_env.input_schema,
            output_schema=orig_env.output_schema,
            declared_artifacts=reduced_decls,
            consumed_artifacts=orig_env.consumed_artifacts,
            produces_git_commit=orig_env.produces_git_commit,
            requires_git_commit=orig_env.requires_git_commit,
            reworkable=False,
            session_mode="new",
        )
        with patch("modport.sdk_workflows.step_environment", mutated):
            res = testrun_workflow(
                modport_migration_workflow,
                {
                    "run_id": "neg-artifact",
                    "workflow_mode": "artifact_verification",
                    "validation_scope": "artifact_verification",
                    "exact_scan_versions": True,
                    "max_rework_rounds": 1,
                },
                expected_roles=expected_roles_for_mode("artifact_verification", "artifact_verification", True),
                mock_steps=True,
                exercise_rework=True,
            )
        self.assertEqual("failed", res.status)
        self.assertTrue(any(d.code == "broken_handoff" and "locked_manifest" in d.message for d in res.diagnostics), res.diagnostics)

    def test_negative_broken_git_commit_chain_is_caught(self) -> None:
        orig_src = STEPS["source"]
        mutated = StepHandle(
            orig_src.fn,
            name=orig_src.name,
            input_schema=orig_src.input_schema,
            output_schema=orig_src.output_schema,
            declared_artifacts=orig_src.declared_artifacts,
            consumed_artifacts=orig_src.consumed_artifacts,
            produces_git_commit=False,
            requires_git_commit=False,
            reworkable=False,
            session_mode="new",
        )
        with patch("modport.sdk_workflows.step_source", mutated):
            res = testrun_workflow(
                modport_migration_workflow,
                {
                    "run_id": "neg-git",
                    "workflow_mode": "artifact_verification",
                    "validation_scope": "artifact_verification",
                    "exact_scan_versions": True,
                    "max_rework_rounds": 1,
                },
                expected_roles=expected_roles_for_mode("artifact_verification", "artifact_verification", True),
                mock_steps=True,
                exercise_rework=True,
            )
        self.assertEqual("failed", res.status)
        self.assertTrue(any(d.code == "broken_handoff" and "requires_git_commit" in d.message for d in res.diagnostics), res.diagnostics)

    def test_negative_lost_session_continuity_on_reworkable_role_is_caught(self) -> None:
        orig_sdiff = AGENT_ROLES["skill_diff"]
        mutated = Role(
            orig_sdiff.name,
            input_schema=orig_sdiff.input_schema,
            output_schema=orig_sdiff.output_schema,
            declared_artifacts=orig_sdiff.declared_artifacts,
            consumed_artifacts=orig_sdiff.consumed_artifacts,
            produces_git_commit=orig_sdiff.produces_git_commit,
            requires_git_commit=orig_sdiff.requires_git_commit,
            reworkable=True,
            session_mode="new",
        )
        with patch("modport.sdk_workflows.role_skill_diff", mutated):
            res = testrun_workflow(
                modport_migration_workflow,
                {
                    "run_id": "neg-session",
                    "workflow_mode": "skill_generation",
                    "validation_scope": "skill_generation",
                    "exact_scan_versions": True,
                    "max_rework_rounds": 2,
                },
                expected_roles=expected_roles_for_mode("skill_generation", "skill_generation", True),
                mock_steps=True,
                exercise_rework=True,
            )
        self.assertTrue(any(d.code == "lost_session_continuity" and d.role == "skill_diff" for d in res.diagnostics), res.diagnostics)


if __name__ == "__main__":
    unittest.main()
