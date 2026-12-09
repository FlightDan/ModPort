"""Flagship handoff contracts, wait/rework routing, context selection, and snapshot tests."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from dispatcher_sdk import Decision, StepContext
from dispatcher_sdk.agents.ports import RuntimeRequest
from dispatcher_sdk.core.errors import AdapterError
from dispatcher_sdk.workflows.convergence import apply_unified_decision
from dispatcher_sdk.workspace import BlobStore, GitStore

from modport.agent_runtime import StructuredRoleAdapter
from modport.build_environment import _resolve_artifact_ref, discover_package_jars
from modport.cleanup import validate_cleanup_changed_paths
from modport.desktop_driver import _result_marker
from modport.deterministic_stages import step_migration_inventory
from modport.development import _normalize_plan_tasks, step_development_integrate, step_implementation
from modport.execution_plan import _fallback_report, normalize_execution_plan, retain_inventory_issues
from modport.goal_planning import step_goal_prepare
from modport.lifecycle import read_business_progress_key_readonly
from modport.models import Budget, MigrationRequest
from modport.native_projection import read_run_snapshot_readonly
from modport.operations import MigrationOperations
from modport.prompts import role_prompt_text
from modport.sdk_workflows import open_modport_workflow_engine, role_coder
from tests.support.builders import make_run_root, make_step_context
from tests.support.handoff_contracts import DEGENERATE_HANDOFF_CASES, mutate_snapshot_payload
from tests.support.stage_fakes import Clock, registry, write_fixture_declared_artifacts


class HandoffAndWaitRecoveryTests(unittest.TestCase):
    def test_migration_plan_to_implementation_to_coder_ephemeral_git_handoff(self) -> None:
        with TemporaryDirectory() as tmp:
            root, base_sha = make_run_root(
                Path(tmp),
                run_id="r-plan-handoff",
                files={"src/main/java/Mod.java": "class Mod {}\n"},
            )
            prompt_text = role_prompt_text("migration_plan")
            self.assertIn(".modport/development-plan.json", prompt_text)
            self.assertIn(".modport/migration-plan.md", prompt_text)

            plan_ws = root / ".modport/sdk/workspaces/plan-1/workspace"
            (plan_ws / ".modport").mkdir(parents=True, exist_ok=True)
            (plan_ws / ".modport/dependency-plan.md").write_text("# Dependency Plan\nPort dep.\n", encoding="utf-8")
            (plan_ws / ".modport/migration-plan.md").write_text("# Migration Plan\nPort all behaviors.\n", encoding="utf-8")
            dev_plan_doc = {
                "schema_version": 1,
                "tasks": [
                    {
                        "id": "core",
                        "objective": "Port Mod.java",
                        "dependencies": [],
                        "owned_paths": ["src/main/java/**"],
                        "acceptance": ["Compiles cleanly"],
                    }
                ],
            }
            (plan_ws / ".modport/development-plan.json").write_text(json.dumps(dev_plan_doc), encoding="utf-8")
            adapter = StructuredRoleAdapter()
            plan_req = RuntimeRequest(
                invocation_id="inv-plan-1",
                agent="migration_plan",
                config={},
                prompt=prompt_text,
                input={},
                workspace=plan_ws,
                state_dir=root / ".modport/sdk",
                session_id=None,
                deadline=None,
            )
            plan_out = adapter._finalize_output(plan_req, "")
            self.assertEqual({"task_count": 1, "task_ids": ["core"]}, plan_out)

            impl_ctx = make_step_context(
                root,
                ticket_id="implementation",
                role="implementation",
                base_sha=base_sha,
                input_artifacts={
                    "development_plan": (json.dumps(dev_plan_doc), ".modport/in/development-plan.json"),
                    "migration_inventory": (json.dumps({"issues": [{"issue_id": "ISS-1", "summary": "Port Dimension API"}]}), ".modport/in/migration-inventory.json"),
                },
            )
            impl_out = step_implementation.fn(impl_ctx, plan=plan_out, inventory={"issue_count": 1}, env={"minecraft_version": "26.1"})
            self.assertEqual(base_sha, impl_out["development_base"])
            self.assertEqual(["core"], impl_out["unit_ids"])

            goal_ctx = make_step_context(
                root,
                ticket_id="goal_prepare[core]",
                role="goal_prepare",
                instance_key="core",
                base_sha=base_sha,
                input_artifacts={
                    "normalized_dev_plan": (
                        (impl_ctx.workspace / ".modport/out/development-plan.json").read_text(encoding="utf-8"),
                        ".modport/in/development-plan.json",
                    ),
                    "migration_plan_doc": ("# Migration Plan\n", ".modport/in/migration-plan.md"),
                    "dependency_plan_doc": ("# Dependency Plan\n", ".modport/in/dependency-plan.md"),
                    "migration_inventory": (json.dumps({"issues": []}), ".modport/in/migration-inventory.json"),
                },
            )
            goal_out = step_goal_prepare.fn(goal_ctx, impl=impl_out, plan=plan_out, deps=[], unit="core", inventory={"issue_count": 0})
            self.assertEqual("core", goal_out["task_id"])

            last_commit = None
            for att_num in (1, 2):
                coder_ws = root / f".modport/sdk/workspaces/coder-{att_num}/workspace"
                impl_ctx.git.checkout_workspace(coder_ws, base_sha)
                (coder_ws / "src/main/java/Mod.java").write_text(f"class Mod {{ int v = {att_num}; }}\n", encoding="utf-8")
                (coder_ws / ".modport/goal-reports").mkdir(parents=True, exist_ok=True)
                (coder_ws / ".modport/goal-reports/report.json").write_text(
                    json.dumps({"unit": "core", "status": "completed", "touched_files": ["src/main/java/Mod.java"]}),
                    encoding="utf-8",
                )
                coder_req = RuntimeRequest(
                    invocation_id=f"inv-coder-{att_num}",
                    agent="coder",
                    config={},
                    prompt=role_prompt_text("coder"),
                    input={"unit": "core", "goal": goal_out},
                    workspace=coder_ws,
                    state_dir=root / ".modport/sdk",
                    session_id=None,
                    deadline=None,
                )
                coder_out = adapter._finalize_output(coder_req, "")
                self.assertEqual("completed", coder_out["status"])
                _, last_commit = impl_ctx.git.harvest_and_commit(
                    coder_ws,
                    base_sha=base_sha,
                    ticket_id="coder[core]",
                    rev=att_num,
                    produces_git_commit=True,
                    declared_artifacts={},
                    blob_store=impl_ctx.blobs,
                    writable_paths=("src/main/java/**",),
                    ignored_paths=(".modport/**",),
                )
                self.assertIn("src/main/java/Mod.java", last_commit.changed_paths)

            int_ctx = make_step_context(
                root,
                ticket_id="development_integrate",
                role="development_integrate",
                base_sha=base_sha,
                input_artifacts={"development_plan": (json.dumps(dev_plan_doc), ".modport/in/development-plan.json")},
            )
            coder_snap = SimpleNamespace(data={"unit": "core", "status": "completed", "touched_files": ["src/main/java/Mod.java"]}, git_commit=last_commit)
            int_out = step_development_integrate.fn(int_ctx, impl=impl_out, coders=[coder_snap], units=["core"])
            self.assertEqual(["core"], int_out["integrated_units"])
            self.assertIn("int v = 2;", (int_ctx.workspace / "src/main/java/Mod.java").read_text(encoding="utf-8"))

    def test_native_review_rework_decision_and_converge_routing(self) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            adapter = StructuredRoleAdapter()
            req = RuntimeRequest(
                invocation_id="inv-rev-1",
                agent="code_review",
                config={},
                prompt=role_prompt_text("code_review"),
                input={},
                workspace=ws,
                state_dir=Path(tmp) / "sdk",
                session_id=None,
                deadline=None,
                metadata={
                    "decision_context": {
                        "allowed_rework_targets": [
                            {"role": "coder", "instance_key": "task-a", "selector": "coder[task-a]", "ticket_id": "root/dev/coder[task-a]"},
                            {"role": "code_cleanup", "instance_key": None, "selector": "code_cleanup", "ticket_id": "root/dev/code_cleanup"},
                        ]
                    }
                },
            )
            raw_dec = Decision.rework(role_coder["task-a"], instructions="Register block in DeferredRegister", reason="Fix missing block registration")
            out = adapter._finalize_output(req, raw_dec)
            coerced = Decision.coerce(out)
            self.assertEqual("rework", coerced.action)
            self.assertIn("Register block", str(coerced.instructions))

            with self.assertRaises(AdapterError) as cm:
                adapter._finalize_output(req, "approved in prose without submit_decision")
            self.assertEqual("missing_decision", cm.exception.code)

    def test_parked_action_required_projects_coordination_wait_while_running_does_not(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            ops = MigrationOperations(handlers=registry(), isolation_mode="thread", clock=Clock())
            run = ops.submit(
                MigrationRequest("mod", "https://example.invalid/mod.git", "1.21", "26.1", source_revision="a" * 40, budget=Budget(max_seconds=3600)),
                run_dir=root,
                run_id="r-parked-wait",
            )
            running_marker = _result_marker(run.snapshot)
            self.assertEqual(1, running_marker["exit_code"])
            self.assertNotEqual("coordination", running_marker["exit_classification"])

            engine = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                engine.store.update_run_status(
                    "r-parked-wait",
                    "parked_action_required",
                    parked_report={"reason": "final_gate_breaker_tripped"},
                )
            finally:
                engine.close()

            parked_snap = read_run_snapshot_readonly(root, "r-parked-wait")
            self.assertIn("parked:action_required", parked_snap["waits"])
            parked_marker = _result_marker(parked_snap)
            self.assertEqual(78, parked_marker["exit_code"])
            self.assertEqual("coordination", parked_marker["exit_classification"])

    def test_development_integrate_enforces_owned_paths_and_handles_empty_unit_commits(self) -> None:
        with TemporaryDirectory() as tmp:
            root, base_sha = make_run_root(
                Path(tmp),
                run_id="r-dep-integrate",
                files={"src/A.java": "class A {}\n", "maven/dep/lib.txt": "orig\n"},
            )
            tasks = [
                {"id": "port-dep", "dependencies": [], "owned_paths": ["src/**"]},
                {"id": "align-empty", "dependencies": ["port-dep"], "owned_paths": ["resources/**"]},
            ]
            impl_doc = {"development_base": base_sha, "tasks": tasks, "unit_ids": ["port-dep", "align-empty"]}

            # 1. Valid commit inside owned_paths + empty 0-change commit merge cleanly
            ctx_ok = make_step_context(
                root,
                ticket_id="development_integrate",
                role="development_integrate",
                base_sha=base_sha,
                input_artifacts={"development_plan": (json.dumps({"tasks": tasks}), ".modport/in/development-plan.json")},
            )
            c_ok = ctx_ok.git.commit_synthetic(base_sha=base_sha, files={"src/A.java": "class A { int x = 1; }\n"}, ticket_id="coder[port-dep]", rev=1)
            c_empty = SimpleNamespace(base_sha=base_sha, head_sha=base_sha, changed_paths=())
            out = step_development_integrate.fn(
                ctx_ok,
                impl=impl_doc,
                coders=[
                    SimpleNamespace(data={"unit": "port-dep", "status": "completed", "touched_files": ["src/A.java"]}, git_commit=c_ok),
                    SimpleNamespace(data={"unit": "align-empty", "status": "completed", "touched_files": []}, git_commit=c_empty),
                ],
                units=["port-dep", "align-empty"],
            )
            self.assertNotEqual(base_sha, out["merged_head_sha"])
            self.assertEqual(["src/A.java"], out["changed_paths"])

            # 2. Commit touching unowned path maven/dep/lib.txt fails owned_paths validation
            ctx_bad = make_step_context(
                root,
                ticket_id="development_integrate",
                role="development_integrate",
                rev=2,
                base_sha=base_sha,
                input_artifacts={"development_plan": (json.dumps({"tasks": tasks}), ".modport/in/development-plan.json")},
            )
            c_unowned = ctx_bad.git.commit_synthetic(base_sha=base_sha, files={"maven/dep/lib.txt": "ported-dep\n"}, ticket_id="coder[port-dep]", rev=2)
            with self.assertRaisesRegex(ValueError, "outside owned_paths"):
                step_development_integrate.fn(
                    ctx_bad,
                    impl=impl_doc,
                    coders=[
                        SimpleNamespace(data={"unit": "port-dep", "status": "completed", "touched_files": ["maven/dep/lib.txt"]}, git_commit=c_unowned),
                        SimpleNamespace(data={"unit": "align-empty", "status": "completed", "touched_files": []}, git_commit=c_empty),
                    ],
                    units=["port-dep", "align-empty"],
                )

    def test_supervisor_retry_recovers_transient_coder_fault_and_settles_cleanly(self) -> None:
        coder_revs: list[int] = []

        def flaky_coder(ctx: StepContext, *, unit: str, **_kw):
            coder_revs.append(ctx.rev)
            if len(coder_revs) == 1:
                raise RuntimeError("LLM HTTP 429: transient rate limit")
            write_fixture_declared_artifacts(ctx)
            p = ctx.workspace / "src/main/Ported.java"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("class Ported {}\n", encoding="utf-8")
            ctx.bind_session(ctx.session_id or f"sess:{unit}")
            return {"unit": unit, "status": "completed", "touched_files": ["src/main/Ported.java"]}

        def sup_retry(incident_ctx, *_a, **_kw):
            if isinstance(incident_ctx, dict) and incident_ctx.get("kind") == "periodic":
                return Decision.ok("periodic ok")
            return Decision.retry("retry transient 429")

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run").resolve()
            ops = MigrationOperations(
                handlers=registry(overrides={"coder": flaky_coder, "supervisor": sup_retry}),
                isolation_mode="thread",
            )
            done = ops.run(
                MigrationRequest(
                    "mod", "https://example.invalid/mod.git", "1.21", "26.1",
                    source_revision="a" * 40, validation_scope="compile_package",
                    budget=Budget(max_seconds=600),
                ),
                run_dir=root,
                run_id="r-sup-retry",
            )
            self.assertEqual("succeeded", done.status)
            self.assertEqual(2, len(coder_revs))

    def test_projection_resolves_decision_snapshot_and_non_consecutive_revs(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            ops = MigrationOperations(handlers=registry(), isolation_mode="thread", clock=Clock())
            run_id = "r-proj-cmd"
            ops.submit(
                MigrationRequest("mod", "https://example.invalid/mod.git", "1.21", "26.1", source_revision="a" * 40, budget=Budget(max_seconds=3600)),
                run_dir=root,
                run_id=run_id,
            )

            engine = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                cr_tid = "root/subworkflow:dev/converge:loop/code_review"
                engine.store.register_or_invalidate_ticket(
                    run_id=run_id,
                    ticket_id=cr_tid,
                    scope_path="root/subworkflow:dev",
                    role="code_review",
                    instance_key=None,
                    kind="decision",
                    reworkable=False,
                    owner_loop_key="root/subworkflow:dev/converge:loop",
                    input_digest="dig-cr-1",
                    input_lineage=[],
                    payload={},
                )
                apply_unified_decision(
                    engine.store,
                    run_id=run_id,
                    decision_key="sup:cr:v1",
                    source_kind="supervisor",
                    reviewer_ticket_id=f"supervisor:{cr_tid}",
                    decision=Decision.retry(reason="retry after 400"),
                    allowed_target_ids=[],
                    faulted_ticket_id=cr_tid,
                )
                for rev in (2, 3, 4):
                    if rev > 2:
                        engine.store.register_or_invalidate_ticket(
                            run_id=run_id,
                            ticket_id=cr_tid,
                            scope_path="root/subworkflow:dev",
                            role="code_review",
                            instance_key=None,
                            kind="decision",
                            reworkable=False,
                            owner_loop_key="root/subworkflow:dev/converge:loop",
                            input_digest=f"dig-cr-{rev}",
                            input_lineage=[],
                            payload={},
                        )
                    engine.store.settle_ticket(
                        run_id=run_id,
                        ticket_id=cr_tid,
                        rev=rev,
                        role="code_review",
                        instance_key=None,
                        input_digest=f"dig-cr-{rev}" if rev > 2 else "dig-cr-1",
                        input_lineage=[],
                        data={
                            "action": "ok" if rev == 4 else "rework",
                            "reason": "ok" if rev == 4 else "rework",
                            "data": {
                                "command_id": f"{run_id}:code_review:{rev}",
                                "status": "completed",
                            },
                        },
                        artifacts={},
                        git_commit=None,
                        session_id=None,
                        invocation_id=f"inv-cr-{rev}",
                    )
                engine.store.register_or_invalidate_ticket(
                    run_id=run_id,
                    ticket_id=cr_tid,
                    scope_path="root/subworkflow:dev",
                    role="code_review",
                    instance_key=None,
                    kind="decision",
                    reworkable=False,
                    owner_loop_key="root/subworkflow:dev/converge:loop",
                    input_digest="dig-cr-5",
                    input_lineage=[],
                    payload={},
                )
                engine.store.set_ticket_state(run_id, cr_tid, "invalidated")

                coder_tid = "root/subworkflow:dev/coder[align-manifest]"
                engine.store.register_or_invalidate_ticket(
                    run_id=run_id,
                    ticket_id=coder_tid,
                    scope_path="root/subworkflow:dev",
                    role="coder",
                    instance_key="align-manifest",
                    kind="role",
                    reworkable=True,
                    owner_loop_key=None,
                    input_digest="dig-coder-1",
                    input_lineage=[],
                    payload={},
                )
                for rev in range(1, 10):
                    apply_unified_decision(
                        engine.store,
                        run_id=run_id,
                        decision_key=f"sup:coder:v{rev}",
                        source_kind="supervisor",
                        reviewer_ticket_id=f"supervisor:{coder_tid}",
                        decision=Decision.retry(reason="retry"),
                        allowed_target_ids=[],
                        faulted_ticket_id=coder_tid,
                    )
                engine.store.settle_ticket(
                    run_id=run_id,
                    ticket_id=coder_tid,
                    rev=10,
                    role="coder",
                    instance_key="align-manifest",
                    input_digest="dig-coder-1",
                    input_lineage=[],
                    data={"command_id": f"{run_id}:coder.align-manifest:10", "status": "completed"},
                    artifacts={},
                    git_commit=None,
                    session_id=None,
                    invocation_id="inv-coder-10",
                )
                engine.store.register_or_invalidate_ticket(
                    run_id=run_id,
                    ticket_id=coder_tid,
                    scope_path="root/subworkflow:dev",
                    role="coder",
                    instance_key="align-manifest",
                    kind="role",
                    reworkable=True,
                    owner_loop_key=None,
                    input_digest="dig-coder-11",
                    input_lineage=[],
                    payload={},
                )
                engine.store.set_ticket_state(run_id, coder_tid, "parked")
            finally:
                engine.close()

            snap = read_run_snapshot_readonly(root, run_id)
            cr_atts = snap["tasks"]["code_review"]["attempts"]
            self.assertEqual(3, len(cr_atts))
            self.assertEqual(f"{run_id}:code_review:4", cr_atts[-1]["command"]["execution_id"])
            self.assertEqual("completed", cr_atts[-1]["result"]["value"]["status"])

            coder_atts = snap["tasks"]["coder.align-manifest"]["attempts"]
            self.assertEqual("blocked", coder_atts[-1]["state"])
            self.assertGreaterEqual(len(coder_atts), 2)


class RubricReferenceSelectionTests(unittest.TestCase):
    def test_artifact_resolver_reads_only_selected_reference_and_rejects_missing_ref(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "artifacts").mkdir()
            rubric = {
                "rubric_id": "selected-host-rubric",
                "rubric_version": 7,
                "requirements": ["preserve this actual host requirement"],
            }
            (root / "artifacts/rubric.json").write_text(json.dumps(rubric), encoding="utf-8")
            refs = {f"historical:{index}": {"path": f"artifacts/retired-{index}.json"} for index in range(1000)}
            refs["acceptance_rubric"] = {"path": "artifacts/rubric.json"}
            resolved_path, resolved_ref = _resolve_artifact_ref(root, refs["acceptance_rubric"], "acceptance_rubric")
            self.assertEqual(rubric, json.loads(resolved_path.read_text(encoding="utf-8")))
            self.assertEqual("artifacts/rubric.json", resolved_ref["path"])
            with self.assertRaisesRegex(ValueError, "required artifact ref is missing: acceptance_rubric"):
                _resolve_artifact_ref(root, None, "acceptance_rubric")


class OutputSnapshotTests(unittest.TestCase):
    def test_blob_store_same_basename_outputs_keep_distinct_task_relative_paths(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            blobs = BlobStore(root / "blobs")
            producer_ws = root / "producer"
            consumer_ws = root / "consumer"
            consumer_ws.mkdir()
            files = {
                ".modport/gap-research/report.json": '{"gap_findings": []}',
                ".modport/gap-research/sources/report.json": '{"source": "upstream documentation"}',
                ".modport/evidence/a/result.json": '{"test_id": "a"}',
                ".modport/evidence/b/result.json": '{"test_id": "b"}',
            }
            handles = {}
            for idx, (relative, content) in enumerate(files.items()):
                path = producer_ws / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
                handles[relative] = blobs.put_file(path, name=f"art_{idx}", source_path=relative)
            for relative, handle in handles.items():
                dest = consumer_ws / relative
                blobs.materialize(handle, dest, workspace_root=consumer_ws, read_only=True)
                self.assertEqual(files[relative], dest.read_text(encoding="utf-8"))


class HandoffContractMatrixTests(unittest.TestCase):
    def test_degenerate_case_catalog_and_mutators_cover_empty_shapes(self) -> None:
        self.assertGreaterEqual(len(DEGENERATE_HANDOFF_CASES), 8)
        self.assertEqual([], mutate_snapshot_payload("empty_list"))
        self.assertEqual({}, mutate_snapshot_payload("empty_dict"))
        self.assertIsNone(mutate_snapshot_payload("none"))
        self.assertEqual({"status": "completed", "outputs": {}, "detail": ""}, mutate_snapshot_payload("empty_outputs"))

    def test_normalize_execution_plan_defaults_null_dependencies_and_preserves_fallback_context(self) -> None:
        raw = {
            "schema_version": 1,
            "tasks": [
                {
                    "id": "t1",
                    "objective": "Fix block registry",
                    "owned_paths": ["src/main/java/ModBlocks.java"],
                    "dependencies": None,
                    "acceptance": ["Compiles cleanly"],
                }
            ],
        }
        plan = normalize_execution_plan(raw)
        self.assertEqual([], plan["tasks"][0]["dependencies"])
        report = _fallback_report({"tasks": [{"id": "t1"}]}, "Fallback summary")
        self.assertIn("Fallback summary", report)
        self.assertIn("t1", report)
        self.assertEqual("Only objective", _fallback_report([], "Only objective"))
        self.assertEqual("Only objective", _fallback_report({}, "Only objective"))

    def test_deterministic_inventory_emits_issues_for_scan_findings_gaps_and_failed_compile(self) -> None:
        with TemporaryDirectory() as raw:
            root, sha = make_run_root(Path(raw), run_id="inv-run", files={"src/A.java": "class A {}\n"})
            scan_doc = {
                "schema_version": 1,
                "scan_complete": True,
                "skills": {
                    "platform": {
                        "report": {
                            "findings": [{"rule_id": "R1", "path": "src/A.java", "line": 12, "match": "old API"}],
                            "known_gaps": [
                                {"id": "gap.network", "summary": "Custom packet format"},
                                {"id": "gap.skip", "summary": "Ignored gap", "applicable": False},
                                "plain text gap",
                            ],
                        },
                    }
                },
            }
            compile_rec = {
                "schema_version": 1,
                "candidate_commit": sha,
                "process_executed": True,
                "compile_scope": "provisional_mdk_source_compile",
                "status": "failed",
                "diagnostic_code": "javac_missing_symbol",
            }
            ctx = make_step_context(
                root,
                ticket_id="migration_inventory",
                role="migration_inventory",
                base_sha=sha,
                input_artifacts={
                    "mod_scan": (json.dumps(scan_doc), ".modport/in/mod-scan.json"),
                    "early_compile": (json.dumps(compile_rec), ".modport/in/early-compile.json"),
                    "source_manifest": (json.dumps({"declared_mod_ids": ["examplemod"]}), ".modport/in/source-manifest.json"),
                    "dependency_symbols": (json.dumps({"scope": "frozen", "artifacts": []}), ".modport/in/dependency-symbols.json"),
                },
            )
            out = step_migration_inventory.fn(
                ctx,
                early_compile={"compile_status": "failed", "diagnostic_code": "javac_missing_symbol"},
                scan={"scan_complete": True},
                codemod={},
                research={},
                project_init={},
                source={},
            )
            self.assertEqual(4, out["issue_count"])
            inv_doc = json.loads((ctx.workspace / ".modport/out/migration-inventory.json").read_text(encoding="utf-8"))
            issue_ids = [row["issue_id"] for row in inv_doc["issues"]]
            self.assertEqual(4, len(issue_ids))
            self.assertTrue(any("R1" in iid for iid in issue_ids))
            self.assertTrue(any("gap:platform:gap.network" == iid for iid in issue_ids))
            self.assertFalse(any("gap.skip" in iid for iid in issue_ids))
            self.assertIn("early_compile:javac_missing_symbol", issue_ids)

            plan = retain_inventory_issues({"tasks": [{"id": "t1", "objective": "Do work", "issue_ids": []}]}, {"migration_inventory": inv_doc})
            self.assertEqual(4, len(plan["issue_coverage"]["omitted_issue_ids"]))

    def test_implementation_normalizes_plan_units_topological_order_and_rejects_cycles(self) -> None:
        topo = _normalize_plan_tasks(
            {
                "tasks": [
                    {"id": "b", "dependencies": ["a"], "owned_paths": ["src/b/**"]},
                    {"id": "a", "dependencies": [], "owned_paths": ["src/a/**"]},
                ]
            }
        )
        self.assertEqual(["a", "b"], [row["id"] for row in topo])
        with self.assertRaisesRegex(ValueError, "cycle|dependency"):
            _normalize_plan_tasks(
                {
                    "tasks": [
                        {"id": "b", "dependencies": ["a"], "owned_paths": ["src/b/**"]},
                        {"id": "a", "dependencies": ["b"], "owned_paths": ["src/a/**"]},
                    ]
                }
            )
        with self.assertRaisesRegex(ValueError, "non-empty tasks"):
            _normalize_plan_tasks({"tasks": []})

    def test_triad_ephemeral_workspace_isolates_unit_inputs_between_parallel_coders(self) -> None:
        with TemporaryDirectory() as raw:
            base = Path(raw)
            root, sha = make_run_root(base, run_id="iso-run", files={"src/A.java": "class A {}\n"})
            ctx_u1 = make_step_context(
                root,
                ticket_id="coder[u1]",
                role="coder",
                instance_key="u1",
                base_sha=sha,
                input_artifacts={"coder_goal": (json.dumps({"task_id": "u1"}), ".modport/in/coder-goal.json")},
            )
            ctx_u2 = make_step_context(
                root,
                ticket_id="coder[u2]",
                role="coder",
                instance_key="u2",
                base_sha=sha,
                input_artifacts={"coder_goal": (json.dumps({"task_id": "u2"}), ".modport/in/coder-goal.json")},
            )
            self.assertNotEqual(ctx_u1.workspace, ctx_u2.workspace)
            self.assertEqual("u1", json.loads((ctx_u1.workspace / ".modport/in/coder-goal.json").read_text(encoding="utf-8"))["task_id"])
            self.assertEqual("u2", json.loads((ctx_u2.workspace / ".modport/in/coder-goal.json").read_text(encoding="utf-8"))["task_id"])

    def test_structured_role_adapter_supports_all_decision_actions(self) -> None:
        with TemporaryDirectory() as raw:
            ws = Path(raw) / "ws"
            ws.mkdir()
            adapter = StructuredRoleAdapter()
            for act, dec_obj in (
                ("rework", Decision.rework(role_coder["u1"], instructions="do-rework", reason="reason-rework")),
                ("retry", Decision.retry(reason="reason-retry")),
                ("wait", Decision.wait(wait_key="ext:dep", reason="reason-wait")),
                ("escalate", Decision.escalate(reason="reason-escalate")),
                ("abort", Decision.abort(reason="reason-abort")),
                ("ok", Decision.ok(reason="reason-ok")),
            ):
                req = RuntimeRequest(
                    invocation_id=f"inv-{act}",
                    agent="supervisor",
                    config={},
                    prompt=role_prompt_text("supervisor"),
                    input={},
                    workspace=ws,
                    state_dir=Path(raw) / "sdk",
                    session_id=None,
                    deadline=None,
                )
                out = adapter._finalize_output(req, dec_obj.to_dict())
                self.assertEqual(act, Decision.coerce(out).action)

    def test_discover_package_jars_subproject_and_cleanup_changed_paths_gates(self) -> None:
        with TemporaryDirectory() as raw:
            worktree = Path(raw) / "worktree"
            sub_libs = worktree / "neoforge" / "build" / "libs"
            sub_libs.mkdir(parents=True)
            (sub_libs / "examplemod-1.0-sources.jar").write_bytes(b"src")
            (sub_libs / "examplemod-1.0.jar").write_bytes(b"mod")
            jars = discover_package_jars(worktree)
            self.assertEqual(["examplemod-1.0.jar"], [p.name for p in jars])

            self.assertEqual(
                [".modport/final-cleanup.md", "src/Main.java"],
                validate_cleanup_changed_paths(["src/Main.java", ".modport/final-cleanup.md"]),
            )
            with self.assertRaisesRegex(ValueError, "undeclared .modport path"):
                validate_cleanup_changed_paths([".modport/functional-contract.json"])
            with self.assertRaisesRegex(ValueError, "protected directory"):
                validate_cleanup_changed_paths([".modport/in/locked-manifest.json"])
            with self.assertRaisesRegex(ValueError, "protected path"):
                validate_cleanup_changed_paths(["gradle/wrapper/gradle-wrapper.jar"])

    def test_workflow_store_excludes_unsettled_and_invalidated_ticket_snapshots(self) -> None:
        with TemporaryDirectory() as raw:
            root, _ = make_run_root(Path(raw), run_id="stale-ref-run")
            engine = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                engine.store.create_or_get_run("stale-ref-run", "modport_migration_workflow", {})

                def _reg(tid: str, role: str, digest_val: str, lineage: list[list[object]]):
                    return engine.store.register_or_invalidate_ticket(
                        run_id="stale-ref-run",
                        ticket_id=tid,
                        scope_path="root",
                        role=role,
                        instance_key=None,
                        kind="role",
                        reworkable=True,
                        owner_loop_key=None,
                        input_digest=digest_val,
                        input_lineage=lineage,
                        payload={},
                    )

                t_scan, _ = _reg("root/mod_scan", "mod_scan", "scan-d1", [])
                engine.store.settle_ticket(
                    run_id="stale-ref-run",
                    ticket_id="root/mod_scan",
                    rev=int(t_scan["current_rev"]),
                    role="mod_scan",
                    instance_key=None,
                    input_digest="scan-d1",
                    input_lineage=[],
                    data={"finding_count": 1},
                    artifacts={},
                    git_commit=None,
                    session_id=None,
                    invocation_id=None,
                )
                t_plan, _ = _reg("root/migration_plan", "migration_plan", "plan-d1", [["root/mod_scan", 1]])
                engine.store.settle_ticket(
                    run_id="stale-ref-run",
                    ticket_id="root/migration_plan",
                    rev=int(t_plan["current_rev"]),
                    role="migration_plan",
                    instance_key=None,
                    input_digest="plan-d1",
                    input_lineage=[("root/mod_scan", 1)],
                    data={"task_count": 1},
                    artifacts={},
                    git_commit=None,
                    session_id=None,
                    invocation_id=None,
                )
                # Re-settle mod_scan at rev 2 and invalidate migration_plan at rev 2
                t_scan2, _ = _reg("root/mod_scan", "mod_scan", "scan-d2", [])
                engine.store.settle_ticket(
                    run_id="stale-ref-run",
                    ticket_id="root/mod_scan",
                    rev=int(t_scan2["current_rev"]),
                    role="mod_scan",
                    instance_key=None,
                    input_digest="scan-d2",
                    input_lineage=[],
                    data={"finding_count": 5},
                    artifacts={},
                    git_commit=None,
                    session_id=None,
                    invocation_id=None,
                )
                _reg("root/migration_plan", "migration_plan", "plan-d2", [["root/mod_scan", 2]])
                engine.store.set_ticket_state("stale-ref-run", "root/migration_plan", "invalidated")

                fresh_scan = engine.store.get_snapshot("stale-ref-run", "root/mod_scan", rev=2)
                self.assertIsNotNone(fresh_scan)
                self.assertEqual(5, fresh_scan["data"]["finding_count"])
                self.assertIsNone(engine.store.get_snapshot("stale-ref-run", "root/migration_plan", rev=2))
                progress = read_business_progress_key_readonly(root, "stale-ref-run")
                self.assertIn(("root/mod_scan", 2), progress)
                self.assertNotIn(("root/migration_plan", 1), progress)
                self.assertNotIn(("root/migration_plan", 2), progress)
            finally:
                engine.close()


if __name__ == "__main__":
    unittest.main()
