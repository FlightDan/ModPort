"""Build evidence, dispatch admission, continuation and recovery boundary tests on Immutable Triad @step + WorkflowEngine."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from dispatcher_sdk import BudgetError
from dispatcher_sdk.workflows import Decision

from modport.build_environment import discover_package_jars
from modport.continuation import continue_from_planner
from modport.handlers import step_acceptance_build, step_client_smoke, step_delivery, step_target_build
from modport.manifest_alignment import align_manifests, extract_jar_manifest
from modport.models import Budget, MigrationRequest
from modport.native_projection import inspect_work_availability_readonly
from modport.operations import MigrationOperations
from modport.sdk_workflows import open_modport_workflow_engine
from modport.shared_environment import shared_environment_layout, storage_root_context
from tests.support.builders import make_run_root, make_step_context
from tests.support.stage_fakes import registry, write_fixture_declared_artifacts


class PackageEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        area = Path(temp.name)
        self.root, self.base_sha = make_run_root(area, files={".gitignore": "build/\n"})
        source = area / "Example.java"
        source.write_text("public class Example {}", encoding="utf-8")
        subprocess.run(["javac", str(source)], check=True)
        self.bytecode = source.with_suffix(".class").read_bytes()
        self.ws = area / "ephemeral-ws"
        self.jar = self.ws / "nested/neoforge/build/libs/examplemod.jar"
        self.jar.parent.mkdir(parents=True, exist_ok=True)
        (self.ws / "gradlew").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.descriptor = '[[mods]]\nmodId="examplemod"\n[[mixins]]\nconfig="/mixins.example.json"\n'
        self.write_jar("{}")

    def write_jar(self, config: str | None, path: Path | None = None) -> None:
        target = path or self.jar
        target.parent.mkdir(parents=True, exist_ok=True)
        with ZipFile(target, "w") as jar:
            if config is not None:
                jar.writestr("mixins.example.json", config)
            jar.writestr("META-INF/neoforge.mods.toml", self.descriptor)
            jar.writestr("Example.class", self.bytecode)

    def test_declared_mixin_with_custom_filename_before_descriptor(self) -> None:
        for config, error in [
            (None, "missing_mixin_config"),
            ("{", "invalid"),
            ('{"package":"net.minecraftforge.mixin"}', "forge_descriptor_remnant_in_jar"),
            ("{}", None),
        ]:
            with self.subTest(config=config):
                self.write_jar(config)
                manifest = extract_jar_manifest(self.jar)
                self.assertEqual(["mixins.example.json"] if config is None else [], manifest["missing_mixin_configs"])
                report = align_manifests({}, {}, manifest)
                self.assertEqual("failed" if error else "passed", report["status"])
                if error:
                    self.assertIn(error, " ".join(report["errors"]))

    def test_nested_project_and_classifier_filter_in_sealed_package_and_delivery(self) -> None:
        for suffix in ("sources", "dev", "slim", "javadoc"):
            self.jar.with_name(f"examplemod-{suffix}.jar").write_bytes(b"ignored")
        for name in (".gradle", ".modport", "toolchains", "node_modules", "run", "runs", "logs", "build"):
            other = self.ws / name / "p/build/libs/unrelated.jar"
            other.parent.mkdir(parents=True, exist_ok=True)
            other.write_bytes(b"ignored")
        (self.ws / "linked").symlink_to(self.jar.parents[2], target_is_directory=True)
        self.jar.with_name("link.jar").symlink_to(self.jar)
        self.assertEqual([self.jar], discover_package_jars(self.ws))

        build_ctx = make_step_context(self.root, ticket_id="build", role="target_build", workspace=self.ws, base_sha=self.base_sha)
        fake_proc = subprocess.CompletedProcess(args=["gradlew"], returncode=0, stdout="BUILD SUCCESSFUL", stderr="")
        with (
            patch("modport.handlers._locked_java_home", return_value=Path("/usr/lib/jvm/java-21")),
            patch("modport.handlers._sandboxed_build_command", return_value=["true"]),
            patch("modport.handlers._exec", return_value=fake_proc),
        ):
            built = step_target_build.fn(
                build_ctx,
                candidate={},
                env={"minecraft_version": "1.21.1"},
                source={"mod_id": "examplemod", "target_minecraft": "1.21.1"},
            )
        self.assertEqual(1, built["jar_count"])
        self.assertEqual("nested/neoforge/build/libs/examplemod.jar", built["primary_jar_rel"])
        pkg_bytes = (self.ws / ".modport/out/packaged-jars.json").read_text(encoding="utf-8")
        align_bytes = (self.ws / ".modport/out/manifest-alignment-report.json").read_text(encoding="utf-8")

        for scope in ("full", "compile_package"):
            deliv_ctx = make_step_context(
                self.root,
                ticket_id=f"delivery-{scope}",
                role="delivery",
                base_sha=self.base_sha,
                input_artifacts={
                    "packaged_jars": (pkg_bytes, ".modport/in/packaged-jars.json"),
                    "manifest_alignment": (align_bytes, ".modport/in/manifest-alignment-report.json"),
                },
            )
            srv = {"status": "passed"} if scope == "full" else None
            cli = {"status": "passed", "reached_title": True} if scope == "full" else None
            delivered = step_delivery.fn(
                deliv_ctx,
                source={"mod_id": "examplemod", "target_minecraft": "1.21.1"},
                env={"minecraft_version": "1.21.1"},
                build=built,
                preflight={"status": "passed"},
                server_probe=srv,
                client_probe=cli,
            )
            self.assertEqual("succeeded" if scope == "full" else "unverified", delivered["status"])
            self.assertEqual(1, len(delivered["jars"]))

    def test_scoped_build_and_both_binary_probe_reports_follow_sealed_jar(self) -> None:
        build_ctx = make_step_context(self.root, ticket_id="build", role="target_build", workspace=self.ws, base_sha=self.base_sha)
        fake_proc = subprocess.CompletedProcess(args=["gradlew"], returncode=0, stdout="BUILD SUCCESSFUL", stderr="")
        with (
            patch("modport.handlers._locked_java_home", return_value=Path("/usr/lib/jvm/java-21")),
            patch("modport.handlers._sandboxed_build_command", return_value=["true"]),
            patch("modport.handlers._exec", return_value=fake_proc),
        ):
            built = step_target_build.fn(
                build_ctx,
                candidate={},
                env={"minecraft_version": "1.21.1"},
                source={"mod_id": "examplemod", "target_minecraft": "1.21.1"},
            )
        pkg_text = (self.ws / ".modport/out/packaged-jars.json").read_text(encoding="utf-8")
        align_text = (self.ws / ".modport/out/manifest-alignment-report.json").read_text(encoding="utf-8")

        # Mutate the unsealed workspace JAR after target_build sealed into BlobStore:
        self.write_jar(None)

        def observe(*_args, binary_classes_dir, **_kwargs):
            self.assertEqual("{}", (binary_classes_dir / "mixins.example.json").read_text(encoding="utf-8"))
            return {"status": "passed", "process_executed": True, "reached_title": True, "runtime_registries": {}}

        srv_ctx = make_step_context(
            self.root,
            ticket_id="acceptance_build",
            role="acceptance_build",
            base_sha=self.base_sha,
            input_artifacts={"packaged_jars": (pkg_text, ".modport/in/packaged-jars.json")},
        )
        with patch("modport.neoforge_probe.run_server_probe", side_effect=observe):
            srv_out = step_acceptance_build.fn(
                srv_ctx,
                preflight={"status": "passed"},
                build=built,
                env={"minecraft_version": "1.21.1"},
                source={"mod_id": "examplemod", "target_minecraft": "1.21.1"},
            )
        self.assertEqual("passed", srv_out["status"])

        cli_ctx = make_step_context(
            self.root,
            ticket_id="client_smoke",
            role="client_smoke",
            base_sha=self.base_sha,
            input_artifacts={"packaged_jars": (pkg_text, ".modport/in/packaged-jars.json")},
        )
        with patch("modport.neoforge_probe.run_client_probe", side_effect=observe):
            cli_out = step_client_smoke.fn(
                cli_ctx,
                server_probe=srv_out,
                build=built,
                env={"minecraft_version": "1.21.1"},
                source={"mod_id": "examplemod", "target_minecraft": "1.21.1"},
            )
        self.assertEqual("passed", cli_out["status"])

        # Poisoning host artifacts/ fixed paths must NOT fool or break delivery consuming sealed BlobStore handles:
        for name in ("manifest-alignment-report.json", "neoforge-server-probe-report.json", "neoforge-client-probe-report.json"):
            (self.root / "artifacts" / name).write_text('{"status":"failed"}', encoding="utf-8")

        deliv_ctx = make_step_context(
            self.root,
            ticket_id="delivery-ok",
            role="delivery",
            base_sha=self.base_sha,
            input_artifacts={
                "packaged_jars": (pkg_text, ".modport/in/packaged-jars.json"),
                "manifest_alignment": (align_text, ".modport/in/manifest-alignment-report.json"),
            },
        )
        delivered = step_delivery.fn(
            deliv_ctx,
            source={"mod_id": "examplemod", "target_minecraft": "1.21.1"},
            env={"minecraft_version": "1.21.1"},
            build=built,
            preflight={"status": "passed"},
            server_probe=srv_out,
            client_probe=cli_out,
        )
        self.assertEqual("passed", delivered["hard_gates_status"])
        self.assertEqual("artifacts/packages/nested/neoforge/build/libs/examplemod.jar", delivered["jars"][0]["relative_path"])

        # A failed sealed manifest_alignment report MUST be rejected by delivery:
        bad_deliv_ctx = make_step_context(
            self.root,
            ticket_id="delivery-bad",
            role="delivery",
            base_sha=self.base_sha,
            input_artifacts={
                "packaged_jars": (pkg_text, ".modport/in/packaged-jars.json"),
                "manifest_alignment": ('{"status":"failed","errors":["missing_mixin_config"]}', ".modport/in/manifest-alignment-report.json"),
            },
        )
        with self.assertRaisesRegex(RuntimeError, "manifest_alignment_failed"):
            step_delivery.fn(
                bad_deliv_ctx,
                source={"mod_id": "examplemod", "target_minecraft": "1.21.1"},
                env={"minecraft_version": "1.21.1"},
                build=built,
                preflight={"status": "passed"},
            )


class WorkflowControlTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.area = Path(temp.name)

    def submit(self, *, budget=None, overrides=None, name="run", scope="compile_package"):
        request = MigrationRequest(
            "example",
            "https://example.invalid/mod.git",
            "1.20.1",
            "1.21.1",
            source_revision="a" * 40,
            validation_scope=scope,
            budget=budget or Budget(),
        )
        ops = MigrationOperations(handlers=registry(overrides=overrides or {}), isolation_mode="thread")
        run = ops.submit(request, run_dir=self.area / name, run_id=name)
        return ops, run

    def test_parallel_dispatch_atomic_budget_and_next_generation_share_budget(self) -> None:
        ops, run = self.submit(budget=Budget(max_agent_assignments=2))
        root = run.run_dir
        engine = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            def charge(_idx: int) -> str:
                engine._charge_run_role_budget(run.run_id)
                return "charged"

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(["charged", "charged"], list(pool.map(charge, range(2))))
            with self.assertRaises(BudgetError):
                engine._charge_run_role_budget(run.run_id)
            engine.store.update_run_status(run.run_id, "failed", error={"type": "BudgetError", "message": "agent_calls exhausted"})
        finally:
            engine.close()

        new = continue_from_planner(ops, root, run.run_id, reason="resume")
        self.assertEqual(2, new.snapshot["application_state"]["agent_assignments"])
        result = ops.execute(new)
        self.assertEqual("failed", result.status)
        self.assertEqual(2, result.snapshot["application_state"]["agent_assignments"])

    def test_agent_and_review_budgets_on_persisted_workflow(self) -> None:
        for assignments, rounds, expected_reviews, expected_status in [
            (0, 0, 0, "failed"),
            (80, 0, 1, "waiting"),
            (80, 1, 2, "succeeded"),
        ]:
            calls: list[int] = []

            def review(ctx, **_kwargs):
                calls.append(ctx.rev)
                if len(calls) == 1:
                    allowed = list((ctx.decision_context or {}).get("allowed_rework_targets") or ())
                    coder_tids = [t["ticket_id"] for t in allowed if t.get("role") == "coder"]
                    target = coder_tids[0] if coder_tids else (allowed[0]["ticket_id"] if allowed else "coder")
                    return Decision.rework(target, instructions="revise")
                return Decision.ok("approved")

            with self.subTest(assignments=assignments, rounds=rounds):
                ops, run = self.submit(
                    name=f"run-{assignments}-{rounds}",
                    overrides={"code_review": review},
                    budget=Budget(max_agent_assignments=assignments, max_rework_rounds=rounds),
                )
                result = ops.execute(run)
                engine = open_modport_workflow_engine(run.run_dir, enable_dbos=False)
                try:
                    self.assertEqual(rounds, engine.store.get_run(run.run_id)["request"]["max_rework_rounds"])
                finally:
                    engine.close()
                self.assertEqual(expected_reviews, len(calls))
                self.assertEqual(
                    expected_reviews,
                    len(result.snapshot["tasks"].get("coder.unit_core", {}).get("attempts", [])),
                )
                if not assignments:
                    self.assertEqual(0, result.snapshot["application_state"]["agent_assignments"])
                self.assertEqual(expected_status, result.status)

    def test_runtime_selection_persists_rotates_and_reaches_acceptance(self) -> None:
        seen: list[Path | None] = []

        def observe(ctx, **_kwargs):
            write_fixture_declared_artifacts(ctx)
            with storage_root_context(self.area):
                env = shared_environment_layout(run.run_dir)
                seen.append(env.environment_root)
            return {"status": "passed", "process_executed": True, "loaded_mods": ["example"], "errors": []}

        ops, run = self.submit(scope="full", overrides={"acceptance_build": observe})
        (run.run_dir / "artifacts/locked-manifest.json").write_text(
            '{"minecraft_version":"1.21.1","neoforge_version":"21.1.1"}', encoding="utf-8"
        )
        ids = []
        for isolate in (True, False, True):
            eng = open_modport_workflow_engine(run.run_dir, enable_dbos=False)
            try:
                eng.store.update_run_status(run.run_id, "failed", error={"type": "Err", "message": "pause"})
            finally:
                eng.close()
            new = continue_from_planner(
                ops, run.run_dir, run.run_id, reason="independent acceptance", isolate_test_runtime=isolate
            )
            selection = json.loads((run.run_dir / "run.json").read_text(encoding="utf-8"))["target_runtime_selection"]
            ids.append(selection["environment_id"])
        self.assertEqual(ids[0], ids[1])
        self.assertNotEqual(ids[1], ids[2])
        self.assertRegex(ids[2], r"^[a-f0-9]{32}$")
        self.assertEqual("succeeded", ops.execute(new).status)
        self.assertEqual([self.area / "test-environments/1.21.1/neoforge-21.1.1/isolated" / ids[2]], seen)

    def register(self, store, uid: str, role: str, key: str | None = None) -> str:
        tid = f"root/{role}" if key is None else f"root/{role}[{key}]"
        store.register_or_invalidate_ticket(
            run_id=uid, ticket_id=tid, scope_path="root", role=role,
            instance_key=key, kind="role", reworkable=True, owner_loop_key=None,
            input_digest=tid, input_lineage=[], payload={"args": [], "kwargs": {}},
        )
        return tid

    def test_recovery_only_cancels_interrupted_research_on_request(self) -> None:
        for cancel in (False, True):
            ops, run = self.submit(name=f"recover-{cancel}")
            uid = run.run_id
            engine = open_modport_workflow_engine(run.run_dir, enable_dbos=False)
            try:
                for role in ("background", "skill_lookup", "coder", "mod_scan"):
                    tid = self.register(engine.store, uid, role)
                    if role != "mod_scan":
                        engine.store.claim_ticket_for_execution(uid, tid, 1)
                    if role == "skill_lookup":
                        engine.store.set_ticket_state(uid, tid, "supervising")
                ops.recover(run.run_dir, uid, cancel_interrupted_research=cancel)
                for row in engine.store.list_tickets(uid):
                    cancelled = cancel and row["role"] in {"background", "skill_lookup"}
                    self.assertEqual("cancelled" if cancelled else "pending", row["state"])
                    self.assertEqual(not cancelled, engine.store.claim_ticket_for_execution(uid, row["ticket_id"], 1))
                events = [e for e in engine.store.trace_events(uid) if e["event_type"] == "interrupted_research_cancelled"]
                self.assertEqual(2 if cancel else 0, len(events))
            finally:
                engine.close()

    def test_status_prioritizes_active_and_reports_counts_on_both_views(self) -> None:
        ops, run = self.submit()
        engine = open_modport_workflow_engine(run.run_dir, enable_dbos=False)
        try:
            for n in range(201):
                tid = self.register(engine.store, run.run_id, "coder", f"unit-{n:03}")
            engine.store.claim_ticket_for_execution(run.run_id, tid, 1)
            for detail in (True, False):
                summary = ops.status(run.run_dir, run.run_id, detail=detail).snapshot["status_summary"]
                self.assertEqual(["coder.unit-200"], summary["current_wait"]["active_task_ids"])
                for view in (summary, summary["current_wait"]):
                    self.assertTrue(view["summaries_truncated"])
                    self.assertFalse(view["complete"])
                    self.assertEqual((1, 200), (view["active_task_count"], view["planned_task_count"]))
            for limit in (0, 200, 201):
                report = inspect_work_availability_readonly(run.run_dir, run.run_id, sample_limit=limit)
                self.assertEqual(limit < 201, report.summaries_truncated)
                self.assertEqual(limit, len(report.summaries))
            summary_default = ops.status(run.run_dir, run.run_id).snapshot["status_summary"]
            self.assertEqual(["coder.unit-200"], [r["task_id"] for r in summary_default["active_tasks"]])
            self.assertEqual(1, summary_default["availability"]["active_leases"])
        finally:
            engine.close()

    def test_real_source_handoff_verification_roundtrip_unexecuted_probe_rejection_and_local_export_prune(self) -> None:
        from modport.artifact_handoff import prepare_handoff
        from modport.desktop_local_source import export_verified_tree_to_local_workspace

        # 1. Local direct export prunes deleted Forge files while preserving .git
        local_ws = self.area / "direct-forge-mod"
        (local_ws / ".git").mkdir(parents=True)
        (local_ws / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (local_ws / "src/main/resources/META-INF").mkdir(parents=True)
        (local_ws / "src/main/resources/META-INF/mods.toml").write_text("legacy", encoding="utf-8")
        (local_ws / "src/main/java/old").mkdir(parents=True)
        (local_ws / "src/main/java/old/OldForge.java").write_text("class OldForge {}", encoding="utf-8")
        verified_ws = self.area / "verified-ephem"
        (verified_ws / "src/main/resources/META-INF").mkdir(parents=True)
        (verified_ws / "src/main/resources/META-INF/neoforge.mods.toml").write_text('[[mods]]\nmodId="demo"\n', encoding="utf-8")
        sync = export_verified_tree_to_local_workspace(verified_ws, {"mode": "direct", "path": str(local_ws), "original_path": str(local_ws)})
        self.assertEqual(2, sync["removed_files"])
        self.assertFalse((local_ws / "src/main/resources/META-INF/mods.toml").exists())
        self.assertFalse((local_ws / "src/main/java/old/OldForge.java").exists())
        self.assertTrue((local_ws / ".git/HEAD").is_file())

        # 2. Unexecuted target probes (process_executed=False) must NEVER be counted as passed
        java_src = self.area / "DemoMod.java"
        java_src.write_text("public class DemoMod {}", encoding="utf-8")
        subprocess.run(["javac", str(java_src)], check=True)
        cls_bytes = java_src.with_suffix(".class").read_bytes()
        r_f, b_sha = make_run_root(self.area / "probe-root", files={"src/main/resources/META-INF/neoforge.mods.toml": '[[mods]]\nmodId="demo"\n'})
        jar_f = self.area / "demo-probe.jar"
        with ZipFile(jar_f, "w") as z:
            z.writestr("META-INF/neoforge.mods.toml", '[[mods]]\nmodId="demo"\n')
            z.writestr("DemoMod.class", cls_bytes)
        c0 = make_step_context(r_f, ticket_id="a0", role="acceptance_build", base_sha=b_sha)
        jh = c0.blobs.put_file(jar_f, name="j0", source_path="build/libs/demo.jar")
        pkg = json.dumps({"jars": [{"name": "demo.jar", "relative_path": "build/libs/demo.jar", "size_bytes": 10, "blob_handle": jh.to_dict()}]})
        srv_ctx = make_step_context(r_f, ticket_id="a1", role="acceptance_build", base_sha=b_sha, input_artifacts={"packaged_jars": (pkg, ".modport/in/packaged-jars.json")})
        with patch("modport.neoforge_probe.run_server_probe", return_value={"status": "passed", "process_executed": False, "runtime_registries": {}}):
            with self.assertRaisesRegex(RuntimeError, "server_probe_not_executed"):
                step_acceptance_build.fn(srv_ctx, preflight={"status": "passed"}, build={}, env={"minecraft_version": "1.21.1"}, source={"mod_id": "demo", "target_minecraft": "1.21.1"})
        cli_ctx = make_step_context(r_f, ticket_id="c1", role="client_smoke", base_sha=b_sha, input_artifacts={"packaged_jars": (pkg, ".modport/in/packaged-jars.json")})
        with patch("modport.neoforge_probe.run_client_probe", return_value={"status": "passed", "process_executed": False, "reached_title": True}):
            with self.assertRaisesRegex(RuntimeError, "client_probe_not_executed"):
                step_client_smoke.fn(cli_ctx, server_probe={"status": "passed"}, build={}, env={"minecraft_version": "1.21.1"}, source={"mod_id": "demo", "target_minecraft": "1.21.1"})

        # 3. Real step_source -> compile_package delivery -> prepare_handoff -> artifact_verification roundtrip
        src_repo = self.area / "upstream-repo"
        src_repo.mkdir()
        subprocess.run(["git", "-C", str(src_repo), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(src_repo), "config", "user.email", "a@b.c"], check=True)
        subprocess.run(["git", "-C", str(src_repo), "config", "user.name", "A"], check=True)
        (src_repo / "src/main/resources/META-INF").mkdir(parents=True)
        (src_repo / "src/main/resources/META-INF/neoforge.mods.toml").write_text('[[mods]]\nmodId="demo"\n', encoding="utf-8")
        (src_repo / "gradlew").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(src_repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(src_repo), "commit", "-m", "init"], check=True, capture_output=True)
        rev = subprocess.run(["git", "-C", str(src_repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

        def build_jar(ctx, **_kw):
            ws = ctx.workspace
            jp = ws / "build/libs/demo-1.0.jar"
            jp.parent.mkdir(parents=True, exist_ok=True)
            with ZipFile(jp, "w") as z:
                z.writestr("META-INF/neoforge.mods.toml", '[[mods]]\nmodId="demo"\n')
                z.writestr("DemoMod.class", cls_bytes)
            bh = ctx.blobs.put_file(jp, name="packaged_jar_0", source_path="build/libs/demo-1.0.jar")
            out_dir = ws / ".modport/out"
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "primary-mod.jar").write_bytes(jp.read_bytes())
            (out_dir / "packaged-jars.json").write_text(json.dumps({"schema_version": 1, "primary_jar_rel": "build/libs/demo-1.0.jar", "jars": [{"name": "demo-1.0.jar", "relative_path": "build/libs/demo-1.0.jar", "size_bytes": jp.stat().st_size, "blob_handle": bh.to_dict()}]}), encoding="utf-8")
            (out_dir / "manifest-alignment-report.json").write_text('{"status":"passed","errors":[]}', encoding="utf-8")
            (out_dir / "target-build.log").write_text("BUILD SUCCESSFUL\n", encoding="utf-8")
            return {"status": "passed", "primary_jar_rel": "build/libs/demo-1.0.jar", "jar_count": 1, "alignment_status": "passed"}

        h = registry(overrides={"target_build": build_jar})
        h.pop("source", None)
        h.pop("delivery", None)
        src_ops = MigrationOperations(handlers=h, isolation_mode="thread")
        src_run_dir = self.area / "src-run"
        done = src_ops.run(
            MigrationRequest("demo", src_repo.as_uri(), "1.20.1", "1.21.1", source_revision=rev, validation_scope="compile_package"),
            run_dir=src_run_dir,
            run_id="handoff-src",
        )
        self.assertEqual("succeeded", done.status)
        handoff_dir = self.area / "handoff-pkg"
        manifest = prepare_handoff(src_run_dir, handoff_dir, ["artifacts/delivery-report.json", "artifacts/packages/build/libs/demo-1.0.jar"])
        self.assertEqual(rev, manifest["source"]["source_commit"])

        av_h = registry()
        for real_av in ("source", "artifact_test_execute", "artifact_test_report"):
            av_h.pop(real_av, None)
        av_ops = MigrationOperations(handlers=av_h, isolation_mode="thread")
        av_sub = av_ops.submit(
            MigrationRequest("demo", src_repo.as_uri(), "1.20.1", "1.21.1", source_revision=rev, workflow_mode="artifact_verification"),
            run_dir=self.area / "av-run",
            run_id="handoff-av",
            artifact_handoff=handoff_dir,
        )
        ok_p = {"status": "passed", "process_executed": True, "reached_title": True, "errors": [], "runtime_registries": {}}
        with patch("modport.neoforge_probe.run_server_probe", return_value=ok_p), patch("modport.neoforge_probe.run_client_probe", return_value=ok_p):
            self.assertEqual("succeeded", av_ops.execute(av_sub).status)


class DesktopInstallationTests(unittest.TestCase):
    @staticmethod
    def wheel(directory: Path, name: str, requires: list[str], module: str) -> Path:
        stem = name.replace("-", "_")
        meta = f"{stem}-1.0.dist-info"
        path = directory / f"{stem}-1.0-py3-none-any.whl"
        files = {
            f"{stem}/__init__.py": module,
            f"{meta}/METADATA": (
                f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n"
                + "".join(f"Requires-Dist: {r}\n" for r in requires)
            ),
            f"{meta}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        }
        files[f"{meta}/RECORD"] = "".join(f"{f},,\n" for f in [*files, f"{meta}/RECORD"])
        with ZipFile(path, "w") as archive:
            for member, content in files.items():
                archive.writestr(member, content)
        return path

    def test_offline_sdk_transitive_dependency_and_clean_backend_smoke(self) -> None:
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        with patch.object(sys, "path", [str(scripts), *sys.path]):
            from build_desktop import extract_sdk_wheel, smoke_backend
        with TemporaryDirectory() as raw:
            area = Path(raw)
            wheelhouse = area / "wheels"
            wheelhouse.mkdir()
            sdk = self.wheel(wheelhouse, "dispatcher-sdk", ["sample-middle==1.0"], "import sample_middle\n")
            self.wheel(wheelhouse, "sample-middle", ["sample-leaf==1.0"], "import sample_leaf\n")
            self.wheel(wheelhouse, "sample-leaf", [], "")
            runtime = area / "runtime"
            backend = runtime / "modport/desktop_service.py"
            backend.parent.mkdir(parents=True)
            (backend.parent / "__init__.py").touch()
            backend.write_text("import dispatcher_sdk\ndef main(): pass\n", encoding="utf-8")
            extract_sdk_wheel(sdk, runtime, "1.0", wheelhouse=wheelhouse)
            smoke_backend(Path(sys.executable), runtime)
            (runtime / "sample_leaf").rename(runtime / "removed_leaf")
            with self.assertRaises(subprocess.CalledProcessError):
                smoke_backend(Path(sys.executable), runtime)
            for target, tag in (("windows", "x86_64-pc-windows-msvc"), ("linux", "x86_64-unknown-linux-gnu")):
                with patch("build_desktop.subprocess.run") as install:
                    extract_sdk_wheel(sdk, runtime, "1.0", platform=target, python_version="3.99", wheelhouse=wheelhouse)
                args = install.call_args.args[0]
                self.assertIn(tag, args)
                self.assertIn("3.99", args)
                self.assertIn("--no-index", args)

    def test_install_guides_build_matching_sdk_wheel_before_install(self) -> None:
        root = Path(__file__).resolve().parents[1]
        for name, count in [("README.md", 2), ("README.en.md", 2), ("docs/BUILDING.md", 1)]:
            content = (root / name).read_text(encoding="utf-8")
            sections = re.findall(r"```[^\n]*\n(.*?)\n```", content, re.S)
            installs = [s for s in sections if "pip install ./dispatcher_sdk-" in s]
            self.assertEqual(count, len(installs), name)
            for section in installs:
                clone = section.index("--branch v0.9.0.dev1 https://github.com/FlightDan/dispatcher-sdk.git dispatcher-sdk")
                build = section.index("pip wheel --no-deps ./dispatcher-sdk -w .")
                install = section.index("pip install ./dispatcher_sdk-0.9.0.dev1-py3-none-any.whl")
                self.assertLess(clone, build)
                self.assertLess(build, install)


if __name__ == "__main__":
    unittest.main()
