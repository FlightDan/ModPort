"""Workflow compilation, retry policy, compile-package mode, and execution budget tests."""
# --- Source: test_workflow.py ---
import unittest

from modport import MigrationRequest

from modport.workflow import (AGENT_STAGES, DEPENDENCIES, MAIN_STAGES, STAGE_IDS,
                              WORKFLOW_VERSION, agent_model_policy,
                              compile_migration_workflow)

from modport.sdk_workflows import ALL_WORKFLOW_ROLES

class WorkflowTests(unittest.TestCase):
    def test_new_rules_and_registry_cover_the_same_single_step_operations(self):
        request = MigrationRequest('example', 'https://example.invalid/mod.git', '1.21', '26.1')
        definition = compile_migration_workflow(request).to_dict()
        self.assertEqual(definition['format_version'], 2)
        self.assertEqual(definition['budget']['max_rework_rounds'], 10)
        self.assertTrue(set(STAGE_IDS).issubset(set(ALL_WORKFLOW_ROLES) | {'development'}))
        for required_role in ('source', 'environment', 'implementation', 'coder', 'development_integrate', 'code_review', 'target_build', 'delivery', 'supervisor'):
            self.assertIn(required_role, ALL_WORKFLOW_ROLES)
        self.assertNotIn('agent_dispatcher', str(definition))
        self.assertNotIn('build_test_loop', STAGE_IDS)
        self.assertNotIn('contract_review_freeze', STAGE_IDS)

    def test_structural_dependencies_acyclic_and_repairs_have_no_back_edges(self):
        def visit(stage, stack):
            self.assertNotIn(stage, stack)
            for dependency in DEPENDENCIES[stage]:
                visit(dependency, stack + [stage])
        for stage in STAGE_IDS:
            visit(stage, [])
        self.assertIn('target_build', MAIN_STAGES)
        self.assertNotIn('target_build', AGENT_STAGES)
        self.assertNotIn('acceptance_build', AGENT_STAGES)

    def test_compile_package_scope_keeps_baseline_suite_and_defers_target_acceptance(self):
        self.assertEqual(1, WORKFLOW_VERSION)
        request = MigrationRequest('example', 'https://example.invalid/mod.git', '1.21', '26.1',
                                   validation_scope='compile_package')
        definition = compile_migration_workflow(request).to_dict()
        main = definition['main_stages']
        for stage in ('acceptance_build', 'client_smoke', 'final_cleanup'):
            self.assertNotIn(stage, main)
        self.assertEqual('acceptance_preflight', definition['next_stage']['code_review'])
        self.assertEqual('delivery', definition['next_stage']['acceptance_preflight'])
        self.assertEqual('compile_package', definition['validation_policy']['scope'])
        self.assertEqual(['manifest_alignment', 'target_compile', 'target_package'],
                         definition['validation_policy']['required_checks'])
        self.assertIn('neoforge_server_probe',
                      definition['validation_policy']['deferred_checks'])
        self.assertIn('target_build', main)
        self.assertIn('research_cleanup', definition['early_stages'])
        self.assertEqual(['code_cleanup'], next(row['depends_on'] for row in
                         definition['stages'] if row['stage_id'] == 'target_build'))
        self.assertEqual('unverified', definition['validation_policy']['acceptance_status'])
        self.assertEqual(('bailian/deepseek-v4-flash-0731', 'xhigh'),
                         agent_model_policy(WORKFLOW_VERSION, 'migration_plan'))
        self.assertEqual({'model': 'bailian/deepseek-v4-flash-0731', 'reasoning_effort': 'xhigh'},
                         definition['agent_model_policy']['stage_overrides']['migration_plan'])

        default = MigrationRequest('example', 'https://example.invalid/mod.git', '1.21', '26.1')
        self.assertNotIn('validation_scope', default.to_dict())

    def test_prompts_role_scope_target_runtime_and_deduplicate_decision_guidance(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from modport.prompts import READONLY_ROLES, STAGE_PROMPTS, role_prompt_text

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / 'run'
            root.mkdir()
            be_prompt = role_prompt_text('code_review')
            self.assertNotIn('MODPORT_TARGET_RUNTIME_DIR', be_prompt)
            self.assertIn('submit_decision', be_prompt)
            self.assertFalse((root / 'artifacts/executions').exists())

            wd_prompt = role_prompt_text('supervisor')
            self.assertIn('submit_decision', wd_prompt)
            self.assertIn('code_review', READONLY_ROLES)
            self.assertIn('supervisor', READONLY_ROLES)
            self.assertIn('coder', STAGE_PROMPTS)

    def test_prompt_size_budgets_and_role_isolation(self):
        from modport.prompts import (
            READONLY_ROLES,
            STAGE_PROMPTS,
            role_prompt_text,
            stage_protocol_tier,
            stage_rule_keys,
        )

        for retired in ('contract_draft', 'contract_revise', 'contract_review', 'gap_research'):
            self.assertNotIn(retired, STAGE_PROMPTS)

        self.assertEqual('weak', stage_protocol_tier('background'))
        self.assertEqual('weak', stage_protocol_tier('research_cleanup'))
        self.assertEqual('weak', stage_protocol_tier('code_cleanup'))
        self.assertEqual('strong', stage_protocol_tier('coder'))
        self.assertEqual('strong', stage_protocol_tier('migration_plan'))
        self.assertEqual('strong', stage_protocol_tier('code_review'))
        self.assertEqual((), stage_rule_keys('background'))
        self.assertEqual(('agent_rules',), stage_rule_keys('coder'))
        self.assertEqual(('agent_rules',), stage_rule_keys('code_review'))
        self.assertEqual(('evidence_protocol',), stage_rule_keys('platform_diff'))
        self.assertEqual(('agent_rules', 'evidence_protocol'), stage_rule_keys('migration_plan'))

        for role_name in STAGE_PROMPTS:
            full_prompt = role_prompt_text(role_name)
            self.assertLessEqual(len(full_prompt), 12_000, f'{role_name} prompt exceeded budget')
            self.assertIn('_sdk_rework_feedback', full_prompt)
            if role_name in ('code_cleanup', 'final_cleanup'):
                self.assertIn('code-simplifier/SKILL.md', full_prompt)
            if role_name in READONLY_ROLES:
                self.assertNotIn('MODPORT_TARGET_RUNTIME_DIR', full_prompt)


# --- Source: test_compile_package_completion.py ---
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from modport.handlers import PENDING_VERIFICATION_SCOPES, step_delivery
from modport.models import Budget, LockedManifest, MigrationRequest
from modport.operations import MigrationOperations
from modport.workflow import WORKFLOW_VERSION, compile_migration_workflow
from tests.support.builders import make_run_root, make_step_context
from tests.support.stage_fakes import registry

class CompilePackageCompletionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.request = MigrationRequest(
            "example",
            "https://example.invalid/source.git",
            "1.20.1",
            "26.1.2",
            source_revision="a" * 40,
            budget=Budget(max_seconds=300),
            validation_scope="compile_package",
        )
        self.definition = compile_migration_workflow(self.request).to_dict()

    def _prepare_delivery_ctx(self, base: Path, *, with_valid_jar: bool = True, align_status: str = "passed"):
        root, sha = make_run_root(
            base,
            run_id="run-cp-1",
            files={
                "src/main/java/ExampleMod.java": "public class ExampleMod {}\n",
                "src/main/resources/META-INF/neoforge.mods.toml": 'modLoader="javafml"\nloaderVersion="[1,)"\nlicense="MIT"\n[[mods]]\nmodId="example"\nversion="1.0"\n',
            },
        )
        manifest = LockedManifest(
            self.request,
            "26.1.2.106",
            source_commit="a" * 40,
            java_toolchain={"executable": "jdks/current/bin/java"},
        )
        jar_file = base / "built.jar"
        if with_valid_jar:
            with TemporaryDirectory() as classes:
                subprocess.run(["javac", "-d", classes, "-e" if False else "-g:none"], check=False, stderr=subprocess.DEVNULL)
                src_java = base / "ExampleMod.java"
                src_java.write_text("public class ExampleMod {}\n", encoding="utf-8")
                subprocess.run(["javac", "-d", classes, str(src_java)], check=True)
                with ZipFile(jar_file, "w") as archive:
                    archive.write(Path(classes) / "ExampleMod.class", "ExampleMod.class")
                    archive.writestr(
                        "META-INF/neoforge.mods.toml",
                        'modLoader="javafml"\nloaderVersion="[1,)"\nlicense="MIT"\n[[mods]]\nmodId="example"\nversion="1.0"\n',
                    )
        else:
            with ZipFile(jar_file, "w") as archive:
                archive.writestr(
                    "META-INF/neoforge.mods.toml",
                    'modLoader="javafml"\nloaderVersion="[1,)"\nlicense="MIT"\n[[mods]]\nmodId="wrong_mod"\nversion="1.0"\n',
                )
        ctx = make_step_context(
            root,
            ticket_id="delivery",
            role="delivery",
            base_sha=sha,
            input_artifacts={
                "source_manifest": (json.dumps({"declared_mod_ids": ["example"]}), ".modport/in/source-manifest.json"),
                "locked_manifest": (json.dumps(manifest.to_dict()), ".modport/in/locked-manifest.json"),
                "manifest_alignment": (json.dumps({"status": align_status}), ".modport/in/manifest-alignment-report.json"),
            },
        )
        jar_handle = ctx.blobs.put_bytes(jar_file.read_bytes(), name="primary_jar", source_path="build/libs/example-1.0.jar")
        pkg_doc = {"jars": [{"relative_path": "build/libs/example-1.0.jar", "handle": jar_handle.to_dict()}]}
        pkg_in = ctx.workspace / ".modport/in/packaged-jars.json"
        pkg_in.parent.mkdir(parents=True, exist_ok=True)
        pkg_in.write_text(json.dumps(pkg_doc), encoding="utf-8")
        return root, ctx

    def test_compile_package_workflow_definition_routes_delivery_without_runtime_probes(self) -> None:
        self.assertEqual(WORKFLOW_VERSION, self.definition["workflow_version"])
        self.assertEqual("compile_package", self.definition["validation_policy"]["scope"])
        main_stages = list(self.definition["main_stages"])
        for omitted in ("acceptance_build", "client_smoke", "final_cleanup"):
            self.assertNotIn(omitted, main_stages)
        for included in ("target_build", "code_review", "acceptance_preflight", "delivery"):
            self.assertIn(included, main_stages)
        stages = {row["stage_id"]: row for row in self.definition["stages"]}
        self.assertEqual(["code_review"], stages["acceptance_preflight"]["depends_on"])
        self.assertEqual(["acceptance_preflight"], stages["delivery"]["depends_on"])

    def test_compile_package_execution_omits_runtime_probes_and_settles_unverified(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "cp-e2e"
            ops = MigrationOperations(handlers=registry(), isolation_mode="thread")
            done = ops.run(self.request, run_dir=root, run_id="cp-e2e-1")
            self.assertEqual("succeeded", done.status)
            tasks = set(done.snapshot["tasks"])
            self.assertIn("acceptance_preflight", tasks)
            self.assertIn("delivery", tasks)
            self.assertNotIn("acceptance_build", tasks)
            self.assertNotIn("client_smoke", tasks)
            self.assertNotIn("final_cleanup", tasks)

    def test_delivery_succeeds_without_server_or_client_probe_reports_when_hard_gates_pass(self) -> None:
        with TemporaryDirectory() as tmp:
            root, ctx = self._prepare_delivery_ctx(Path(tmp), with_valid_jar=True, align_status="passed")
            res = step_delivery.fn(
                ctx,
                source={"mod_id": "example", "target_minecraft": "26.1.2"},
                env={"minecraft_version": "26.1.2"},
                build={"status": "passed"},
                preflight={"status": "passed"},
            )
            self.assertEqual("unverified", res["status"])
            self.assertEqual("passed", res["hard_gates_status"])
            self.assertEqual("unverified", res["acceptance_status"])
            report = json.loads((root / "artifacts" / "delivery-report.json").read_text(encoding="utf-8"))
            self.assertEqual("passed", report["hard_gates_status"])
            self.assertEqual(list(PENDING_VERIFICATION_SCOPES), report["pending_verification"])
            self.assertTrue((root / "artifacts/packages/build/libs/example-1.0.jar").is_file())

    def test_delivery_fails_when_jar_missing_or_manifest_alignment_fails(self) -> None:
        with TemporaryDirectory() as tmp:
            _root, ctx = self._prepare_delivery_ctx(Path(tmp) / "no-jar", with_valid_jar=True, align_status="passed")
            (ctx.workspace / ".modport/in/packaged-jars.json").write_text('{"jars": []}', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "manifest_alignment_failed|No deliverable JAR|jar_missing"):
                step_delivery.fn(ctx, source={"mod_id": "example"}, env={}, build={}, preflight={"status": "passed"})

        with TemporaryDirectory() as tmp:
            _root, ctx = self._prepare_delivery_ctx(Path(tmp) / "bad-align", with_valid_jar=True, align_status="failed")
            with self.assertRaisesRegex(RuntimeError, "manifest_alignment_failed"):
                step_delivery.fn(ctx, source={"mod_id": "example"}, env={}, build={}, preflight={"status": "passed"})

        with TemporaryDirectory() as tmp:
            _root, ctx = self._prepare_delivery_ctx(Path(tmp) / "bad-jar", with_valid_jar=False, align_status="passed")
            with self.assertRaisesRegex(RuntimeError, "manifest_alignment_failed"):
                step_delivery.fn(ctx, source={"mod_id": "example"}, env={}, build={}, preflight={"status": "passed"})


# --- Source: test_retry_policy.py ---
from dataclasses import replace

import unittest

from modport.models import MigrationRequest

from modport.retry_policy import apply_budget_overrides, validate_retry_request

class RetryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.parent = MigrationRequest('example', 'https://example.invalid/mod', '1.20.1', '1.21.1', source_revision='a' * 40)

    def test_default_preserves_every_input(self):
        self.assertEqual(apply_budget_overrides(self.parent), self.parent)
        self.assertEqual(validate_retry_request(self.parent.to_dict(), self.parent)['changes'], {})

    def test_explicit_dependency_cache_override_is_audited_without_source_changes(self):
        child = replace(self.parent, dependency_cache="/tmp/verified-dependencies")
        with self.assertRaises(ValueError):
            validate_retry_request(self.parent, child)
        audit = validate_retry_request(self.parent, child, dependency_cache=child.dependency_cache)
        self.assertEqual(audit["dependency_cache_override"], {"before": None, "after": child.dependency_cache})
        self.assertIsNone(self.parent.dependency_cache)
        with self.assertRaises(ValueError):
            validate_retry_request(self.parent, replace(child, source_revision="b" * 40),
                                   dependency_cache=child.dependency_cache)

    def test_override_audit_and_parent_immutable(self):
        child = apply_budget_overrides(self.parent, {'max_seconds': None, 'max_agent_assignments': 100}, 'More time')
        audit = validate_retry_request(self.parent, child, {'max_seconds': None, 'max_agent_assignments': 100}, 'More time')
        self.assertEqual(audit['changes']['max_seconds'], {'before': 43200, 'after': None})
        self.assertIsNone(self.parent.budget.max_agent_assignments)

    def test_rejects_types_unknown_fields_and_missing_reason(self):
        for overrides in ({'max_seconds': True}, {'max_seconds': '40'}, {'max_seconds': 1.0},
                          {'max_seconds': -1}, {'execution_max_attempts': 0}, {'max_rework_rounds': None},
                          {'max_parallel_coders': 10}, {'max_agent_assignments': 41}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                apply_budget_overrides(self.parent, overrides)
        for reason in ('', '  ', 1):
            with self.assertRaises(ValueError):
                apply_budget_overrides(self.parent, {'max_seconds': 50}, reason)

    def test_rejects_nonbudget_changes_and_mutable_revision(self):
        for name, value in [('source_revision', 'b' * 40), ('target_minecraft', '1.21.2'), ('max_parallel_coders', 2)]:
            with self.assertRaises(ValueError):
                validate_retry_request(self.parent, replace(self.parent, **{name: value}))
        with self.assertRaises(ValueError):
            apply_budget_overrides(replace(self.parent, source_revision='main'))
        with self.assertRaises(ValueError):
            validate_retry_request(self.parent, {**self.parent.to_dict(), 'contract': 'changed'})


# --- Source: test_execution_budget.py ---
from pathlib import Path

import subprocess

import sys

import tempfile

import time

from types import SimpleNamespace

import unittest

from unittest.mock import patch

from modport.execution_budget import (
    BudgetClockUnknownError, BudgetEnvelope, ClockCheckpoint, DeadlineConstraint,
    SDK_LEASE_SECONDS,
    current_deadline_budget, deadline_budget, execution_budget, remaining_timeout,
)
from modport.handlers import _remaining_timeout

class BudgetContext:
    def __init__(self, command, deadline_at, *, reserve_seconds=0):
        self.command = command
        self.lease = SimpleNamespace(expires_at=10_000_000)
        self.envelope = BudgetEnvelope((DeadlineConstraint(
            "sdk-execution", "execution", deadline_at, reserve_seconds),), self.sample())

    @staticmethod
    def sample():
        return ClockCheckpoint(time.time(), time.monotonic(), "modport-budget-test", "boot")

    @property
    def budget(self):
        self.envelope = self.envelope.recheckpoint(sample=self.sample())
        return self.envelope.view(sample=self.envelope.checkpoint)

class ExecutionBudgetTests(unittest.TestCase):
    @staticmethod
    def command(*, deadline=None):
        return SimpleNamespace(
            run_id="run", task_id="source", stage_id="source",
            command_id="run:source:1", run_dir="/tmp/modport-budget-fixture",
            payload={}, options={} if deadline is None else {"deadline_epoch": deadline},
        )

    @staticmethod
    def sdk_context(*, seconds, deadline_at, payload=None, reserve_seconds=0):
        return BudgetContext(
            SimpleNamespace(
                execution_id="run:source:1", timeout_seconds=seconds,
                payload={} if payload is None else payload,
            ),
            deadline_at, reserve_seconds=reserve_seconds,
        )

    def test_nested_timeout_reserves_sixty_seconds_and_restores_context(self):
        operation = self.command()
        with patch("modport.execution_budget.time.monotonic", return_value=1000.0), \
                patch("modport.execution_budget.time.time", return_value=100.0):
            with execution_budget(self.sdk_context(seconds=7200, deadline_at=7300)):
                self.assertEqual(7140, remaining_timeout(operation, 7200))
                self.assertEqual(35, remaining_timeout(operation, 35))
            self.assertEqual(7200, remaining_timeout(operation, 7200))

    def test_nested_budget_combines_run_deadline_and_sdk_work_bound(self):
        operation = self.command(deadline=102)
        with patch("modport.execution_budget.time.monotonic", return_value=1000.0), \
                patch("modport.execution_budget.time.time", return_value=100.0):
            with execution_budget(self.sdk_context(seconds=7200, deadline_at=165)):
                with self.assertRaisesRegex(TimeoutError, "settlement"):
                    remaining_timeout(operation, 7200)
        operation = self.command()
        with patch("modport.execution_budget.time.monotonic", return_value=1000.0), \
                patch("modport.execution_budget.time.time", return_value=100.0):
            with execution_budget(self.sdk_context(seconds=120, deadline_at=220)):
                self.assertEqual(96, remaining_timeout(operation, 7200))

    def test_expired_budget_rejects_new_work_without_changing_operation(self):
        operation = self.command()
        frozen = dict(operation.__dict__)
        with patch("modport.execution_budget.time.time", return_value=150.0), \
                patch("modport.execution_budget.time.monotonic", return_value=1000.0):
            with execution_budget(self.sdk_context(seconds=60, deadline_at=160)):
                with self.assertRaisesRegex(TimeoutError, "settlement"):
                    remaining_timeout(operation, 7200)
        self.assertEqual(frozen, dict(operation.__dict__))

    def test_cross_operation_timeout_cannot_inherit_another_execution(self):
        other = SimpleNamespace(
            run_id="run", task_id="other", stage_id="source",
            command_id="run:other:1", run_dir="/tmp/modport-budget-fixture",
            payload={}, options={},
        )
        with patch("modport.execution_budget.time.monotonic", return_value=1000.0), \
                patch("modport.execution_budget.time.time", return_value=100.0):
            with execution_budget(self.sdk_context(seconds=120, deadline_at=195)):
                with self.assertRaisesRegex(ValueError, "identity"):
                    remaining_timeout(other, 30)

    def test_absolute_deadline_api_applies_reserve_once(self):
        budget = deadline_budget(
            run_deadline=180.0, stage_deadline=200.0, settlement_reserve=30.0)
        self.assertEqual(180, budget.effective_deadline)
        self.assertEqual(150, budget.work_deadline)
        self.assertEqual(40, budget.timeout(100, now=110))
        # Reusing the absolute budget does not turn the reserve into 60 seconds.
        self.assertEqual(40, budget.timeout(100, now=110))
        self.assertEqual(70, budget.remaining_settlement(now=110))

    def test_active_budget_exposes_effective_and_work_deadlines(self):
        operation = self.command(deadline=180)
        with patch("modport.execution_budget.time.time", return_value=100.0), \
                patch("modport.execution_budget.time.monotonic", return_value=1000.0):
            context = self.sdk_context(
                seconds=120, deadline_at=215,
                payload={"options": {"deadline_epoch": 180}},
            )
            with execution_budget(context):
                budget = current_deadline_budget(operation)
                self.assertEqual(180, budget.effective_deadline)
                self.assertEqual(156, budget.work_deadline)
                self.assertEqual(56, remaining_timeout(operation, 100))

    def test_nested_caller_cannot_remove_or_extend_original_run_deadline(self):
        without_deadline = self.command()
        later = self.command(deadline=300)
        with patch("modport.execution_budget.time.time", return_value=100.0), \
                patch("modport.execution_budget.time.monotonic", return_value=1000.0):
            context = self.sdk_context(
                seconds=200, deadline_at=365,
                payload={"options": {"deadline_epoch": 180}},
            )
            with execution_budget(context):
                self.assertEqual(40, remaining_timeout(without_deadline, 100))
                self.assertEqual(40, remaining_timeout(later, 100))

    def test_public_execution_cutoff_ignores_renewed_lease(self):
        operation = self.command()
        # The SDK retained the cutoff from actual handler entry at 100.
        # A later budget check and renewed lease cannot grant another timeout.
        with patch("modport.execution_budget.time.time", return_value=140.0), \
                patch("modport.execution_budget.time.monotonic", return_value=1000.0):
            with execution_budget(self.sdk_context(seconds=1000, deadline_at=1100)):
                budget = current_deadline_budget(operation)
                self.assertEqual(1100, budget.effective_deadline)
                self.assertEqual(1040, budget.work_deadline)
                self.assertEqual(900, remaining_timeout(operation, 10_000))

    def test_sdk_reserve_is_inherited_once(self):
        with patch("modport.execution_budget.time.time", return_value=100.0), \
                patch("modport.execution_budget.time.monotonic", return_value=1000.0):
            context = self.sdk_context(seconds=1000, deadline_at=1100, reserve_seconds=30)
            with execution_budget(context):
                self.assertEqual(1070, current_deadline_budget(self.command()).stage_deadline)
                self.assertEqual(910, remaining_timeout(self.command(), 10_000))

    def test_sdk_clock_floor_survives_wall_clock_rollback(self):
        with patch("modport.execution_budget.time.time", return_value=100.0), \
                patch("modport.execution_budget.time.monotonic", return_value=1000.0):
            context = self.sdk_context(seconds=1000, deadline_at=1100)
            with execution_budget(context):
                with patch("modport.execution_budget.time.time", return_value=50.0), \
                        patch("modport.execution_budget.time.monotonic", return_value=1040.0):
                    self.assertEqual(900, remaining_timeout(self.command(), 10_000))

    def test_unknown_sdk_clock_refuses_entry(self):
        context = SimpleNamespace(command=SimpleNamespace(timeout_seconds=100),
                                  budget=SimpleNamespace(clock_status="unknown", observed_at=None,
                                                         unknown_reason="entry_unconfirmed"))
        with self.assertRaisesRegex(BudgetClockUnknownError, "entry_unconfirmed"):
            with execution_budget(context):
                self.fail("unknown clock admitted workload")

    def test_runtime_lease_is_independent_of_budget_source(self):
        self.assertEqual(30, SDK_LEASE_SECONDS)

class SDKReceiptBudgetTests(unittest.TestCase):
    def test_real_subprocess_times_out_under_bounded_remaining_timeout(self):
        op = SimpleNamespace(
            run_id="run", task_id="source", stage_id="source",
            command_id="run:source:1", run_dir="/tmp/modport-budget-fixture",
            payload={}, options={"deadline_epoch": time.time() + 5.0},
        )
        with self.assertRaises(subprocess.TimeoutExpired):
            subprocess.run(
                [sys.executable, "-c", "import time; time.sleep(3)"],
                check=True,
                timeout=min(0.25, _remaining_timeout(op, 0.25)),
            )

if __name__ == '__main__':
    unittest.main()
