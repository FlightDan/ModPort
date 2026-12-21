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
        self.assertTrue(set(STAGE_IDS).issubset(set(ALL_WORKFLOW_ROLES)))
        for required_role in ('source', 'environment', 'codemod_prepare', 'architect', 'compile_inventory', 'plan_lock', 'coder', 'target_integrate_build', 'target_verify', 'code_review', 'delivery', 'supervisor'):
            self.assertIn(required_role, ALL_WORKFLOW_ROLES)
        for retired_role in ('research_cleanup', 'background', 'env_prepare', 'migration_plan', 'goal_prepare', 'code_cleanup', 'final_cleanup', 'escalation_audit'):
            self.assertNotIn(retired_role, ALL_WORKFLOW_ROLES)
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
        self.assertIn('target_integrate_build', MAIN_STAGES)
        self.assertNotIn('target_integrate_build', AGENT_STAGES)
        self.assertNotIn('target_verify', AGENT_STAGES)

    def test_compile_package_scope_keeps_baseline_suite_and_defers_target_acceptance(self):
        self.assertEqual(1, WORKFLOW_VERSION)
        request = MigrationRequest('example', 'https://example.invalid/mod.git', '1.21', '26.1',
                                   validation_scope='compile_package')
        definition = compile_migration_workflow(request).to_dict()
        main = definition['main_stages']
        self.assertNotIn('final_cleanup', main)
        self.assertEqual('code_review', definition['next_stage']['target_verify'])
        self.assertEqual('delivery', definition['next_stage']['code_review'])
        self.assertEqual('compile_package', definition['validation_policy']['scope'])
        self.assertEqual(['manifest_alignment', 'target_compile', 'target_package'],
                         definition['validation_policy']['required_checks'])
        self.assertIn('neoforge_server_probe',
                      definition['validation_policy']['deferred_checks'])
        self.assertIn('target_integrate_build', main)
        self.assertIn('architect', definition['early_stages'])
        self.assertEqual(['coder'], next(row['depends_on'] for row in
                         definition['stages'] if row['stage_id'] == 'target_integrate_build'))
        self.assertEqual('unverified', definition['validation_policy']['acceptance_status'])
        self.assertEqual(('bailian/deepseek-v4-flash-0731', 'xhigh'),
                         agent_model_policy(WORKFLOW_VERSION, 'architect'))
        self.assertEqual({'model': 'bailian/deepseek-v4-flash-0731', 'reasoning_effort': 'xhigh'},
                         definition['agent_model_policy']['stage_overrides']['architect'])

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
            self.assertIn('decide', be_prompt)
            self.assertFalse((root / 'artifacts/executions').exists())

            wd_prompt = role_prompt_text('supervisor')
            self.assertIn('decide', wd_prompt)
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

        for retired in ('contract_draft', 'contract_revise', 'contract_review', 'gap_research', 'research_cleanup', 'background', 'code_cleanup', 'final_cleanup', 'escalation_audit'):
            self.assertNotIn(retired, STAGE_PROMPTS)

        self.assertEqual(set(STAGE_PROMPTS), {'architect', 'coder', 'code_review', 'environment_repair', 'probe_adapter', 'skill_diff', 'skill_review', 'supervisor'})
        self.assertEqual('strong', stage_protocol_tier('coder'))
        self.assertEqual('strong', stage_protocol_tier('architect'))
        self.assertEqual('strong', stage_protocol_tier('code_review'))
        self.assertEqual(('agent_rules',), stage_rule_keys('coder'))
        self.assertEqual(('agent_rules',), stage_rule_keys('code_review'))
        self.assertEqual(('evidence_protocol',), stage_rule_keys('skill_diff'))
        self.assertEqual(('agent_rules', 'evidence_protocol'), stage_rule_keys('architect'))

        for role_name in STAGE_PROMPTS:
            full_prompt = role_prompt_text(role_name)
            self.assertLessEqual(len(full_prompt), 12_000, f'{role_name} prompt exceeded budget')
            self.assertIn('_sdk_rework_feedback', full_prompt)
            if role_name == 'coder':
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
        for included in ("target_integrate_build", "target_verify", "code_review", "delivery"):
            self.assertIn(included, main_stages)
        stages = {row["stage_id"]: row for row in self.definition["stages"]}
        self.assertEqual(["target_integrate_build"], stages["target_verify"]["depends_on"])
        self.assertEqual(["code_review"], stages["delivery"]["depends_on"])

    def test_compile_package_execution_omits_runtime_probes_and_settles_unverified(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "cp-e2e"
            ops = MigrationOperations(handlers=registry(), isolation_mode="thread")
            done = ops.run(self.request, run_dir=root, run_id="cp-e2e-1")
            self.assertEqual("succeeded", done.status)
            tasks = set(done.snapshot["tasks"])
            self.assertIn("target_verify", tasks)
            self.assertIn("delivery", tasks)
            self.assertNotIn("final_cleanup", tasks)
            self.assertEqual("unverified", done.snapshot["tasks"]["delivery"]["attempts"][-1]["result"]["value"]["outputs"]["status"])

    def test_delivery_succeeds_without_server_or_client_probe_reports_when_hard_gates_pass(self) -> None:
        with TemporaryDirectory() as tmp:
            root, ctx = self._prepare_delivery_ctx(Path(tmp), with_valid_jar=True, align_status="passed")
            res = step_delivery.fn(
                ctx,
                source={"mod_id": "example", "target_minecraft": "26.1.2"},
                env={"minecraft_version": "26.1.2"},
                build={"status": "passed"},
                verify={"preflight_status": "passed", "alignment_status": "passed", "server_probe_status": "unverified", "client_probe_status": "unverified"},
            )
            self.assertEqual("unverified", res["status"])
            self.assertEqual("passed", res["hard_gates_status"])
            self.assertEqual("unverified", res["acceptance_status"])
            report = json.loads((root / "artifacts" / "delivery-report.json").read_text(encoding="utf-8"))
            self.assertEqual("passed", report["hard_gates_status"])
            self.assertEqual(list(PENDING_VERIFICATION_SCOPES), report["pending_verification"])
            self.assertTrue((root / "artifacts/packages/build/libs/example-1.0.jar").is_file())

    def test_delivery_fails_when_jar_missing_or_manifest_alignment_fails(self) -> None:
        ver_ok = {"preflight_status": "passed", "alignment_status": "passed", "server_probe_status": "unverified", "client_probe_status": "unverified"}
        with TemporaryDirectory() as tmp:
            _root, ctx = self._prepare_delivery_ctx(Path(tmp) / "no-jar", with_valid_jar=True, align_status="passed")
            (ctx.workspace / ".modport/in/packaged-jars.json").write_text('{"jars": []}', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "manifest_alignment_failed|No deliverable JAR|jar_missing"):
                step_delivery.fn(ctx, source={"mod_id": "example"}, env={}, build={}, verify=ver_ok)

        with TemporaryDirectory() as tmp:
            _root, ctx = self._prepare_delivery_ctx(Path(tmp) / "bad-align", with_valid_jar=True, align_status="failed")
            with self.assertRaisesRegex(RuntimeError, "manifest_alignment_failed"):
                step_delivery.fn(ctx, source={"mod_id": "example"}, env={}, build={}, verify=ver_ok)

        with TemporaryDirectory() as tmp:
            _root, ctx = self._prepare_delivery_ctx(Path(tmp) / "bad-jar", with_valid_jar=False, align_status="passed")
            with self.assertRaisesRegex(RuntimeError, "manifest_alignment_failed"):
                step_delivery.fn(ctx, source={"mod_id": "example"}, env={}, build={}, verify=ver_ok)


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
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from modport.execution_budget import (
    SDK_LEASE_SECONDS,
    apply_unlimited_budget,
    deadline_budget,
    is_unlimited_budget,
    parse_unlimited_budget_flag,
    remaining_timeout,
    unlimited_budget_from_env,
)
from modport.handlers import _remaining_timeout

class ExecutionBudgetTests(unittest.TestCase):
    def test_unlimited_budget_helpers_and_workflow_compilation(self):
        import os
        from unittest.mock import patch

        for raw, expected in (
            (None, False), (False, False), (True, True),
            ("", False), ("0", False), ("false", False), ("no", False), ("off", False),
            ("1", True), ("true", True), ("TRUE", True), ("yes", True), ("on", True),
        ):
            self.assertEqual(parse_unlimited_budget_flag(raw), expected)
        for bad in ("maybe", "2", 1, []):
            with self.assertRaises(ValueError):
                parse_unlimited_budget_flag(bad)

        with patch.dict(os.environ, {"MODPORT_UNLIMITED_BUDGET": "1"}, clear=False):
            self.assertTrue(unlimited_budget_from_env())
        with patch.dict(os.environ, {"MODPORT_UNLIMITED_BUDGET": "0"}, clear=False):
            self.assertFalse(unlimited_budget_from_env())

        base = Budget(max_seconds=3600, max_tokens=50000, max_agent_assignments=12, max_rework_rounds=9, execution_max_attempts=4)
        self.assertFalse(is_unlimited_budget(base))
        unlimited = apply_unlimited_budget(base)
        self.assertTrue(is_unlimited_budget(unlimited))
        self.assertIsNone(unlimited.max_seconds)
        self.assertIsNone(unlimited.max_tokens)
        self.assertIsNone(unlimited.max_agent_assignments)
        self.assertEqual((unlimited.max_rework_rounds, unlimited.execution_max_attempts), (9, 4))

        req = MigrationRequest("example", "https://example.invalid/mod.git", "1.21", "26.1", budget=apply_unlimited_budget(Budget()))
        definition = compile_migration_workflow(req).to_dict()
        self.assertIsNone(definition["budget"]["max_seconds"])
        self.assertIsNone(definition["budget"]["max_tokens"])
        self.assertIsNone(definition["budget"]["max_agent_assignments"])
        self.assertEqual((definition["budget"]["max_rework_rounds"], definition["budget"]["execution_max_attempts"]), (10, 3))

    def test_absolute_deadline_api_applies_reserve_once_and_bounds_remaining_timeout(self):
        budget = deadline_budget(
            run_deadline=180.0, stage_deadline=200.0, settlement_reserve=30.0)
        self.assertEqual(180, budget.effective_deadline)
        self.assertEqual(150, budget.work_deadline)
        self.assertEqual(40, budget.timeout(100, now=110))
        self.assertEqual(70, budget.remaining_settlement(now=110))
        self.assertEqual(30, SDK_LEASE_SECONDS)
        op = SimpleNamespace(payload={}, options={"deadline_epoch": time.time() + 15.0})
        self.assertLessEqual(remaining_timeout(op, 100.0), 15.0)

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
