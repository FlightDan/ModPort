"""Development GitStore integration, ephemeral cleanup contracts, converge circuit breakers, and producer evidence tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dispatcher_sdk import Decision, StepContext
from dispatcher_sdk.agents.ports import RuntimeRequest
from dispatcher_sdk.core.errors import AdapterError
from dispatcher_sdk.workflows import DirtyWorkspaceError, GitMergeConflictError

from modport import Budget, MigrationOperations, MigrationRequest
from modport.agent_runtime import StructuredRoleAdapter
from modport.development import integrate_coder_units, step_plan_lock
from modport.goal_planning import build_unit_goal_doc
from modport.producer_evidence import (
    MAX_EVIDENCE_BYTES,
    list_settled_producers_readonly,
    producer_hints,
    producer_registry,
    retrieve,
)
from modport.prompts import role_prompt_text
from modport.sdk_workflows import open_modport_workflow_engine, role_coder
from modport.shared_gradle import _SHARED_INIT
from tests.support.builders import make_run_root, make_step_context
from tests.support.stage_fakes import registry, write_fixture_declared_artifacts


class DevelopmentIntegrationMergeTests(unittest.TestCase):
    def test_git_store_ephemeral_checkout_and_three_way_merge_preserves_disjoint_units(self) -> None:
        with TemporaryDirectory() as tmp:
            root, base_sha = make_run_root(
                Path(tmp),
                run_id="r-int-merge",
                files={
                    "src/blocks/BlockMod.java": "class BlockMod { int v = 0; }\n",
                    "src/items/ItemMod.java": "class ItemMod { int v = 0; }\n",
                    "src/Removed.java": "class Removed {}\n",
                },
            )
            tasks = [
                {"id": "blocks", "dependencies": [], "owned_paths": ["src/blocks/**", "src/Removed.java"]},
                {"id": "items", "dependencies": [], "owned_paths": ["src/items/**"]},
            ]
            ctx = make_step_context(
                root,
                ticket_id="target_integrate_build",
                role="target_integrate_build",
                base_sha=base_sha,
                input_artifacts={"development_plan": (json.dumps({"tasks": tasks}), ".modport/in/development-plan.json")},
            )
            ws_blocks = root / ".modport/sdk/workspaces/blocks/workspace"
            ctx.git.checkout_workspace(ws_blocks, base_sha)
            (ws_blocks / "src/blocks/BlockMod.java").write_text("class BlockMod { int v = 1; }\n", encoding="utf-8")
            (ws_blocks / "src/Removed.java").unlink()
            _, c_blocks = ctx.git.harvest_and_commit(
                ws_blocks,
                base_sha=base_sha,
                ticket_id="coder[blocks]",
                rev=1,
                produces_git_commit=True,
                declared_artifacts={},
                blob_store=ctx.blobs,
                writable_paths=("src/blocks/**", "src/Removed.java"),
            )

            ws_items = root / ".modport/sdk/workspaces/items/workspace"
            ctx.git.checkout_workspace(ws_items, base_sha)
            (ws_items / "src/items/ItemMod.java").write_text("class ItemMod { int v = 2; }\n", encoding="utf-8")
            _, c_items = ctx.git.harvest_and_commit(
                ws_items,
                base_sha=base_sha,
                ticket_id="coder[items]",
                rev=1,
                produces_git_commit=True,
                declared_artifacts={},
                blob_store=ctx.blobs,
                writable_paths=("src/items/**",),
            )

            out = integrate_coder_units(
                ctx,
                impl={"development_base": base_sha, "tasks": tasks, "unit_ids": ["blocks", "items"]},
                coders=[
                    SimpleNamespace(data={"unit": "blocks", "status": "completed", "touched_files": list(c_blocks.changed_paths)}, git_commit=c_blocks),
                    SimpleNamespace(data={"unit": "items", "status": "completed", "touched_files": list(c_items.changed_paths)}, git_commit=c_items),
                ],
                units=["blocks", "items"],
            )
            self.assertNotEqual(base_sha, out["merged_head_sha"])
            self.assertEqual(["blocks", "items"], out["integrated_units"])
            self.assertIn("int v = 1;", (ctx.workspace / "src/blocks/BlockMod.java").read_text(encoding="utf-8"))
            self.assertIn("int v = 2;", (ctx.workspace / "src/items/ItemMod.java").read_text(encoding="utf-8"))
            self.assertFalse((ctx.workspace / "src/Removed.java").exists())
            rep = json.loads((ctx.workspace / ".modport/out/integration-report.json").read_text(encoding="utf-8"))
            self.assertEqual(out["merged_head_sha"], rep["merged_head_sha"])

    def test_pinned_base_commit_checkout_is_isolated_from_later_commits(self) -> None:
        with TemporaryDirectory() as tmp:
            root, base_sha = make_run_root(Path(tmp), run_id="r-pinned", files={"src/Main.java": "original\n"})
            ctx = make_step_context(root, ticket_id="probe", role="coder", base_sha=base_sha)
            later = ctx.git.commit_synthetic(
                base_sha=base_sha,
                files={"src/Main.java": "later\n", "src/Later.java": "added\n"},
                ticket_id="later",
                rev=1,
            )
            self.assertNotEqual(base_sha, later.head_sha)
            pinned_ws = root / ".modport/sdk/workspaces/pinned/workspace"
            ctx.git.checkout_workspace(pinned_ws, base_sha)
            self.assertEqual("original\n", (pinned_ws / "src/Main.java").read_text(encoding="utf-8"))
            self.assertFalse((pinned_ws / "src/Later.java").exists())

    def test_merge_conflict_raises_git_merge_conflict_error_without_corrupting_base(self) -> None:
        with TemporaryDirectory() as tmp:
            root, base_sha = make_run_root(Path(tmp), run_id="r-conflict", files={"src/Main.java": "line0\n"})
            ctx = make_step_context(root, ticket_id="target_integrate_build", role="target_integrate_build", base_sha=base_sha)
            c1 = ctx.git.commit_synthetic(base_sha=base_sha, files={"src/Main.java": "unit1\n"}, ticket_id="u1", rev=1)
            c2 = ctx.git.commit_synthetic(base_sha=base_sha, files={"src/Main.java": "unit2\n"}, ticket_id="u2", rev=1)
            with self.assertRaises(GitMergeConflictError):
                ctx.git.merge_commits(base_sha, [c1.head_sha, c2.head_sha])
            clean_ws = root / ".modport/sdk/workspaces/check-base/workspace"
            ctx.git.checkout_workspace(clean_ws, base_sha)
            self.assertEqual("line0\n", (clean_ws / "src/Main.java").read_text(encoding="utf-8"))

    def test_large_mod_500_paths_bound_handles_while_preserving_complete_cas_artifacts(self) -> None:
        with TemporaryDirectory() as tmp:
            root, base_sha = make_run_root(Path(tmp), run_id="r-large-500", files={"README.md": "ok\n"})
            owned = [f"src/main/java/pkg/File_{i:03d}.java" for i in range(500)]
            raw_plan = {"tasks": [{"id": "bulk", "dependencies": [], "owned_paths": owned}]}

            impl_ctx = make_step_context(
                root,
                ticket_id="plan_lock",
                role="plan_lock",
                base_sha=base_sha,
                input_artifacts={
                    "development_plan": (json.dumps(raw_plan), ".modport/in/development-plan.json"),
                },
            )
            impl_out = step_plan_lock.fn(
                impl_ctx,
                plan={"task_count": 1, "task_ids": ["bulk"]},
                inventory={"issue_count": 0},
                env={"minecraft_version": "26.3"},
            )
            self.assertLess(len(json.dumps(impl_out, ensure_ascii=False).encode("utf-8")), 8192)
            self.assertEqual(500, impl_out["tasks"][0]["owned_path_count"])
            self.assertTrue(impl_out["tasks"][0]["owned_paths_truncated"])
            norm_plan_text = (impl_ctx.workspace / ".modport/out/development-plan.json").read_text(encoding="utf-8")
            norm_plan_doc = json.loads(norm_plan_text)
            self.assertEqual(500, len(norm_plan_doc["tasks"][0]["owned_paths"]))
            self.assertEqual(500, len(norm_plan_doc["unit_goals"]["bulk"]["owned_paths"]))

            goal_doc = build_unit_goal_doc(
                impl_ctx.workspace,
                plan_doc=norm_plan_doc,
                unit="bulk",
                inv_doc={"issue_count": 0},
            )
            self.assertEqual(500, len(goal_doc["owned_paths"]))

            coder_ws = Path(tmp) / "coder-bulk-ws"
            (coder_ws / ".modport/in").mkdir(parents=True, exist_ok=True)
            (coder_ws / ".modport/goal-reports").mkdir(parents=True, exist_ok=True)
            (coder_ws / ".modport/in/development-plan.json").write_text(norm_plan_text, encoding="utf-8")
            (coder_ws / ".modport/goal-reports/report.json").write_text(
                json.dumps({"unit": "bulk", "status": "completed", "touched_files": owned}),
                encoding="utf-8",
            )
            adapter = StructuredRoleAdapter()
            req = RuntimeRequest(
                invocation_id="inv-bulk-1",
                agent="coder",
                config={},
                prompt=role_prompt_text("coder"),
                input={"unit": "bulk"},
                workspace=coder_ws,
                state_dir=root / ".modport/sdk",
                session_id=None,
                deadline=None,
                metadata={},
            )
            coder_out = adapter._finalize_output(req, "")
            self.assertLess(len(json.dumps(coder_out, ensure_ascii=False).encode("utf-8")), 8192)
            self.assertEqual(500, coder_out["touched_file_count"])
            self.assertTrue(coder_out["touched_files_truncated"])

            (coder_ws / ".modport/goal-reports/report.json").write_text(
                json.dumps({"unit": "bulk", "status": "completed", "touched_files": ["src/main/java/other/Rogue.java"]}),
                encoding="utf-8",
            )
            with self.assertRaises(AdapterError) as bad_err:
                adapter._finalize_output(req, "")
            self.assertEqual("owned_paths_violation", bad_err.exception.code)

            int_ctx = make_step_context(
                root,
                ticket_id="target_integrate_build",
                role="target_integrate_build",
                base_sha=base_sha,
                input_artifacts={"normalized_dev_plan": (norm_plan_text, ".modport/in/development-plan.json")},
            )
            c_bulk = int_ctx.git.commit_synthetic(
                base_sha=base_sha,
                files={path: f"class C{idx} {{}}\n" for idx, path in enumerate(owned)},
                ticket_id="coder[bulk]",
                rev=1,
            )
            int_out = integrate_coder_units(
                int_ctx,
                impl=impl_out,
                coders=[SimpleNamespace(data=coder_out, git_commit=c_bulk)],
                units=["bulk"],
            )
            self.assertLess(len(json.dumps(int_out, ensure_ascii=False).encode("utf-8")), 8192)
            self.assertEqual(500, int_out["changed_path_count"])
            self.assertTrue(int_out["changed_paths_truncated"])
            report_doc = json.loads((int_ctx.workspace / ".modport/out/integration-report.json").read_text(encoding="utf-8"))
            self.assertEqual(500, len(report_doc["changed_paths"]))

    def test_dependent_coder_rework_preserves_downstream_files_and_rogue_conflict_caught_as_owned_paths_violation(self) -> None:
        def real_dev_handlers(**overrides):
            h = registry(overrides=overrides)
            for real_step in ("plan_lock", "target_integrate_build"):
                h.pop(real_step, None)
            return h

        def fake_exec_build(ctx: StepContext, **_kw):
            write_fixture_declared_artifacts(ctx)
            return {"status": "passed", "primary_jar_rel": "build/libs/demo.jar", "jar_count": 1, "alignment_status": "passed"}

        with TemporaryDirectory() as tmp:
            root_b = Path(tmp) / "run-dep-rework"

            def dep_plan(ctx: StepContext, **_kw):
                ws = ctx.workspace
                (ws / ".modport").mkdir(parents=True, exist_ok=True)
                (ws / ".modport/dependency-plan.md").write_text("# deps\n", encoding="utf-8")
                (ws / ".modport/migration-plan.md").write_text("# plan\n", encoding="utf-8")
                (ws / ".modport/development-plan.json").write_text(
                    json.dumps({
                        "tasks": [
                            {"id": "u_core", "dependencies": [], "owned_paths": ["src/core/**"]},
                            {"id": "u_feat", "dependencies": ["u_core"], "owned_paths": ["src/feat/**"]},
                        ]
                    }),
                    encoding="utf-8",
                )
                return {"task_count": 2, "task_ids": ["u_core", "u_feat"]}

            feat_obs: list[tuple[int, bool, str]] = []

            def dep_coder(ctx: StepContext, *, unit: str, **_kw):
                ws = ctx.workspace
                (ws / ".modport/goal-reports").mkdir(parents=True, exist_ok=True)
                if unit == "u_core":
                    (ws / "src/core").mkdir(parents=True, exist_ok=True)
                    (ws / "src/core/Core.java").write_text(f"class Core {{ int v = {ctx.rev}; }}\n", encoding="utf-8")
                    (ws / ".modport/goal-reports/report.json").write_text('{"touched_files":["src/core/Core.java"]}', encoding="utf-8")
                    return {"unit": unit, "status": "completed", "touched_files": ["src/core/Core.java"]}
                has_feat = (ws / "src/feat/Feat.java").is_file()
                core_txt = (ws / "src/core/Core.java").read_text(encoding="utf-8").strip()
                feat_obs.append((ctx.rev, has_feat, core_txt))
                if ctx.rev == 1:
                    (ws / "src/feat").mkdir(parents=True, exist_ok=True)
                    (ws / "src/feat/Feat.java").write_text("class Feat {}\n", encoding="utf-8")
                (ws / ".modport/goal-reports/report.json").write_text('{"touched_files":["src/feat/Feat.java"]}', encoding="utf-8")
                return {"unit": unit, "status": "completed", "touched_files": ["src/feat/Feat.java"]}

            rev_rounds = [0]

            def review_rework_core(ctx: StepContext, **_kw):
                rev_rounds[0] += 1
                self.assertTrue((ctx.workspace / "src/feat/Feat.java").is_file())
                if rev_rounds[0] == 1:
                    allowed = list((ctx.decision_context or {}).get("allowed_rework_targets") or ())
                    target = next(t["ticket_id"] for t in allowed if t.get("instance_key") == "u_core")
                    return Decision.rework(target, instructions="update Core to v2")
                self.assertIn("int v = 2;", (ctx.workspace / "src/core/Core.java").read_text(encoding="utf-8"))
                return Decision.ok("converged")

            ops_b = MigrationOperations(
                handlers=real_dev_handlers(**{"architect[plan_author]": dep_plan, "coder": dep_coder, "code_review": review_rework_core}),
                isolation_mode="thread",
            )
            req = MigrationRequest("demo", "https://example.invalid/mod.git", "1.20.1", "1.21.1", source_revision="a" * 40, validation_scope="compile_package")
            with patch("modport.handlers.execute_target_build", side_effect=fake_exec_build):
                done_b = ops_b.run(req, run_dir=root_b, run_id="dep-rework-1")
            self.assertEqual("succeeded", done_b.status)
            self.assertEqual([(1, False, "class Core { int v = 1; }"), (2, True, "class Core { int v = 2; }")], feat_obs)

            # Conflicting unowned edits must be caught by owned_paths gate BEFORE merge_commits!
            root_a = Path(tmp) / "run-rogue"
            sup_incidents: list[dict] = []

            def par_plan(ctx: StepContext, **_kw):
                ws = ctx.workspace
                (ws / ".modport").mkdir(parents=True, exist_ok=True)
                (ws / ".modport/dependency-plan.md").write_text("# deps\n", encoding="utf-8")
                (ws / ".modport/migration-plan.md").write_text("# plan\n", encoding="utf-8")
                (ws / ".modport/development-plan.json").write_text(
                    json.dumps({"tasks": [{"id": "u_a", "dependencies": [], "owned_paths": ["src/a/**"]}, {"id": "u_b", "dependencies": [], "owned_paths": ["src/b/**"]}]}),
                    encoding="utf-8",
                )
                return {"task_count": 2, "task_ids": ["u_a", "u_b"]}

            def rogue_coder(ctx: StepContext, *, unit: str, **_kw):
                (ctx.workspace / "build.gradle").write_text(f"// unowned edit by {unit}\n", encoding="utf-8")
                (ctx.workspace / ".modport/goal-reports").mkdir(parents=True, exist_ok=True)
                (ctx.workspace / ".modport/goal-reports/report.json").write_text('{"touched_files":[]}', encoding="utf-8")
                return {"unit": unit, "status": "completed", "touched_files": []}

            def abort_sup(inc, *_a, **_kw):
                d = inc if isinstance(inc, dict) else (getattr(inc, "decision_context", None) or {})
                if d.get("kind") == "periodic":
                    return Decision.ok("ok")
                sup_incidents.append(d)
                return Decision.abort("owned_paths violated")

            ops_a = MigrationOperations(
                handlers=real_dev_handlers(**{"architect[plan_author]": par_plan, "coder": rogue_coder, "supervisor": abort_sup}),
                isolation_mode="thread",
            )
            with patch("modport.handlers.execute_target_build", side_effect=fake_exec_build):
                done_a = ops_a.run(
                    MigrationRequest("demo", "https://example.invalid/mod.git", "1.20.1", "1.21.1", source_revision="a" * 40, validation_scope="compile_package", budget=Budget(execution_max_attempts=1)),
                    run_dir=root_a,
                    run_id="rogue-1",
                )
            self.assertEqual("failed", done_a.status)
            self.assertIn("modified paths outside owned_paths", json.dumps(done_a.snapshot.get("error")) + json.dumps(sup_incidents))


class CleanupEphemeralContractTests(unittest.TestCase):
    def test_structured_role_adapter_cleanup_roles_extract_summaries_and_harvest_cleanly(self) -> None:
        with TemporaryDirectory() as tmp:
            root, base_sha = make_run_root(Path(tmp), run_id="r-cleanup", files={"src/Example.java": "class Example {}\n"})
            ctx = make_step_context(root, ticket_id="coder[__integrate__]", role="coder", instance_key="__integrate__", base_sha=base_sha)
            ws = ctx.workspace
            (ws / "src/Example.java").write_text("class Example {} // cleaned\n", encoding="utf-8")
            (ws / ".modport/goal-reports").mkdir(parents=True, exist_ok=True)
            (ws / ".modport/goal-reports/report.json").write_text(
                json.dumps({"unit": "__integrate__", "status": "completed", "touched_files": ["src/Example.java"], "summary": "Removed dead imports"}),
                encoding="utf-8",
            )

            adapter = StructuredRoleAdapter()
            req = RuntimeRequest(
                invocation_id="inv-cc-1",
                agent="coder",
                config={},
                prompt=role_prompt_text("coder"),
                input={"unit": "__integrate__"},
                workspace=ws,
                state_dir=root / ".modport/sdk",
                session_id=None,
                deadline=None,
            )
            out = adapter._finalize_output(req, '{"unit": "__integrate__", "status": "completed", "touched_files": ["src/Example.java"]}')
            self.assertEqual({"unit": "__integrate__", "status": "completed", "touched_files": ["src/Example.java"]}, out)
            _, commit = ctx.git.harvest_and_commit(
                ws,
                base_sha=base_sha,
                ticket_id="coder[__integrate__]",
                rev=1,
                produces_git_commit=True,
                declared_artifacts={},
                blob_store=ctx.blobs,
                ignored_paths=(".modport/**",),
            )
            self.assertEqual(("src/Example.java",), commit.changed_paths)

            # Dirty workspace touching unpermitted path when writable_paths=() raises DirtyWorkspaceError
            ro_ws = root / ".modport/sdk/workspaces/ro-check/workspace"
            ctx.git.checkout_workspace(ro_ws, base_sha)
            (ro_ws / "src/Example.java").write_text("illegal edit\n", encoding="utf-8")
            with self.assertRaises(DirtyWorkspaceError):
                ctx.git.harvest_and_commit(
                    ro_ws,
                    base_sha=base_sha,
                    ticket_id="code_review",
                    rev=1,
                    produces_git_commit=False,
                    declared_artifacts={},
                    blob_store=ctx.blobs,
                    writable_paths=(),
                )


class FinalGateBreakerTests(unittest.TestCase):
    def test_converge_loop_max_stagnant_rounds_parks_run_action_required_after_three_identical_reworks(self) -> None:
        review_calls = {"count": 0}

        def stagnant_coder(ctx: StepContext, *, unit: str, **_kw):
            write_fixture_declared_artifacts(ctx)
            # No actual progress across rework rounds -> identical candidate git digest!
            ctx.bind_session(ctx.session_id or f"sess:{unit}")
            return {"unit": unit, "status": "completed", "touched_files": []}

        def insistent_reviewer(ctx: StepContext, **_kw):
            ctx.bind_session(ctx.session_id or "sess:review")
            review_calls["count"] += 1
            return Decision.rework(role_coder["unit_core"], instructions="still failing gate", reason="stagnant_failure")

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "stagnant-run").resolve()
            ops = MigrationOperations(
                handlers=registry(overrides={"coder": stagnant_coder, "code_review": insistent_reviewer}),
                isolation_mode="thread",
            )
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.21", "26.1",
                source_revision="a" * 40, validation_scope="compile_package",
                budget=Budget(max_seconds=600, max_rework_rounds=10),
            )
            parked = ops.run(req, run_dir=root, run_id="fg-stagnant-1")
            self.assertEqual("waiting", parked.status)
            self.assertIn("parked:action_required", parked.snapshot["waits"])
            self.assertEqual(3, review_calls["count"])

    def test_net_code_progress_resets_stagnant_digest_and_converges_cleanly(self) -> None:
        attempt = {"n": 0}

        def progressing_coder(ctx: StepContext, *, unit: str, **_kw):
            attempt["n"] += 1
            write_fixture_declared_artifacts(ctx)
            target = ctx.workspace / "src/main/Progress.java"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"class Progress {{ int step = {attempt['n']}; }}\n", encoding="utf-8")
            ctx.bind_session(ctx.session_id or f"sess:{unit}")
            return {"unit": unit, "status": "completed", "touched_files": ["src/main/Progress.java"]}

        def four_round_reviewer(ctx: StepContext, **_kw):
            ctx.bind_session(ctx.session_id or "sess:review")
            if attempt["n"] < 4:
                return Decision.rework(
                    role_coder["unit_core"],
                    instructions=f"advance to step {attempt['n'] + 1}",
                    progress_metric=float(4 - attempt["n"]),
                )
            return Decision.ok("all assertions verified")

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "progress-run").resolve()
            ops = MigrationOperations(
                handlers=registry(overrides={"coder": progressing_coder, "code_review": four_round_reviewer}),
                isolation_mode="thread",
            )
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.21", "26.1",
                source_revision="a" * 40, validation_scope="compile_package",
                budget=Budget(max_seconds=600, max_rework_rounds=10),
            )
            done = ops.run(req, run_dir=root, run_id="fg-progress-1")
            self.assertEqual("succeeded", done.status)
            self.assertEqual(4, attempt["n"])

    def test_max_rounds_per_target_trips_circuit_breaker_and_reopen_run_resets_loop_state(self) -> None:
        attempt = {"n": 0}
        approve_after_reopen = {"enabled": False}

        def progressing_coder(ctx: StepContext, *, unit: str, **_kw):
            attempt["n"] += 1
            write_fixture_declared_artifacts(ctx)
            target = ctx.workspace / "src/main/TargetCap.java"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"class TargetCap {{ int step = {attempt['n']}; }}\n", encoding="utf-8")
            ctx.bind_session(ctx.session_id or f"sess:{unit}")
            return {"unit": unit, "status": "completed", "touched_files": ["src/main/TargetCap.java"]}

        def capped_reviewer(ctx: StepContext, **_kw):
            ctx.bind_session(ctx.session_id or "sess:review")
            if approve_after_reopen["enabled"]:
                return Decision.ok("approved after operator reopen")
            if attempt["n"] == 1:
                return Decision.rework(role_coder["unit_core"], instructions="keep reworking same target", progress_metric=0.9)
            return Decision.rework(role_coder["unit_core"], instructions="keep reworking same target")

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "cap-run").resolve()
            ops = MigrationOperations(
                handlers=registry(overrides={"coder": progressing_coder, "code_review": capped_reviewer}),
                isolation_mode="thread",
            )
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.21", "26.1",
                source_revision="a" * 40, validation_scope="compile_package",
                budget=Budget(max_seconds=600, max_rework_rounds=10),
            )
            parked = ops.run(req, run_dir=root, run_id="fg-cap-1")
            self.assertEqual("waiting", parked.status)
            self.assertIn("parked:action_required", parked.snapshot["waits"])

            # Reopen clears target_rework_counts_json, best_metric_json, and unapplied trip decisions cleanly.
            approve_after_reopen["enabled"] = True
            ops.reopen(root, "fg-cap-1", reason="operator unblocked target")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                loop_after_reopen = eng.store.get_or_create_loop("fg-cap-1", "root/converge:development_convergence")
                self.assertEqual("active", loop_after_reopen["state"])
                self.assertEqual(0, loop_after_reopen["stagnant_rounds"])
                self.assertIsNone(loop_after_reopen["best_metric"])
                self.assertEqual({}, loop_after_reopen["target_rework_counts"])
            finally:
                eng.close()
            resumed = ops.resume(root, "fg-cap-1")
            self.assertEqual("succeeded", resumed.status)

    def test_code_review_reworks_without_explicit_metric_reset_stagnation_on_real_edits_and_trip_on_revert_loop(self) -> None:
        from modport.sdk_workflows import build_supervised_workflow

        # Part A: Standard migration with 3 consecutive code_review reworks (progress_metric=None)
        # completes on round 4 instead of falsely tripping max_stagnant_rounds=3 when code changes each round.
        attempt_a = {"n": 0}

        def multi_round_coder(ctx: StepContext, *, unit: str, **_kw):
            attempt_a["n"] += 1
            write_fixture_declared_artifacts(ctx)
            target = ctx.workspace / "src/main/Feature.java"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"class Feature {{ int step = {attempt_a['n']}; }}\n", encoding="utf-8")
            ctx.bind_session(ctx.session_id or f"sess:{unit}")
            return {"unit": unit, "status": "completed", "touched_files": ["src/main/Feature.java"]}

        def four_round_no_metric_reviewer(ctx: StepContext, **_kw):
            ctx.bind_session(ctx.session_id or "sess:review")
            if attempt_a["n"] < 4:
                return Decision.rework(role_coder["unit_core"], instructions=f"fix issue {attempt_a['n']}")
            return Decision.ok("all fixed after 4 rounds")

        with TemporaryDirectory() as tmp:
            root_a = (Path(tmp) / "real-progress-run").resolve()
            ops_a = MigrationOperations(
                handlers=registry(overrides={"coder": multi_round_coder, "code_review": four_round_no_metric_reviewer}),
                isolation_mode="thread",
            )
            req_a = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.21", "26.1",
                source_revision="a" * 40, validation_scope="compile_package",
                budget=Budget(max_seconds=600, max_rework_rounds=10),
            )
            done_a = ops_a.run(req_a, run_dir=root_a, run_id="fg-real-prog-1")
            self.assertEqual("succeeded", done_a.status)
            self.assertEqual(4, attempt_a["n"])

            # Part B: Revert/oscillation (v1 -> v2 -> v1 -> v2 -> v1) in handoff_candidate mode
            # must be caught by historical commit comparison and trip max_stagnant_rounds=3.
            attempt_b = {"n": 0}

            def oscillating_integrate_coder(ctx: StepContext, *, unit: str, **_kw):
                attempt_b["n"] += 1
                write_fixture_declared_artifacts(ctx)
                state_val = 1 if (attempt_b["n"] % 2 == 1) else 2
                target = ctx.workspace / "src/main/Oscillate.java"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(f"class Oscillate {{ int v = {state_val}; }}\n", encoding="utf-8")
                ctx.bind_session(ctx.session_id or f"sess:{unit}")
                return {"unit": unit, "status": "completed", "touched_files": ["src/main/Oscillate.java"]}

            def insistent_no_metric_reviewer(ctx: StepContext, **_kw):
                ctx.bind_session(ctx.session_id or "sess:review")
                return Decision.rework(role_coder["__integrate__"], instructions="still oscillating")

            root_b = (Path(tmp) / "oscillate-run").resolve()
            (root_b / "artifacts").mkdir(parents=True)
            eng_b = open_modport_workflow_engine(
                root_b,
                handlers=registry(
                    overrides={
                        "coder[__integrate__]": oscillating_integrate_coder,
                        "code_review": insistent_no_metric_reviewer,
                    }
                ),
                enable_dbos=False,
            )
            try:
                parked_b = eng_b.run(
                    build_supervised_workflow(),
                    {
                        "run_id": "fg-osc-1",
                        "workflow_mode": "migration",
                        "validation_scope": "compile_package",
                        "handoff_candidate": True,
                        "max_rework_rounds": 10,
                    },
                    run_id="fg-osc-1",
                    raise_on_park=False,
                )
                self.assertEqual("parked_action_required", parked_b.status)
                loop_b = eng_b.store.get_or_create_loop("fg-osc-1", "root/converge:development_convergence")
                self.assertEqual("tripped", loop_b["state"])
                self.assertEqual(3, loop_b["stagnant_rounds"])
                self.assertIn("max_stagnant_rounds=3", str(loop_b.get("tripped_reason") or ""))
            finally:
                eng_b.close()

    def test_handoff_candidate_reopen_resets_fault_and_review_counters_without_a_loop_limit(self) -> None:
        from modport.sdk_workflows import build_supervised_workflow

        # The handoff has one integration coder. A verify fault and review reworks use separate budgets.
        coder_attempts = {"n": 0}
        verify_attempts = {"n": 0}
        review_attempts = {"n": 0}
        approve_on_review = {"n": 99}

        def progressing_integrate_coder(ctx: StepContext, *, unit: str, **_kw):
            coder_attempts["n"] += 1
            write_fixture_declared_artifacts(ctx)
            target = ctx.workspace / "src/main/HandoffFeature.java"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"class HandoffFeature {{ int rev = {coder_attempts['n']}; }}\n", encoding="utf-8")
            ctx.bind_session(ctx.session_id or f"sess:{unit}")
            return {"unit": unit, "status": "completed", "touched_files": ["src/main/HandoffFeature.java"]}

        def flaky_verify(ctx: StepContext, **_kw):
            verify_attempts["n"] += 1
            write_fixture_declared_artifacts(ctx)
            if verify_attempts["n"] == 2:
                raise RuntimeError("transient probe failure after review rework 1")
            return {
                "preflight_status": "passed",
                "alignment_status": "passed",
                "server_probe_status": "passed",
                "client_probe_status": "passed",
            }

        def supervisor_fix(inc):
            if inc.get("kind") == "periodic":
                return Decision.ok("periodic supervision ok")
            return Decision.rework(role_coder["__integrate__"], instructions="repair transient verify fault")

        def handoff_reviewer(ctx: StepContext, **_kw):
            review_attempts["n"] += 1
            ctx.bind_session(ctx.session_id or "sess:review")
            if review_attempts["n"] < approve_on_review["n"]:
                return Decision.rework(role_coder["__integrate__"], instructions=f"review polish {review_attempts['n']}")
            return Decision.ok("all handoff checks passed")

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "handoff-headroom-run").resolve()
            (root / "artifacts").mkdir(parents=True)
            handlers_map = registry(
                overrides={
                    "coder[__integrate__]": progressing_integrate_coder,
                    "target_verify": flaky_verify,
                    "code_review": handoff_reviewer,
                    "supervisor": supervisor_fix,
                }
            )
            eng = open_modport_workflow_engine(root, handlers=handlers_map, enable_dbos=False)
            try:
                req_env = {
                    "run_id": "fg-handoff-headroom",
                    "workflow_mode": "migration",
                    "validation_scope": "compile_package",
                    "handoff_candidate": True,
                    "max_rework_rounds": 2,
                }
                parked = eng.run(build_supervised_workflow(), req_env, run_id="fg-handoff-headroom", raise_on_park=False)
                self.assertEqual("parked_action_required", parked.status)
                loop_parked = eng.store.get_or_create_loop("fg-handoff-headroom", "root/converge:development_convergence")
                self.assertEqual("tripped", loop_parked["state"])
                self.assertIn("max_rounds=3", str(loop_parked.get("tripped_reason") or ""))
                # 1 verify fault rework is metered separately in dev_verify_faults and must not inflate review counters.
                self.assertEqual(
                    {"root/converge:development_convergence/coder[__integrate__]": 2},
                    loop_parked["target_rework_counts"],
                )
                self.assertEqual((True, 1), eng.store.get_effect("fg-handoff-headroom", "__state__:e0:root:dev_verify_faults"))
                self.assertEqual((True, 3), eng.store.get_effect("fg-handoff-headroom", "__state__:e0:root:dev_review_reworks"))
                self.assertEqual((True, 0), eng.store.get_effect("fg-handoff-headroom", "__state__:e0:root:dev_stagnant_reviews"))

                approve_on_review["n"] = 4
                eng.reopen_run("fg-handoff-headroom", reason="continue past initial max_rework_rounds with fresh epoch")
                resumed_epoch = eng.store.get_reopen_epoch("fg-handoff-headroom")
                self.assertEqual(1, resumed_epoch)
                self.assertIsNone(loop_parked["max_rounds"])
                reopened_loop = eng.store.get_or_create_loop("fg-handoff-headroom", "root/converge:development_convergence")
                self.assertIsNone(reopened_loop["max_rounds"])
                done = eng.run(build_supervised_workflow(), req_env, run_id="fg-handoff-headroom", raise_on_park=True)
                self.assertEqual("succeeded", done.status)
                self.assertEqual(4, review_attempts["n"])
                # Prior epoch counters stay intact while new epoch converged without faulting or reworking
                self.assertEqual((False, None), eng.store.get_effect("fg-handoff-headroom", "__state__:e1:root:dev_verify_faults"))
            finally:
                eng.close()


class ProducerEvidenceTests(unittest.TestCase):
    def test_list_settled_producers_and_retrieve_redacted_materialized_diagnostics(self) -> None:
        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run").resolve()
            ws = root / ".modport/sdk/workspaces/sup-1/workspace"
            in_dir = ws / ".modport/in"
            in_dir.mkdir(parents=True)

            engine = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                engine.store.create_or_get_run("prod-ev-1", "modport_migration_workflow", {})
                t_row, _ = engine.store.register_or_invalidate_ticket(
                    run_id="prod-ev-1",
                    ticket_id="root/target_build",
                    scope_path="root",
                    role="target_build",
                    instance_key=None,
                    kind="stage",
                    reworkable=False,
                    owner_loop_key=None,
                    input_digest="d1",
                    input_lineage=[],
                    payload={},
                )
                engine.store.settle_ticket(
                    run_id="prod-ev-1",
                    ticket_id="root/target_build",
                    rev=int(t_row["current_rev"]),
                    role="target_build",
                    instance_key=None,
                    input_digest="d1",
                    input_lineage=[],
                    data={"status": "passed"},
                    artifacts={"build_log": {"blob_id": "b1", "path": ".modport/out/target-build.log"}},
                    git_commit=None,
                    session_id=None,
                    invocation_id=None,
                )
            finally:
                engine.close()

            producers = list_settled_producers_readonly(root)
            self.assertEqual(1, len(producers))
            self.assertEqual("root/target_build", producers[0]["producer_id"])
            reg = producer_registry(root)
            self.assertEqual({"root/target_build": ["build_log"]}, reg)
            self.assertEqual(reg, producer_hints(root, reg))

            session = {"root": str(root), "workspace": str(ws)}
            self.assertEqual(producers, retrieve(session)["producers"])

            samples = {
                "result.log": "failure\npassword='EXAMPLE_ONLY'\n",
                "diag.json": '{"password": "EXAMPLE_ONLY", "status": "failed"}',
                "diag.xml": '<root><password>EXAMPLE_ONLY</password><x token="EXAMPLE_ONLY"/></root>',
            }
            for fname, raw_text in samples.items():
                with self.subTest(fname=fname):
                    (in_dir / fname).write_text(raw_text, encoding="utf-8")
                    out = retrieve(session, producer_id="root/target_build", path=fname)
                    self.assertTrue(out["redacted"])
                    self.assertNotIn("EXAMPLE_ONLY", out["content"])
                    self.assertEqual(raw_text, (in_dir / fname).read_text(encoding="utf-8"))

            outside = root / "outside.log"
            outside.write_text("secret", encoding="utf-8")
            (in_dir / "link.log").symlink_to(outside)
            for bad in ("../outside.log", "link.log", "credentials.json", ".env"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    retrieve(session, producer_id="root/target_build", path=bad)

            (in_dir / "huge.log").write_bytes(b"x" * (MAX_EVIDENCE_BYTES + 16))
            with self.assertRaisesRegex(ValueError, "exceeds bounded size"):
                retrieve(session, producer_id="root/target_build", path="huge.log")

            # Host curated diagnostics & probe logs are readable by supervisor even when failing step is unsettled,
            # while arbitrary root files like outside.log remain rejected.
            from modport.handlers import _extract_probe_crash_excerpt

            noisy_probe = (
                "\n".join(f"[main/INFO] [MixinConfig/]: Enabled mixin demo.Mixin{i}" for i in range(120))
                + "\n[main/ERROR] [minecraft/Main]: Failed to start the minecraft server\n"
                + "org.spongepowered.asm.mixin.transformer.throwables.MixinTransformerError: critical\n"
                + "Caused by: org.spongepowered.asm.mixin.injection.throwables.InjectionError: "
                + "Callback method hookLadder in demo.mixins.json:LivingEntityMixin failed injection check\n"
                + "\n".join(f"\tat frame.Wrapper{i}.apply(Wrapper.java:{i})" for i in range(90))
            )
            excerpt = _extract_probe_crash_excerpt(noisy_probe, max_chars=2400)
            self.assertIn("Caused by: org.spongepowered.asm.mixin.injection.throwables.InjectionError", excerpt)
            self.assertIn("demo.mixins.json:LivingEntityMixin", excerpt)

            # Early libEGL warnings and non-root-cause errors + deep MixinTransformerError frames must not evict root-cause Caused by:.
            early_noise = "".join(
                f"[main/ERROR] [early/Warn]: noise {i}\n"
                + "".join(f"[main/INFO] [Startup/]: step {i}.{j}\n" for j in range(16))
                for i in range(4)
            )
            client_crash_log = (
                "libEGL warning: DRI3 error: Could not get DRI3 device\n"
                "libEGL warning: Ensure your X server supports DRI3 to get accelerated rendering\n"
                + "".join(f"[main/INFO] [Startup/]: init {k}\n" for k in range(6))
                + early_noise
                + "[modloading-worker-1/ERROR] [ne.ne.fm.ja.FMLModContainer/LOADING]: Failed to create mod instance. ModID: charm\n"
                + "org.spongepowered.asm.mixin.transformer.throwables.MixinTransformerError: An unexpected critical error was encountered\n"
                + "\n".join(f"\tat org.spongepowered.asm.mixin.transformer.Frame{i}.apply(Frame.java:{i})" for i in range(35))
                + "\nCaused by: org.spongepowered.asm.mixin.injection.throwables.InjectionError: "
                + "Callback method hookPlayStatic in charm.charmony.client.mixins.json:event.play_sound_callback.SoundEngineMixin failed injection check\n"
                + "\tat org.spongepowered.asm.mixin.injection.struct.InjectionInfo.postInject(InjectionInfo.java:526)\n"
                + "[main/FATAL] [ne.ne.fm.ModLoader/LOADING]: Failed to wait for future Mod Construction\n"
                + "#@!@# Game crashed! Crash report saved to: #@!@# /workspace/run/./crash-reports/crash.txt\n"
            )
            client_excerpt = _extract_probe_crash_excerpt(client_crash_log, max_chars=1800)
            self.assertNotIn("DRI3 error", client_excerpt)
            self.assertNotIn("noise 0", client_excerpt)
            self.assertIn("SoundEngineMixin failed injection check", client_excerpt)
            self.assertIn("Caused by: org.spongepowered.asm.mixin.injection.throwables.InjectionError", client_excerpt)

            (root / "logs").mkdir(parents=True, exist_ok=True)
            (root / "logs/neoforge-server-probe.log").write_text(noisy_probe + "\ntoken='SECRET_TOK'\n", encoding="utf-8")
            (root / "artifacts/diagnostics").mkdir(parents=True, exist_ok=True)
            (root / "artifacts/diagnostics/neoforge-server-probe-report.json").write_text(
                '{"status": "failed", "api_key": "SECRET_KEY"}',
                encoding="utf-8",
            )
            listed = retrieve(session)
            self.assertIn("logs/neoforge-server-probe.log", listed.get("host_diagnostics", []))
            self.assertIn("artifacts/diagnostics/neoforge-server-probe-report.json", listed.get("host_diagnostics", []))

            log_ev = retrieve(session, path="logs/neoforge-server-probe.log")
            self.assertIn("demo.mixins.json:LivingEntityMixin", log_ev["content"])
            self.assertNotIn("SECRET_TOK", log_ev["content"])

            diag_ev = retrieve(session, path="artifacts/diagnostics/neoforge-server-probe-report.json")
            self.assertNotIn("SECRET_KEY", diag_ev["content"])

            with self.assertRaises(ValueError):
                retrieve(session, path="outside.log")

    def test_retrieve_extensionless_artifact_key_and_settled_git_goal_reports(self) -> None:
        import subprocess

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run").resolve()
            ws = root / ".modport/sdk/workspaces/sup-2/workspace"
            (ws / ".modport/in").mkdir(parents=True)

            blob_id = "a" * 64
            blob_file = root / ".modport/sdk/.sdk/blobs" / blob_id[:2] / blob_id
            blob_file.parent.mkdir(parents=True)
            blob_file.write_text('{"summary": "rev23 check", "api_key": "SECRET_GOAL_KEY"}', encoding="utf-8")

            work_git = Path(tmp) / "work_git"
            (work_git / ".modport/goal-reports").mkdir(parents=True)
            (work_git / ".modport/goal-reports/rev23-evidence.md").write_text(
                "# Evidence\nbonelord armor_material\npassword='SECRET_GIT_PW'\n",
                encoding="utf-8",
            )
            (work_git / "src").mkdir(parents=True)
            (work_git / "src/Secret.java").write_text("class Secret {}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work_git), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(work_git), "config", "user.email", "test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(work_git), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(work_git), "add", "."], check=True)
            subprocess.run(["git", "-C", str(work_git), "commit", "-q", "-m", "settled"], check=True)
            head_sha = subprocess.run(
                ["git", "-C", str(work_git), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            bare_repo = root / ".modport/sdk/.sdk/git/repo.git"
            bare_repo.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "--bare", "-q", str(work_git), str(bare_repo)], check=True)

            engine = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                engine.store.create_or_get_run("prod-ev-2", "modport_migration_workflow", {})
                t_row, _ = engine.store.register_or_invalidate_ticket(
                    run_id="prod-ev-2",
                    ticket_id="root/converge:dev/coder[__integrate__]",
                    scope_path="root/converge:dev",
                    role="coder",
                    instance_key="__integrate__",
                    kind="role",
                    reworkable=True,
                    owner_loop_key="root/converge:dev",
                    input_digest="d1",
                    input_lineage=[],
                    payload={},
                )
                engine.store.settle_ticket(
                    run_id="prod-ev-2",
                    ticket_id="root/converge:dev/coder[__integrate__]",
                    rev=int(t_row["current_rev"]),
                    role="coder",
                    instance_key="__integrate__",
                    input_digest="d1",
                    input_lineage=[],
                    data={"status": "completed"},
                    artifacts={
                        "coder_goal_report": {
                            "kind": "file",
                            "media_type": "application/json",
                            "name": "coder_goal_report",
                            "sha256": blob_id,
                            "source_path": ".modport/goal-reports/report.json",
                        }
                    },
                    git_commit={
                        "repo_id": "deadbeef01234567",
                        "head_sha": head_sha,
                        "changed_paths": [".modport/goal-reports/rev23-evidence.md", "src/Secret.java"],
                    },
                    session_id=None,
                    invocation_id="inv-c1",
                )
            finally:
                engine.close()

            session = {"root": str(root), "workspace": str(ws)}
            listed = retrieve(session, producer_id="root/converge:dev/coder[__integrate__]")
            self.assertEqual([".modport/goal-reports/rev23-evidence.md"], listed["producers"][0]["diagnostic_files"])

            goal_ev = retrieve(session, producer_id="root/converge:dev/coder[__integrate__]", path="coder_goal_report")
            self.assertEqual(".modport/goal-reports/report.json", goal_ev["path"])
            self.assertTrue(goal_ev["redacted"])
            self.assertNotIn("SECRET_GOAL_KEY", goal_ev["content"])

            git_ev = retrieve(
                session,
                producer_id="root/converge:dev/coder[__integrate__]",
                path=".modport/goal-reports/rev23-evidence.md",
            )
            self.assertIn("bonelord armor_material", git_ev["content"])
            self.assertNotIn("SECRET_GIT_PW", git_ev["content"])

            with self.assertRaises(ValueError):
                retrieve(session, producer_id="root/converge:dev/coder[__integrate__]", path="unknown_extensionless_key")
            with self.assertRaises(ValueError):
                retrieve(session, producer_id="root/converge:dev/coder[__integrate__]", path="src/Secret.java")


class EscalationAuditIntegrationTests(unittest.TestCase):
    def test_fault_audit_policy_compares_target_sets_and_stops_at_last_audit(self):
        from modport.sdk_workflows import modport_escalation_trigger
        previous = {"action": "rework", "decision_key": "d2", "target_ticket_id": "a", "data": {"target_ticket_ids": ["a", "b"]}}
        context = {"source_kind": "branch_fault", "proposed_decision": {"action": "rework"}, "resolved_target_ids": ("b", "a"),
                   "epoch_supervisor_decisions": [previous], "audited_decision_keys": set()}
        self.assertEqual("stagnant_duplicate_target", modport_escalation_trigger(context))
        context["resolved_target_ids"] = ("c",)
        self.assertIsNone(modport_escalation_trigger(context))
        context["epoch_supervisor_decisions"].insert(0, {**previous, "decision_key": "d1"})
        self.assertEqual("two_round_fault_stagnation", modport_escalation_trigger(context))
        context["audited_decision_keys"] = {"d1"}
        self.assertIsNone(modport_escalation_trigger(context))
        self.assertIsNone(modport_escalation_trigger({**context, "source_kind": "review"}))
        self.assertEqual("pre_park_escalation", modport_escalation_trigger({**context, "proposed_decision": {"action": "escalate"}}))

    def test_escalation_audit_and_incident_enricher_override_misrouted_supervisor_escalation(self) -> None:
        coder_calls = {"u1": 0, "u2": 0}
        u2_fixed = {"done": False}
        audit_incidents: list[dict] = []

        def handle_impl(ctx: StepContext, **_kw):
            tasks = [
                {"id": "u1", "objective": "Port u1", "dependencies": [], "owned_paths": ["src/main/java/demo/u1/**"]},
                {"id": "u2", "objective": "Port u2", "dependencies": [], "owned_paths": ["src/main/java/demo/u2/**"]},
            ]
            write_fixture_declared_artifacts(ctx)
            out_p = ctx.workspace / ".modport/out/development-plan.json"
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
            return {"development_base": ctx.base_sha or ("a" * 40), "tasks": tasks, "unit_ids": ["u1", "u2"]}

        def handle_coder(ctx: StepContext, *, unit: str, **_kw):
            coder_calls[unit] = coder_calls.get(unit, 0) + 1
            write_fixture_declared_artifacts(ctx)
            rel = f"src/main/java/demo/{unit}/Feature.java"
            target = ctx.workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            fixed_here = unit == "u2" and bool(ctx.rework_feedback)
            if fixed_here:
                u2_fixed["done"] = True
            target.write_text(f"class Feature {{ boolean fixed = {str(fixed_here).lower()}; }}\n", encoding="utf-8")
            ctx.bind_session(ctx.session_id or f"sess:{unit}")
            return {"unit": unit, "status": "completed", "touched_files": [rel]}

        def handle_build(ctx: StepContext, **_kw):
            if not u2_fixed["done"]:
                raise RuntimeError(
                    "target_build_failed: Gradle exited with 1\n"
                    "/workspace/src/main/java/demo/u2/Feature.java:3: error: package net.fabricmc.api does not exist"
                )
            write_fixture_declared_artifacts(ctx)
            return {
                "status": "passed",
                "needs_integration_fix": False,
                "merged_head_sha": ctx.base_sha or ("a" * 40),
                "jar_count": 1,
                "primary_jar_rel": "build/libs/demo.jar",
                "alignment_status": "passed",
            }

        def handle_sup(inc: dict, *_a, **_kw) -> Decision:
            if inc.get("kind") == "periodic":
                return Decision.ok("periodic ok")
            if inc.get("kind") == "escalation_audit":
                audit_incidents.append(inc)
                owners = {row["path"]: row["owner_ticket_id"] for row in inc.get("failing_file_owners", ())}
                target_tid = owners["src/main/java/demo/u2/Feature.java"]
                return Decision.rework(target_tid, instructions="Port u2/Feature.java away from net.fabricmc")
            return Decision.escalate("uncertain which unit owns Feature.java")

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "esc-audit-run").resolve()
            ops = MigrationOperations(
                handlers=registry(
                    overrides={
                        "plan_lock": handle_impl,
                        "coder": handle_coder,
                        "target_integrate_build": handle_build,
                        "supervisor": handle_sup,
                    }
                ),
                isolation_mode="thread",
            )
            req = MigrationRequest(
                "demo",
                "https://example.invalid/demo.git",
                "1.21",
                "26.1",
                source_revision="a" * 40,
                validation_scope="compile_package",
                budget=Budget(max_seconds=600, max_rework_rounds=5),
            )
            finished = ops.run(req, run_dir=root, run_id="esc-audit-1")
            self.assertEqual("succeeded", finished.status)
            self.assertEqual(1, coder_calls["u1"])
            self.assertEqual(2, coder_calls["u2"])
            self.assertEqual(1, len(audit_incidents))
            self.assertEqual("u2", audit_incidents[0]["failing_file_owners"][0]["owner_unit"])
            self.assertEqual("escalation_audit", audit_incidents[0]["kind"])

    def test_parallel_multi_target_rework_and_xmaxerrs_init_script(self) -> None:
        self.assertIn("JavaCompile", _SHARED_INIT)
        self.assertIn("-Xmaxerrs", _SHARED_INIT)
        self.assertIn("'10000'", _SHARED_INIT)
        self.assertIn("targets=[...]", role_prompt_text("supervisor"))

        coder_calls = {"u1": 0, "u2": 0}
        units_fixed = {"u1": False, "u2": False}
        sup_calls = {"n": 0}

        def handle_impl(ctx: StepContext, **_kw):
            tasks = [
                {"id": "u1", "objective": "Port u1", "dependencies": [], "owned_paths": ["src/main/java/demo/u1/**"]},
                {"id": "u2", "objective": "Port u2", "dependencies": [], "owned_paths": ["src/main/java/demo/u2/**"]},
            ]
            write_fixture_declared_artifacts(ctx)
            out_p = ctx.workspace / ".modport/out/development-plan.json"
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
            return {"development_base": ctx.base_sha or ("a" * 40), "tasks": tasks, "unit_ids": ["u1", "u2"]}

        def handle_coder(ctx: StepContext, *, unit: str, **_kw):
            coder_calls[unit] = coder_calls.get(unit, 0) + 1
            write_fixture_declared_artifacts(ctx)
            if ctx.rework_feedback:
                units_fixed[unit] = True
            rel = f"src/main/java/demo/{unit}/Feature.java"
            target = ctx.workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"class Feature {{ boolean fixed = {str(units_fixed[unit]).lower()}; }}\n", encoding="utf-8")
            ctx.bind_session(ctx.session_id or f"sess:{unit}")
            return {"unit": unit, "status": "completed", "touched_files": [rel]}

        def handle_build(ctx: StepContext, **_kw):
            if not (units_fixed["u1"] and units_fixed["u2"]):
                raise RuntimeError(
                    "target_build_failed: Gradle exited with 1\n"
                    "/workspace/src/main/java/demo/u1/Feature.java:3: error: u1 broken\n"
                    "/workspace/src/main/java/demo/u2/Feature.java:5: error: u2 broken"
                )
            write_fixture_declared_artifacts(ctx)
            return {
                "status": "passed",
                "needs_integration_fix": False,
                "merged_head_sha": ctx.base_sha or ("a" * 40),
                "jar_count": 1,
                "primary_jar_rel": "build/libs/demo.jar",
                "alignment_status": "passed",
            }

        def handle_sup(inc: dict, *_a, **_kw) -> Decision:
            if inc.get("kind") == "periodic":
                # An undeclared periodic wait is rejected and leaves scheduling open.
                return Decision.wait("root/development_convergence/target_integrate_build", reason="continue scheduling")
            sup_calls["n"] += 1
            owners = {row["owner_unit"]: row["owner_ticket_id"] for row in inc.get("failing_file_owners", ())}
            return Decision.rework(
                owners["u1"],
                targets=[owners["u1"], owners["u2"]],
                instructions="Fix u1 and u2 in parallel",
            )

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "parallel-rework-run").resolve()
            ops = MigrationOperations(
                handlers=registry(
                    overrides={
                        "plan_lock": handle_impl,
                        "coder": handle_coder,
                        "target_integrate_build": handle_build,
                        "supervisor": handle_sup,
                    }
                ),
                isolation_mode="thread",
            )
            req = MigrationRequest(
                "demo",
                "https://example.invalid/demo.git",
                "1.21",
                "26.1",
                source_revision="a" * 40,
                validation_scope="compile_package",
                budget=Budget(max_seconds=600, max_rework_rounds=5),
            )
            finished = ops.run(req, run_dir=root, run_id="parallel-rework-1")
            self.assertEqual("succeeded", finished.status)
            self.assertEqual(2, coder_calls["u1"])
            self.assertEqual(2, coder_calls["u2"])
            self.assertEqual(1, sup_calls["n"])

    def test_phase2_e2_independent_coder_rework_isolated_until_integration(self) -> None:
        """Independent units retain isolated lineage; the integration coder reconciles interface changes."""

        def real_dev_handlers(**overrides):
            h = registry(overrides=overrides)
            for real_step in ("plan_lock", "target_integrate_build"):
                h.pop(real_step, None)
            return h

        core_path = "src/main/java/demo/core/CoreApi.java"
        feature_path = "src/main/java/demo/feature/FeatureImpl.java"
        integrated = []

        def fix_integration(ctx: StepContext, **_kw):
            self.assertIn("newV2Signature", (ctx.workspace / core_path).read_text())
            feature = ctx.workspace / feature_path
            source = feature.read_text()
            if "legacyV1Signature" in source:
                feature.write_text(source.replace("legacyV1Signature", "newV2Signature"))
                integrated.append(ctx.rev)
            self.assertIn("newV2Signature", feature.read_text())
            write_fixture_declared_artifacts(ctx)
            return {"unit": "__integrate__", "status": "completed", "touched_files": [feature_path]}

        def fake_exec_build(ctx: StepContext, **_kw):
            core = ctx.workspace / core_path
            feature = ctx.workspace / feature_path
            if "newV2Signature" in core.read_text() and "legacyV1Signature" in feature.read_text():
                raise RuntimeError("FeatureImpl calls retired CoreApi.legacyV1Signature")
            write_fixture_declared_artifacts(ctx)
            return {"status": "passed", "primary_jar_rel": "build/libs/demo.jar", "jar_count": 1, "alignment_status": "passed"}

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "e2-sibling-rework").resolve()
            observed_by_feature: list[tuple[int, bool, str]] = []

            def indep_plan(ctx: StepContext, **_kw):
                ws = ctx.workspace
                (ws / ".modport").mkdir(parents=True, exist_ok=True)
                (ws / ".modport/dependency-plan.md").write_text("# no explicit edge\n", encoding="utf-8")
                (ws / ".modport/migration-plan.md").write_text("# disjoint siblings\n", encoding="utf-8")
                (ws / ".modport/development-plan.json").write_text(
                    json.dumps(
                        {
                            "tasks": [
                                {"id": "core", "dependencies": [], "owned_paths": ["src/main/java/demo/core/**"]},
                                {"id": "feature", "dependencies": [], "owned_paths": ["src/main/java/demo/feature/**"]},
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                return {"task_count": 2, "task_ids": ["core", "feature"]}

            def sibling_coder(ctx: StepContext, *, unit: str, **_kw):
                ws = ctx.workspace
                (ws / ".modport/goal-reports").mkdir(parents=True, exist_ok=True)
                if unit == "core":
                    core_f = ws / "src/main/java/demo/core/CoreApi.java"
                    core_f.parent.mkdir(parents=True, exist_ok=True)
                    sig = "String newV2Signature()" if ctx.rev >= 2 else "int legacyV1Signature()"
                    core_f.write_text(f"package demo.core;\npublic interface CoreApi {{ {sig}; }}\n", encoding="utf-8")
                    (ws / ".modport/goal-reports/report.json").write_text(
                        json.dumps({"unit": "core", "status": "completed", "touched_files": ["src/main/java/demo/core/CoreApi.java"]}),
                        encoding="utf-8",
                    )
                    return {"unit": "core", "status": "completed", "touched_files": ["src/main/java/demo/core/CoreApi.java"]}

                core_f = ws / "src/main/java/demo/core/CoreApi.java"
                core_exists = core_f.is_file()
                core_text = core_f.read_text(encoding="utf-8") if core_exists else ""
                observed_by_feature.append((ctx.rev, core_exists, core_text))

                feat_f = ws / "src/main/java/demo/feature/FeatureImpl.java"
                feat_f.parent.mkdir(parents=True, exist_ok=True)
                call_expr = "api.newV2Signature()" if "newV2Signature" in core_text else "api.legacyV1Signature()"
                feat_f.write_text(
                    f"package demo.feature;\npublic class FeatureImpl {{ Object call(demo.core.CoreApi api) {{ return {call_expr}; }} }}\n",
                    encoding="utf-8",
                )
                (ws / ".modport/goal-reports/report.json").write_text(
                    json.dumps({"unit": "feature", "status": "completed", "touched_files": ["src/main/java/demo/feature/FeatureImpl.java"]}),
                    encoding="utf-8",
                )
                return {"unit": "feature", "status": "completed", "touched_files": ["src/main/java/demo/feature/FeatureImpl.java"]}

            review_round = {"n": 0}

            def staged_review(ctx: StepContext, **_kw):
                review_round["n"] += 1
                allowed = list((ctx.decision_context or {}).get("allowed_rework_targets") or ())
                by_unit = {str(t.get("instance_key")): t["ticket_id"] for t in allowed}
                if review_round["n"] == 1:
                    # Round 1 -> rework core to r2 (updating shared interface signature)
                    return Decision.rework(by_unit["core"], instructions="Upgrade CoreApi to newV2Signature()")
                if review_round["n"] == 2:
                    # Rework feature independently after the core interface has changed.
                    return Decision.rework(by_unit["feature"], instructions="Adapt FeatureImpl to CoreApi.newV2Signature()")
                merged_feat = (ctx.workspace / "src/main/java/demo/feature/FeatureImpl.java").read_text(encoding="utf-8")
                merged_core = (ctx.workspace / "src/main/java/demo/core/CoreApi.java").read_text(encoding="utf-8")
                self.assertIn("newV2Signature()", merged_core)
                self.assertIn("api.newV2Signature()", merged_feat)
                return Decision.ok("both core@r2 and feature@r2 integrated cleanly")

            ops = MigrationOperations(
                handlers=real_dev_handlers(**{"architect[plan_author]": indep_plan, "coder": sibling_coder, "coder[__integrate__]": fix_integration, "code_review": staged_review}),
                isolation_mode="thread",
            )
            req = MigrationRequest(
                "demo",
                "https://example.invalid/demo.git",
                "1.20.1",
                "1.21.1",
                source_revision="a" * 40,
                wiki_enabled=False,
                validation_scope="compile_package",
                budget=Budget(max_seconds=600, max_rework_rounds=5),
            )
            with patch("modport.handlers.execute_target_build", side_effect=fake_exec_build):
                done = ops.run(req, run_dir=root, run_id="e2-sibling-1")
            self.assertEqual("succeeded", done.status, done.snapshot.get("parked_report"))
            self.assertEqual([(1, False, ""), (2, False, "")], observed_by_feature)
            self.assertTrue(integrated)

    def test_phase2_e1_supervisor_new_session_and_bounded_coder_rollover(self) -> None:
        """E1: supervisor uses fresh ':new:' sessions while coder preserves multi-round session until >1.8 MB watermark."""
        import threading
        from typing import Any
        from dispatcher_sdk.agents.model_client import ModelTurnResponse, ToolCallRequest
        from dispatcher_sdk.workflows import SupervisionPolicy, WorkflowContext, WorkflowEngine, step, workflow
        from modport.agent_runtime import build_agent_app
        from modport.triad_contracts import AGENT_ROLES, MODPORT_AGENT_SPEC

        self.assertEqual("new", MODPORT_AGENT_SPEC["agents"]["supervisor"]["session_mode"])
        self.assertEqual("new", AGENT_ROLES["supervisor"].session_mode)

        @step(
            name="seed_e1",
            declared_artifacts={
                "normalized_dev_plan": ".modport/out/development-plan.json",
                "locked_manifest": ".modport/out/locked-manifest.json",
            },
            produces_git_commit=True,
        )
        def seed_e1(ctx: StepContext) -> dict:
            for rel, txt in (
                (".modport/out/development-plan.json", '{"tasks": [{"id": "u1", "owned_paths": ["src/u1/**"]}], "unit_goals": {"u1": {"task_id": "u1", "owned_paths": ["src/u1/**"]}}}\n'),
                (".modport/out/locked-manifest.json", '{"minecraft_version": "26.3"}\n'),
                ("README.md", "base\n"),
            ):
                p = ctx.workspace / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(txt, encoding="utf-8")
            return {
                "product_state": "produced",
                "preparation_status": "applied",
                "changed_paths": ["README.md"],
            }

        impl_payload = {
            "development_base": "a" * 40,
            "tasks": [{"id": "u1", "dependencies": [], "owned_paths": ["src/u1/**"]}],
            "unit_ids": ["u1"],
        }
        env_payload = {"minecraft_version": "26.3", "neoforge_version": "26.3.1", "java_version": 25, "gradle_version": "9.0"}

        build_attempts = {"n": 0}
        review_attempts = {"n": 0}

        @step(
            name="flaky_build",
            declared_artifacts={
                "manifest_alignment_report": ".modport/out/manifest-alignment-report.json",
                "target_build_log": ".modport/out/target-build.log",
                "neoforge_server_probe_report": ".modport/out/neoforge-server-probe-report.json",
                "neoforge_client_probe_report": ".modport/out/neoforge-client-probe-report.json",
            },
        )
        def flaky_build(ctx: StepContext, coder_snap, **_kw) -> dict:
            del coder_snap
            build_attempts["n"] += 1
            if build_attempts["n"] <= 2:
                raise RuntimeError(f"target_build_failed: synthetic transient fault #{build_attempts['n']}")
            for rel, txt in (
                (".modport/out/manifest-alignment-report.json", '{"status": "passed"}\n'),
                (".modport/out/target-build.log", "BUILD SUCCESSFUL\n"),
                (".modport/out/neoforge-server-probe-report.json", '{"status": "unverified"}\n'),
                (".modport/out/neoforge-client-probe-report.json", '{"status": "unverified"}\n'),
            ):
                p = ctx.workspace / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(txt, encoding="utf-8")
            return {
                "status": "passed",
                "needs_integration_fix": False,
                "merged_head_sha": ctx.base_sha or ("a" * 40),
                "jar_count": 1,
                "primary_jar_rel": "build/libs/demo.jar",
                "alignment_status": "passed",
                "preflight_status": "passed",
                "server_probe_status": "unverified",
                "client_probe_status": "unverified",
            }

        role_coder_e1 = AGENT_ROLES["coder"]
        role_rev_e1 = AGENT_ROLES["code_review"]
        role_sup_e1 = AGENT_ROLES["supervisor"]

        @workflow(name="e1_rollover_wf", supervision=SupervisionPolicy(supervisor=role_sup_e1, max_retries=4))
        async def e1_rollover_wf(ctx: WorkflowContext) -> dict:
            seeded = await seed_e1()
            c_u1 = role_coder_e1["u1"](
                impl=impl_payload,
                deps=[],
                env=env_payload,
                unit="u1",
                base=seeded,
            )
            for turn in ctx.converge("dev_conv", max_rounds=6):
                c_snap = await c_u1
                b_snap = await flaky_build(c_snap, base_commit=c_snap)
                if await turn.decide(role_rev_e1, build=b_snap, verify=b_snap, coders=[c_snap]):
                    return {"build": b_snap.data}
            raise RuntimeError("did not converge")

        class _E1ScriptedClient:
            def __init__(self) -> None:
                self._lock = threading.Lock()
                self.coder_round = 0
                self.sup_user_payloads: list[str] = []
                self.coder_user_payloads: list[str] = []

            def complete_turn(self, messages, tools, **_kw) -> ModelTurnResponse:
                del tools
                sys_txt = str(messages[0].get("content") or "")
                last_role = messages[-1].get("role")
                if "Inspect branch fault diagnostics" in sys_txt:
                    if last_role == "user":
                        with self._lock:
                            self.sup_user_payloads.append(json.dumps(messages, ensure_ascii=False))
                        return ModelTurnResponse(
                            text="",
                            tool_calls=[
                                ToolCallRequest(
                                    id="tc-sup-retry",
                                    name="submit_decision",
                                    arguments={"action": "retry", "reason": "transient build fault"},
                                )
                            ],
                        )
                    return ModelTurnResponse(text="", tool_calls=[])

                if "Audit the migrated code tree" in sys_txt:
                    if last_role == "user":
                        with self._lock:
                            review_attempts["n"] += 1
                            rn = review_attempts["n"]
                        if rn <= 3:
                            return ModelTurnResponse(
                                text="",
                                tool_calls=[
                                    ToolCallRequest(
                                        id=f"tc-rev-{rn}",
                                        name="submit_decision",
                                        arguments={"action": "rework", "target": "coder[u1]", "instructions": f"rework #{rn}"},
                                    )
                                ],
                            )
                        return ModelTurnResponse(
                            text="",
                            tool_calls=[
                                ToolCallRequest(id="tc-rev-ok", name="submit_decision", arguments={"action": "ok"})
                            ],
                        )
                    return ModelTurnResponse(text="", tool_calls=[])

                if last_role == "user":
                    with self._lock:
                        self.coder_round += 1
                        r = self.coder_round
                        self.coder_user_payloads.append(str(messages[-1].get("content") or ""))
                    # Rounds 1..3 share the continuous session (round cap=6); on round 3 emit >650 KB so round 4 rolls over to :ro1!
                    large_note = ("X" * 700_000) if r == 3 else ""
                    return ModelTurnResponse(
                        text=large_note,
                        tool_calls=[
                            ToolCallRequest(
                                id=f"tc-w-{r}",
                                name="file_write",
                                arguments={"path": "src/u1/A.java", "content": f"class A {{ int r = {r}; }}\n"},
                            ),
                            ToolCallRequest(
                                id=f"tc-rep-{r}",
                                name="file_write",
                                arguments={
                                    "path": ".modport/goal-reports/report.json",
                                    "content": json.dumps({"unit": "u1", "round_marker": f"ROUND_{r}", "touched_files": ["src/u1/A.java"]}),
                                },
                            ),
                        ],
                    )
                return ModelTurnResponse(text='{"unit": "u1", "status": "completed", "touched_files": ["src/u1/A.java"]}')

        with TemporaryDirectory() as tmp:
            run_root = (Path(tmp) / "e1-run").resolve()
            client = _E1ScriptedClient()
            app = build_agent_app(run_root, model_client=client)
            eng = WorkflowEngine(run_root / ".modport/sdk", agent_app=app)
            try:
                res = eng.run(e1_rollover_wf, run_id="e1-r1")
                self.assertEqual("succeeded", res.status, f"parked_report={res.parked_report}")
                sup_invs = app.list_invocations(agent="supervisor")
                self.assertEqual(2, len(sup_invs))
                self.assertNotEqual(sup_invs[0]["session_id"], sup_invs[1]["session_id"])
                self.assertIn(":new:", str(sup_invs[0]["session_id"]))
                self.assertNotIn("synthetic transient fault #1", client.sup_user_payloads[1])

                coder_invs = app.list_invocations(agent="coder")
                self.assertEqual(4, len(coder_invs))
                # Rounds 1, 2, 3 stay on the exact same continuous keyed session (round cap=6)
                self.assertEqual(coder_invs[0]["session_id"], coder_invs[1]["session_id"])
                self.assertEqual(coder_invs[1]["session_id"], coder_invs[2]["session_id"])
                # Round 4 rolls over to :ro1 because round 3 exceeded the 1.8 MB byte watermark!
                self.assertNotEqual(coder_invs[2]["session_id"], coder_invs[3]["session_id"])
                self.assertTrue(str(coder_invs[3]["session_id"]).endswith(":ro1"))
                # Rolled-over round receives prior handoff report summary automatically
                self.assertIn("ROUND_3", client.coder_user_payloads[3])
            finally:
                eng.close()
                app.close()

    def test_phase3_dag_depth_cap_foundation_import_validation_and_ablation_switches(self) -> None:
        """Step 2 checks: reject DAG depth > 3 and inverted foundation deps; surface missing upstream deps and toggle meter/working_goal."""
        from typing import Any
        from dispatcher_sdk.agents.model_client import ModelTurnResponse, ToolCallRequest
        from modport.agent_runtime import StructuredRoleAdapter, build_agent_app
        from modport.development import _normalize_plan_tasks, analyze_plan_topology

        # 1. Hard rejection when DAG depth > 3
        deep_plan = {
            "tasks": [
                {"id": "u1", "dependencies": [], "owned_paths": ["src/u1/**"]},
                {"id": "u2", "dependencies": ["u1"], "owned_paths": ["src/u2/**"]},
                {"id": "u3", "dependencies": ["u2"], "owned_paths": ["src/u3/**"]},
                {"id": "u4", "dependencies": ["u3"], "owned_paths": ["src/u4/**"]},
            ]
        }
        with self.assertRaisesRegex(ValueError, r"DAG depth 4 exceeds max_dag_depth=3.*u1 -> u2 -> u3 -> u4"):
            _normalize_plan_tasks(deep_plan)

        with TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            (ws / "src/main/java/demo/core").mkdir(parents=True)
            (ws / "src/main/java/demo/blocks").mkdir(parents=True)
            (ws / "src/main/java/demo/unowned").mkdir(parents=True)
            (ws / "src/main/java/demo/core/CoreRegistry.java").write_text(
                "package demo.core;\npublic class CoreRegistry {}\n",
                encoding="utf-8",
            )
            (ws / "src/main/java/demo/blocks/LampBlock.java").write_text(
                "package demo.blocks;\nimport demo.core.CoreRegistry;\npublic class LampBlock {}\n",
                encoding="utf-8",
            )
            (ws / "src/main/java/demo/unowned/Orphan.java").write_text(
                "package demo.unowned;\npublic class Orphan {}\n",
                encoding="utf-8",
            )

            # 2. Hard rejection when foundation unit declares inverted dependency on downstream consumer
            inverted_plan = {
                "tasks": [
                    {"id": "core", "dependencies": ["blocks"], "owned_paths": ["src/main/java/demo/core/**"]},
                    {"id": "blocks", "dependencies": [], "owned_paths": ["src/main/java/demo/blocks/**"]},
                ]
            }
            with self.assertRaisesRegex(ValueError, r"inverted dependency.*foundation unit 'core'"):
                _normalize_plan_tasks(inverted_plan, workspace=ws)

            # Also rejected immediately at architect[plan_author] role finalization
            (ws / ".modport").mkdir(parents=True, exist_ok=True)
            (ws / ".modport/dependency-plan.md").write_text("# dep\n", encoding="utf-8")
            (ws / ".modport/migration-plan.md").write_text("# plan\n", encoding="utf-8")
            (ws / ".modport/development-plan.json").write_text(json.dumps(deep_plan), encoding="utf-8")
            adapter = StructuredRoleAdapter()
            bad_req = RuntimeRequest(
                invocation_id="inv-bad-plan",
                agent="architect",
                config={},
                prompt="plan",
                input={"phase": "plan_author"},
                workspace=ws,
                state_dir=Path(tmp) / "sdk",
                session_id=None,
                deadline=None,
            )
            with self.assertRaises(AdapterError) as bad_plan_cm:
                adapter._finalize_output(bad_req, "")
            self.assertEqual("invalid_plan_tasks", bad_plan_cm.exception.code)

            # 3. Structured warning when consumer omits upstream foundation dependency + forwarding into coder-goal.json
            flat_plan = {
                "tasks": [
                    {"id": "core", "dependencies": [], "owned_paths": ["src/main/java/demo/core/**"]},
                    {"id": "blocks", "dependencies": [], "owned_paths": ["src/main/java/demo/blocks/**"]},
                ]
            }
            topo = analyze_plan_topology(flat_plan["tasks"], workspace=ws)
            self.assertEqual(1, topo["dag_depth"])
            self.assertEqual(["core"], topo["foundation_units"])
            self.assertEqual(
                [{"unit": "blocks", "missing_dependency": "core", "import_refs": 1}],
                topo["missing_upstream_dependencies"],
            )
            self.assertEqual(1, topo["unowned_source_count"])

            root, base_sha = make_run_root(
                Path(tmp),
                run_id="r-topo-warn",
                files={
                    "src/main/java/demo/core/CoreRegistry.java": "package demo.core;\npublic class CoreRegistry {}\n",
                    "src/main/java/demo/blocks/LampBlock.java": "package demo.blocks;\nimport demo.core.CoreRegistry;\npublic class LampBlock {}\n",
                },
            )
            impl_ctx = make_step_context(
                root,
                ticket_id="plan_lock",
                role="plan_lock",
                base_sha=base_sha,
                input_artifacts={"development_plan": (json.dumps(flat_plan), ".modport/in/development-plan.json")},
            )
            impl_out = step_plan_lock.fn(impl_ctx, plan={"task_count": 2, "task_ids": ["core", "blocks"]}, inventory={}, env={})
            self.assertEqual(1, impl_out["dag_depth"])
            self.assertEqual(["core"], impl_out["foundation_units"])
            self.assertGreaterEqual(impl_out.get("topology_warning_count", 0), 1)
            norm_doc = json.loads((impl_ctx.workspace / ".modport/out/development-plan.json").read_text(encoding="utf-8"))
            goal_doc = norm_doc["unit_goals"]["blocks"]
            self.assertTrue(any("CoreRegistry" in w or "'core'" in w for w in goal_doc["topology_warnings"]))

            # 4. Ablation controls: tool_resource_meter=False strips countdown from tool_result and expose_working_goal=False hides update_working_goal
            captured: dict[str, Any] = {}

            class _ProbeClient:
                def complete_turn(self, messages, tools, **_kw) -> ModelTurnResponse:
                    captured["tools"] = [str(t["name"]) for t in tools]
                    tool_msgs = [m for m in messages if m.get("role") == "tool"]
                    if not tool_msgs:
                        return ModelTurnResponse(
                            text="",
                            tool_calls=[ToolCallRequest(id="t1", name="file_list", arguments={"path": "."})],
                            input_tokens=100,
                            output_tokens=20,
                        )
                    captured["tool_content"] = str(tool_msgs[-1].get("content") or "")
                    return ModelTurnResponse(text='{"unit": "u1", "status": "completed", "touched_files": []}', input_tokens=120, output_tokens=15)

            run_dir = (Path(tmp) / "run-ablation-toggle").resolve()
            probe_client = _ProbeClient()
            lean_adapter = StructuredRoleAdapter(
                model_client=probe_client,
                run_dir=run_dir,
                tool_resource_meter=False,
                expose_working_goal=False,
            )
            app = build_agent_app(run_dir, model_client=probe_client, adapter=lean_adapter)
            try:
                c_ws = run_dir / "workspaces" / "c1"
                (c_ws / ".modport/goal-reports").mkdir(parents=True)
                (c_ws / ".modport/goal-reports/report.json").write_text(
                    '{"unit": "u1", "status": "completed", "touched_files": []}',
                    encoding="utf-8",
                )
                app.invoke("coder", {"unit": "u1"}, workspace=c_ws).wait(timeout=10.0)
            finally:
                app.close()
            self.assertNotIn("update_working_goal", captured["tools"])
            self.assertNotIn("budget_left:", captured["tool_content"])


if __name__ == "__main__":
    unittest.main()
