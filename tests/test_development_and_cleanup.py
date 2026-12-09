"""Development GitStore integration, ephemeral cleanup contracts, converge circuit breakers, and producer evidence tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from dispatcher_sdk import Decision, StepContext
from dispatcher_sdk.agents.ports import RuntimeRequest
from dispatcher_sdk.workflows import DirtyWorkspaceError, GitMergeConflictError

from modport import Budget, MigrationOperations, MigrationRequest
from modport.agent_runtime import StructuredRoleAdapter
from modport.cleanup import _project_cleanup_workspace, validate_cleanup_changed_paths
from modport.development import step_development_integrate
from modport.producer_evidence import (
    MAX_EVIDENCE_BYTES,
    list_settled_producers_readonly,
    producer_hints,
    producer_registry,
    retrieve,
)
from modport.prompts import role_prompt_text
from modport.sdk_workflows import open_modport_workflow_engine, role_coder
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
                ticket_id="development_integrate",
                role="development_integrate",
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

            out = step_development_integrate.fn(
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
            ctx = make_step_context(root, ticket_id="development_integrate", role="development_integrate", base_sha=base_sha)
            c1 = ctx.git.commit_synthetic(base_sha=base_sha, files={"src/Main.java": "unit1\n"}, ticket_id="u1", rev=1)
            c2 = ctx.git.commit_synthetic(base_sha=base_sha, files={"src/Main.java": "unit2\n"}, ticket_id="u2", rev=1)
            with self.assertRaises(GitMergeConflictError):
                ctx.git.merge_commits(base_sha, [c1.head_sha, c2.head_sha])
            clean_ws = root / ".modport/sdk/workspaces/check-base/workspace"
            ctx.git.checkout_workspace(clean_ws, base_sha)
            self.assertEqual("line0\n", (clean_ws / "src/Main.java").read_text(encoding="utf-8"))

    def test_dependent_coder_rework_preserves_downstream_files_and_rogue_conflict_caught_as_owned_paths_violation(self) -> None:
        def real_dev_handlers(**overrides):
            h = registry(overrides=overrides)
            for real_step in ("implementation", "goal_prepare", "development_integrate"):
                h.pop(real_step, None)
            return h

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
                handlers=real_dev_handlers(migration_plan=dep_plan, coder=dep_coder, code_review=review_rework_core),
                isolation_mode="thread",
            )
            req = MigrationRequest("demo", "https://example.invalid/mod.git", "1.20.1", "1.21.1", source_revision="a" * 40, validation_scope="compile_package")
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
                handlers=real_dev_handlers(migration_plan=par_plan, coder=rogue_coder, supervisor=abort_sup),
                isolation_mode="thread",
            )
            done_a = ops_a.run(
                MigrationRequest("demo", "https://example.invalid/mod.git", "1.20.1", "1.21.1", source_revision="a" * 40, validation_scope="compile_package", budget=Budget(execution_max_attempts=1)),
                run_dir=root_a,
                run_id="rogue-1",
            )
            self.assertEqual("failed", done_a.status)
            self.assertIn("modified paths outside owned_paths", json.dumps(done_a.snapshot.get("error")) + json.dumps(sup_incidents))


class CleanupEphemeralContractTests(unittest.TestCase):
    def test_project_cleanup_workspace_accepts_contained_ephemeral_workspace_and_rejects_symlinks_or_outside(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "run"
            ephem = root / ".modport/sdk/.sdk/workspaces/clean-1/workspace"
            ephem.mkdir(parents=True)
            self.assertEqual(ephem, _project_cleanup_workspace(root, ephem))
            outside = base / "outside"
            outside.mkdir()
            with self.assertRaisesRegex(ValueError, "outside isolated Run workspaces"):
                _project_cleanup_workspace(root, outside)
            link = root / "workspaces/link-ws"
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(ephem, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "non-symlink"):
                _project_cleanup_workspace(root, link)

    def test_validate_cleanup_changed_paths_enforces_protected_boundaries(self) -> None:
        allowed = validate_cleanup_changed_paths(
            ["src/Example.java", ".modport/code-cleanup.md", ".modport/final-cleanup.md"],
            protected_paths=["src/frozen/Contract.java"],
        )
        self.assertEqual([".modport/code-cleanup.md", ".modport/final-cleanup.md", "src/Example.java"], allowed)
        for forbidden in (
            ".modport/in/locked-manifest.json",
            ".modport/evidence/test.json",
            ".modport/functional-contract.json",
            "gradle/wrapper/gradle-wrapper.jar",
            "src/frozen/Contract.java",
            "../escape.java",
        ):
            with self.subTest(forbidden=forbidden), self.assertRaises(ValueError):
                validate_cleanup_changed_paths([forbidden], protected_paths=["src/frozen/Contract.java"])

    def test_structured_role_adapter_cleanup_roles_extract_summaries_and_harvest_cleanly(self) -> None:
        with TemporaryDirectory() as tmp:
            root, base_sha = make_run_root(Path(tmp), run_id="r-cleanup", files={"src/Example.java": "class Example {}\n"})
            ctx = make_step_context(root, ticket_id="code_cleanup", role="code_cleanup", base_sha=base_sha)
            ws = ctx.workspace
            (ws / "src/Example.java").write_text("class Example {} // cleaned\n", encoding="utf-8")
            (ws / ".modport").mkdir(parents=True, exist_ok=True)
            (ws / ".modport/code-cleanup.md").write_text("# Code Cleanup\nRemoved dead imports.\n", encoding="utf-8")

            adapter = StructuredRoleAdapter()
            req = RuntimeRequest(
                invocation_id="inv-cc-1",
                agent="code_cleanup",
                config={},
                prompt=role_prompt_text("code_cleanup"),
                input={},
                workspace=ws,
                state_dir=root / ".modport/sdk",
                session_id=None,
                deadline=None,
            )
            out = adapter._finalize_output(req, '{"modified": true, "summary": "Removed dead imports"}')
            self.assertEqual({"modified": True, "summary": "Removed dead imports"}, out)
            _, commit = ctx.git.harvest_and_commit(
                ws,
                base_sha=base_sha,
                ticket_id="code_cleanup",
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

            # Reopen clears target_rework_counts_json and unapplied trip decisions so resume succeeds cleanly
            approve_after_reopen["enabled"] = True
            ops.reopen(root, "fg-cap-1", reason="operator unblocked target")
            resumed = ops.resume(root, "fg-cap-1")
            self.assertEqual("succeeded", resumed.status)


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


if __name__ == "__main__":
    unittest.main()
