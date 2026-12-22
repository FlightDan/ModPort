"""Tests for version-adaptive probe contract, negative-control fixtures, cache, locking, and parallel subworkflow."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from dispatcher_sdk.workflows import StepContext

from modport.build_environment import ensure_locked_mdk_materialized, step_environment
from modport.models import Budget, LockedManifest, MigrationRequest
from modport.neoforge_probe import (
    PROBE_CLIENT_JAVA,
    PROBE_MODS_TOML,
    PROBE_SERVER_JAVA,
    scan_log_resource_errors,
    stage_probe_support,
)
from modport.operations import MigrationOperations, build_native_request_envelope
from modport.probe_cache import probe_cache_location, publish_cached_probe, read_cached_probe
from modport.probe_contract import (
    MAX_PROBE_ADAPT_ATTEMPTS,
    is_mc_26_neoforge_target,
    probe_contract_document,
    validate_probe_report_against_contract,
    validate_probe_source_tree,
)
from modport.probe_fixtures import (
    MISSING_MOD_CONTROL_ID,
    NEGCTRL_MOD_ID,
    build_negctrl_init_fragment,
    expected_negative_control_assertions,
    negative_control_fixture_files,
    stage_negative_control_fixture,
)
from modport.probe_lifecycle import (
    lock_probe_files,
    locked_probe_dir,
    prepare_mdk_probe_workspace,
    step_probe_prepare,
    validate_probe_candidate,
)
from modport.sdk_workflows import modport_migration_workflow, open_modport_workflow_engine
from modport.workflow import WorkflowDefinition, validate_frozen_definition
from tests.support.builders import make_run_root, make_step_context
from tests.support.stage_fakes import registry, write_fixture_declared_artifacts
from tests.test_probes_and_manifest_alignment import _find_cached_26_x_toolchain


def _valid_26_probe_files() -> dict[str, str]:
    return {
        "src/modport/probe/ModPortProbeMod.java": PROBE_SERVER_JAVA,
        "src/modport/probe/ModPortProbeClient.java": PROBE_CLIENT_JAVA,
        "resources/META-INF/neoforge.mods.toml": PROBE_MODS_TOML,
    }


def _baseline_report(side: str, *, loaded_mods: list[str] | None = None) -> dict:
    regs = {
        "block": [],
        "item": [],
        "block_entity_type": [],
        "entity_type": [],
        "menu": [],
        "creative_mode_tab": [],
        "recipe_type": [],
        "recipe_serializer": [],
        "data_component_type": [],
        "sound_event": [],
        "fluid": [],
    }
    if side == "server":
        counts = {
            "blocks": 1,
            "block_entities": 0,
            "block_entity_roundtrips": 0,
            "items": 1,
            "creative_tabs": 1,
            "network_payloads": 0,
            "network_codec_roundtrips": 0,
        }
    else:
        counts = {
            "items": 1,
            "creative_tabs": 1,
            "menus": 0,
            "screens_laid_out": 0,
        }
    return {
        "status": "passed",
        "reached_title": side == "client",
        "loaded_mods": list(loaded_mods if loaded_mods is not None else ["examplemod"]),
        "missing_mods": [],
        "runtime_registries": regs,
        "exercised_counts": counts,
        "errors": [],
    }


class ProbeContractAndFixtureTests(unittest.TestCase):
    def test_mc_26_target_detection_and_contract_document(self) -> None:
        self.assertTrue(is_mc_26_neoforge_target("neoforge", "26.1"))
        self.assertTrue(is_mc_26_neoforge_target("neoforge", "26.3"))
        self.assertTrue(is_mc_26_neoforge_target("neoforge", "26.4"))
        self.assertFalse(is_mc_26_neoforge_target("neoforge", "1.21.1"))
        self.assertFalse(is_mc_26_neoforge_target("fabric", "26.4"))
        self.assertFalse(is_mc_26_neoforge_target("forge", "1.20.1"))

        doc = probe_contract_document("neoforge", "26.4", loader_version="26.4.0.19-beta")
        self.assertEqual("modport_probe", doc["probe_mod_id"])
        self.assertIn("src/modport/probe/ModPortProbeClient.java", doc["required_files"])
        self.assertIn("screens_laid_out", doc["client_required_exercised_counts"])
        self.assertIn("network_codec_roundtrips", doc["server_required_exercised_counts"])

    def test_static_source_tree_accepts_host_templates_and_rejects_weakened_or_bypassed_sources(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "good"
            for rel, txt in _valid_26_probe_files().items():
                p = good / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(txt, encoding="utf-8")
            self.assertEqual([], validate_probe_source_tree(good, target_loader="neoforge"))

            # Bypassing status check with hardcoded status='passed' must be rejected
            bypass = root / "bypass"
            for rel, txt in _valid_26_probe_files().items():
                p = bypass / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                if rel.endswith("ModPortProbeMod.java"):
                    txt = txt + '\n// bypass: "status":"passed"\n'
                p.write_text(txt, encoding="utf-8")
            errs = validate_probe_source_tree(bypass, target_loader="neoforge")
            self.assertTrue(any("hardcode status='passed'" in e for e in errs), errs)

            # Removing modport.probe.nonce read must be rejected
            no_nonce = root / "no_nonce"
            for rel, txt in _valid_26_probe_files().items():
                p = no_nonce / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(txt.replace("modport.probe.nonce", "ignored.prop"), encoding="utf-8")
            errs2 = validate_probe_source_tree(no_nonce, target_loader="neoforge")
            self.assertTrue(any("modport.probe.nonce" in e for e in errs2), errs2)

    def test_report_contract_grading_rejects_missing_checks_and_undetected_negative_controls(self) -> None:
        base_srv = _baseline_report("server")
        self.assertEqual(
            [],
            validate_probe_report_against_contract(
                base_srv,
                side="server",
                expected_mods=["examplemod"],
                target_loader="neoforge",
                target_minecraft="26.4",
                expect_pass=True,
            ),
        )

        # Client report that did not reach title must fail
        bad_cli = _baseline_report("client")
        bad_cli["reached_title"] = False
        errs = validate_probe_report_against_contract(
            bad_cli,
            side="client",
            expected_mods=["examplemod"],
            target_loader="neoforge",
            target_minecraft="26.4",
            expect_pass=True,
        )
        self.assertTrue(any("TitleScreen" in e for e in errs), errs)

        # Missing-mod negative control: passing falsely must be rejected
        false_pass = _baseline_report("server")
        errs_miss = validate_probe_report_against_contract(
            false_pass,
            side="server",
            expected_mods=["examplemod", MISSING_MOD_CONTROL_ID],
            target_loader="neoforge",
            target_minecraft="26.4",
            expect_pass=False,
            expected_missing_mods=[MISSING_MOD_CONTROL_ID],
        )
        self.assertTrue(any("falsely reported" in e for e in errs_miss), errs_miss)
        self.assertTrue(any(MISSING_MOD_CONTROL_ID in e for e in errs_miss), errs_miss)

        # Faulty fixture client negative control: must detect all 3 planted defects & exercise >=2 menus, >=1 screen
        cli_expect = expected_negative_control_assertions(side="client")
        neg_cli = _baseline_report("client", loaded_mods=["examplemod", NEGCTRL_MOD_ID])
        neg_cli["status"] = "failed"
        neg_cli["exercised_counts"]["menus"] = 2
        neg_cli["exercised_counts"]["screens_laid_out"] = 1
        neg_cli["errors"] = [
            "menu:modport_negctrl:unbound_menu (screen_binding): IllegalStateException: no screen",
            "menu_screen:modport_negctrl:broken_screen_menu (widget_overlap): IllegalStateException: overlap",
            "menu_screen:modport_negctrl:broken_screen_menu (render_smoke): IllegalStateException: negctrl_render_failure",
        ]
        self.assertEqual(
            [],
            validate_probe_report_against_contract(
                neg_cli,
                side="client",
                expected_mods=["examplemod", NEGCTRL_MOD_ID],
                target_loader="neoforge",
                target_minecraft="26.4",
                expect_pass=False,
                expected_error_pairs=cli_expect["expected_error_pairs"],
                min_exercised=cli_expect["min_exercised"],
            ),
        )

        # Dropping render_smoke detection must be rejected
        weakened = dict(neg_cli)
        weakened["errors"] = neg_cli["errors"][:2]
        errs_weak = validate_probe_report_against_contract(
            weakened,
            side="client",
            expected_mods=["examplemod", NEGCTRL_MOD_ID],
            target_loader="neoforge",
            target_minecraft="26.4",
            expect_pass=False,
            expected_error_pairs=cli_expect["expected_error_pairs"],
            min_exercised=cli_expect["min_exercised"],
        )
        self.assertTrue(any("render_smoke" in e for e in errs_weak), errs_weak)

    def test_negative_control_fixture_staging_and_init_fragment(self) -> None:
        self.assertIsNotNone(negative_control_fixture_files(target_loader="neoforge", target_minecraft="26.4"))
        self.assertIsNotNone(negative_control_fixture_files(target_loader="neoforge", target_minecraft="26.1"))
        self.assertIsNone(negative_control_fixture_files(target_loader="neoforge", target_minecraft="1.21.1"))
        self.assertIsNone(negative_control_fixture_files(target_loader="fabric", target_minecraft="26.4"))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            staged = stage_negative_control_fixture(root, "exec-1", target_loader="neoforge", target_minecraft="26.4")
            assert staged is not None
            frag = build_negctrl_init_fragment(
                side="client",
                sandbox_src_dir=staged["sandbox_src_dir"],
                sandbox_resources_dir=staged["sandbox_resources_dir"],
                target_loader="neoforge",
            )
            self.assertIn("compileModportNegctrlJava", frag)
            self.assertIn("modport-negctrl.jar", frag)


class ProbeCacheAndLockTests(unittest.TestCase):
    def test_cross_run_probe_cache_keyed_by_loader_mc_and_loader_version(self) -> None:
        with TemporaryDirectory() as tmp:
            cache_root = Path(tmp) / "probe-cache"
            files = _valid_26_probe_files()
            self.assertIsNone(read_cached_probe("neoforge", "26.4", "26.4.0.19-beta", cache_root=cache_root))
            pub = publish_cached_probe(
                "neoforge",
                "26.4",
                "26.4.0.19-beta",
                files,
                validation_report={"status": "passed", "phase": "completed", "unverified_checks": []},
                source="host_template",
                cache_root=cache_root,
            )
            self.assertEqual(probe_cache_location("neoforge", "26.4", "26.4.0.19-beta", cache_root=cache_root), pub)
            hit = read_cached_probe("neoforge", "26.4", "26.4.0.19-beta", cache_root=cache_root)
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(files, hit["files"])
            # Different loader version or MC version misses cache
            self.assertIsNone(read_cached_probe("neoforge", "26.4", "26.4.0.20-beta", cache_root=cache_root))
            self.assertIsNone(read_cached_probe("neoforge", "26.3", "26.4.0.19-beta", cache_root=cache_root))

    def test_lock_probe_files_enforces_readonly_and_stage_probe_support_prefers_locked(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Before locking, stage_probe_support falls back to host template
            before = stage_probe_support(root, "exec-before", target_loader="neoforge", target_minecraft="26.4")
            self.assertEqual("template", before["probe_source"])

            files = _valid_26_probe_files()
            marker = "// locked-probe-sentinel-comment\n"
            files["src/modport/probe/ModPortProbeClient.java"] = marker + files["src/modport/probe/ModPortProbeClient.java"]
            locked = lock_probe_files(root, files, target_loader="neoforge", metadata={"source": "probe_adapter"})
            self.assertEqual(locked_probe_dir(root), locked)
            mode = (locked / "src/modport/probe/ModPortProbeClient.java").stat().st_mode
            self.assertEqual(0, mode & 0o222)

            after = stage_probe_support(root, "exec-after", target_loader="neoforge", target_minecraft="26.4")
            self.assertEqual("locked", after["probe_source"])
            staged_client = (Path(after["host_dir"]) / "src/modport/probe/ModPortProbeClient.java").read_text(encoding="utf-8")
            self.assertTrue(staged_client.startswith(marker))


class ProbeLifecycleValidationTests(unittest.TestCase):
    def _make_mdk_run(self, base: Path, *, mc: str = "26.4", loader: str = "neoforge", loader_ver: str = "26.4.0.19-beta") -> tuple[Path, LockedManifest]:
        root, _ = make_run_root(base, run_id="run-probe-val")
        mdk = root / "toolchains" / "mdk"
        mdk.mkdir(parents=True, exist_ok=True)
        (mdk / "gradlew").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (mdk / "gradlew").chmod(0o755)
        (mdk / "gradle.properties").write_text(f"minecraft_version={mc}\nneo_version={loader_ver}\nmod_id=examplemod\n", encoding="utf-8")
        req = MigrationRequest("demo", "https://example.invalid/demo.git", "1.21.1", mc, target_loader=loader, target_loader_version=loader_ver)
        manifest = LockedManifest(req, loader_ver, minecraft_version=mc, target_loader=loader, loader_version=loader_ver)
        return root, manifest

    def test_validate_probe_candidate_passes_full_baseline_and_negative_controls(self) -> None:
        with TemporaryDirectory() as tmp:
            root, manifest = self._make_mdk_run(Path(tmp))
            files = _valid_26_probe_files()

            def fake_server(r, ws, *, mod_ids=(), **kw):
                del r, ws, kw
                if MISSING_MOD_CONTROL_ID in mod_ids:
                    rep = _baseline_report("server")
                    rep["status"] = "failed"
                    rep["missing_mods"] = [MISSING_MOD_CONTROL_ID]
                    return rep
                if NEGCTRL_MOD_ID in mod_ids:
                    rep = _baseline_report("server", loaded_mods=["examplemod", NEGCTRL_MOD_ID])
                    rep["status"] = "failed"
                    rep["exercised_counts"]["block_entities"] = 1
                    rep["exercised_counts"]["items"] = 1
                    rep["errors"] = [
                        "block_entity_type:modport_negctrl:orphan_be (valid_blocks): IllegalStateException: none",
                        "item:modport_negctrl:broken_item (instantiate): IllegalStateException: negctrl_item_failure",
                    ]
                    return rep
                return _baseline_report("server")

            def fake_client(r, ws, *, mod_ids=(), **kw):
                del r, ws, kw
                if NEGCTRL_MOD_ID in mod_ids:
                    rep = _baseline_report("client", loaded_mods=["examplemod", NEGCTRL_MOD_ID])
                    rep["status"] = "failed"
                    rep["exercised_counts"]["menus"] = 2
                    rep["exercised_counts"]["screens_laid_out"] = 1
                    rep["errors"] = [
                        "menu:modport_negctrl:unbound_menu (screen_binding): IllegalStateException: none",
                        "menu_screen:modport_negctrl:broken_screen_menu (widget_overlap): IllegalStateException: overlap",
                        "menu_screen:modport_negctrl:broken_screen_menu (render_smoke): IllegalStateException: negctrl_render_failure",
                    ]
                    return rep
                return _baseline_report("client")

            with (
                patch("modport.probe_lifecycle.compile_probe_against_mdk", return_value={"status": "passed", "exit_code": 0}),
                patch("modport.probe_lifecycle.compile_negctrl_against_mdk", return_value=({"sandbox_src_dir": "/s", "sandbox_resources_dir": "/r"}, {"status": "passed"})),
                patch("modport.probe_lifecycle.run_server_probe", side_effect=fake_server),
                patch("modport.probe_lifecycle.run_client_probe", side_effect=fake_client),
            ):
                res = validate_probe_candidate(root, files, manifest=manifest, execution_id="val-1")
            self.assertEqual("passed", res["status"], res)
            self.assertEqual([], res["unverified_checks"])
            self.assertEqual("passed", res["checks"]["negative_control_missing_mod"]["status"])
            self.assertEqual("passed", res["checks"]["negative_control_server_fixture"]["status"])
            self.assertEqual("passed", res["checks"]["negative_control_client_fixture"]["status"])

    def test_validate_probe_candidate_marks_incompatible_host_fixture_unverified_not_passed(self) -> None:
        with TemporaryDirectory() as tmp:
            root, manifest = self._make_mdk_run(Path(tmp), mc="1.21.1", loader="neoforge", loader_ver="21.1.220")
            files = _valid_26_probe_files()

            def fake_server(r, ws, *, mod_ids=(), **kw):
                del r, ws, kw
                if MISSING_MOD_CONTROL_ID in mod_ids:
                    rep = _baseline_report("server")
                    rep["status"] = "failed"
                    rep["missing_mods"] = [MISSING_MOD_CONTROL_ID]
                    return rep
                return _baseline_report("server")

            with (
                patch("modport.probe_lifecycle.compile_probe_against_mdk", return_value={"status": "passed", "exit_code": 0}),
                patch("modport.probe_lifecycle.run_server_probe", side_effect=fake_server),
                patch("modport.probe_lifecycle.run_client_probe", return_value=_baseline_report("client")),
            ):
                res = validate_probe_candidate(root, files, manifest=manifest, execution_id="val-121")
            self.assertEqual("passed", res["status"], res)
            self.assertIn("negative_control_faulty_fixture", res["unverified_checks"])
            self.assertEqual("unverified", res["checks"]["negative_control_faulty_fixture"]["status"])

    def test_probe_prepare_non_26_requests_authoring_and_26_tries_host_template(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, manifest_121 = self._make_mdk_run(base / "r1", mc="1.21.1", loader="neoforge", loader_ver="21.1.220")
            ctx = make_step_context(root, ticket_id="probe-prep-121", role="probe_prepare")
            (ctx.workspace / ".modport/in").mkdir(parents=True, exist_ok=True)
            (ctx.workspace / ".modport/in/locked-manifest.json").write_text(
                json.dumps(manifest_121.to_dict()), encoding="utf-8"
            )
            with patch("modport.probe_lifecycle.read_cached_probe", return_value=None):
                out_121 = step_probe_prepare(
                    ctx,
                    env={"minecraft_version": "1.21.1", "neoforge_version": "21.1.220", "target_loader": "neoforge"},
                    source={"target_loader": "neoforge", "target_minecraft": "1.21.1"},
                )
            self.assertTrue(out_121["needs_adapt"])
            self.assertEqual("author_required", out_121["source"])

            root2, manifest_264 = self._make_mdk_run(base / "r2", mc="26.4", loader="neoforge", loader_ver="26.4.0.19-beta")
            ctx2 = make_step_context(root2, ticket_id="probe-prep-264", role="probe_prepare")
            (ctx2.workspace / ".modport/in").mkdir(parents=True, exist_ok=True)
            (ctx2.workspace / ".modport/in/locked-manifest.json").write_text(
                json.dumps(manifest_264.to_dict()), encoding="utf-8"
            )
            with (
                patch("modport.probe_lifecycle.read_cached_probe", return_value=None),
                patch("modport.probe_lifecycle.publish_cached_probe") as mock_pub,
                patch("modport.probe_lifecycle.validate_probe_candidate", return_value={"status": "passed", "phase": "completed", "errors": [], "unverified_checks": []}),
            ):
                out_264 = step_probe_prepare(
                    ctx2,
                    env={"minecraft_version": "26.4", "neoforge_version": "26.4.0.19-beta", "target_loader": "neoforge"},
                    source={"target_loader": "neoforge", "target_minecraft": "26.4"},
                )
            self.assertFalse(out_264["needs_adapt"])
            self.assertEqual("host_template", out_264["source"])
            mock_pub.assert_called_once()

    def test_structured_role_adapter_packs_probe_dir_and_rejects_missing_probe_files(self) -> None:
        from dispatcher_sdk.agents.ports import RuntimeRequest
        from dispatcher_sdk.core.errors import AdapterError
        from modport.agent_runtime import StructuredRoleAdapter

        adapter = StructuredRoleAdapter()
        with TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            (ws / ".modport/in").mkdir(parents=True, exist_ok=True)
            (ws / ".modport/in/probe-contract.json").write_text(
                json.dumps(probe_contract_document("neoforge", "26.4")), encoding="utf-8"
            )
            req = RuntimeRequest(
                invocation_id="inv-1",
                agent="probe_adapter",
                config={},
                prompt="",
                input={"prep": {"target_loader": "neoforge"}},
                workspace=str(ws),
                state_dir=tmp,
                session_id="sess:probe_adapter",
                deadline=None,
            )
            with self.assertRaises(AdapterError) as cm:
                adapter._finalize_output(req, "{}")
            self.assertEqual("missing_probe_artifact", cm.exception.code)

            for rel, content in _valid_26_probe_files().items():
                p = ws / "probe" / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            out = adapter._finalize_output(req, '{"summary": "adapted for 26.4"}')
            self.assertEqual("submitted", out["status"])
            self.assertEqual("neoforge", out["target_loader"])
            bundle = json.loads((ws / ".modport/out/probe-candidate-bundle.json").read_text(encoding="utf-8"))
            self.assertEqual(set(_valid_26_probe_files()), set(bundle["files"]))

    def test_validate_probe_candidate_classifies_sandbox_and_cache_failures_as_host_blocker(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, manifest = self._make_mdk_run(base / "r-cache")
            files = _valid_26_probe_files()
            srv_log = root / "logs" / "srv-perm.log"
            srv_log.parent.mkdir(parents=True, exist_ok=True)
            srv_log.write_text(
                'File "gradle-launch.py", line 138, in command\n'
                "PermissionError: [WinError 5] Access is denied: 'cache\\\\build\\\\outer'\n",
                encoding="utf-8",
            )
            srv_fail = {
                "status": "failed",
                "error_code": "neoforge_server_probe_failed",
                "process_executed": True,
                "loaded_mods": [],
                "log_path": str(srv_log),
            }
            with (
                patch("modport.probe_lifecycle.compile_probe_against_mdk", return_value={"status": "passed", "exit_code": 0}),
                patch("modport.probe_lifecycle.run_server_probe", return_value=srv_fail),
            ):
                res = validate_probe_candidate(root, files, manifest=manifest, execution_id="val-perm")
            self.assertEqual("failed", res["status"])
            self.assertEqual("build_sandbox_unavailable", res["phase"])

            ctx = make_step_context(root, ticket_id="probe-prep-host", role="probe_prepare")
            (ctx.workspace / ".modport/in").mkdir(parents=True, exist_ok=True)
            (ctx.workspace / ".modport/in/locked-manifest.json").write_text(
                json.dumps(manifest.to_dict()), encoding="utf-8"
            )
            with (
                patch("modport.probe_lifecycle.read_cached_probe", return_value=None),
                patch("modport.probe_lifecycle.validate_probe_candidate", return_value=res),
            ):
                prep_out = step_probe_prepare(
                    ctx,
                    env={"minecraft_version": "26.4", "neoforge_version": "26.4.0.19-beta", "target_loader": "neoforge"},
                    source={"target_loader": "neoforge", "target_minecraft": "26.4"},
                )
            self.assertTrue(prep_out["host_blocker"])
            self.assertEqual("build_sandbox_unavailable", prep_out["phase"])

            comp_proc = subprocess.CompletedProcess(
                ["gradle"], 1,
                stdout="FAILURE: Could not create cache directory: C:\\Users\\u\\.modport\\cache\\gradle-build-cache\n",
                stderr="",
            )
            with (
                patch("modport.build_environment._locked_java_home", return_value=base / "jdk"),
                patch("modport.build_environment._sandboxed_build_command", return_value=["gradle"]),
                patch("modport.build_environment._exec", return_value=comp_proc),
            ):
                from modport.probe_lifecycle import _run_mdk_compile_tasks
                comp_res = _run_mdk_compile_tasks(
                    root, root / "toolchains/mdk",
                    init_text="", init_name="cache-err.init.gradle",
                    tasks=[":compileModportProbeJava"],
                    log_path=root / "logs/comp-cache.log",
                    execution_id="val-cache", manifest=manifest,
                )
            self.assertEqual("build_sandbox_unavailable", comp_res["error_code"])

    def test_structured_role_adapter_preserves_reason_on_missing_probe_files(self) -> None:
        from dispatcher_sdk.agents.ports import RuntimeRequest
        from dispatcher_sdk.core.errors import AdapterError
        from modport.agent_runtime import StructuredRoleAdapter

        adapter = StructuredRoleAdapter()
        with TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            (ws / ".modport/in").mkdir(parents=True, exist_ok=True)
            (ws / ".modport/in/probe-contract.json").write_text(
                json.dumps(probe_contract_document("neoforge", "26.4")), encoding="utf-8"
            )
            req = RuntimeRequest(
                invocation_id="inv-reason",
                agent="probe_adapter",
                config={},
                prompt="",
                input={"prep": {"target_loader": "neoforge"}},
                workspace=str(ws),
                state_dir=tmp,
                session_id="sess:probe_adapter",
                deadline=None,
            )
            with self.assertRaises(AdapterError) as cm:
                adapter._finalize_output(req, '{"status": "blocked", "reason": "Gradle could not create cache dir"}')
            self.assertEqual("missing_probe_artifact", cm.exception.code)
            self.assertIn("(reason: Gradle could not create cache dir)", str(cm.exception))

    def test_scan_log_resource_errors_fatal_only_ignores_mdk_model_warnings_but_catches_crashes(self) -> None:
        mdk_warn_log = (
            "[02:00:13] [resourceLoad/WARN] [minecraft/ModelManager]: "
            "Missing model for variant: 'Block{examplemod:example_block}'\n"
        )
        # Strict target-mod mode still catches model errors
        self.assertTrue(scan_log_resource_errors(mdk_warn_log, ["examplemod"], fatal_only=False))
        # Disposable MDK validation mode ignores non-fatal asset warnings
        self.assertEqual([], scan_log_resource_errors(mdk_warn_log, ["examplemod"], fatal_only=True))
        # Disposable MDK validation mode still catches fatal crashes
        crash_log = mdk_warn_log + "net.neoforged.fml.ModLoadingException: examplemod failed\n"
        fatal_hits = scan_log_resource_errors(crash_log, ["examplemod"], fatal_only=True)
        self.assertEqual(1, len(fatal_hits))
        self.assertTrue(fatal_hits[0].startswith("fatal_uncaught_exception:"))

    def test_prepare_mdk_probe_workspace_lazily_materializes_missing_handoff_mdk(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, sha = make_run_root(base, run_id="run-handoff-mdk")
            req = MigrationRequest(
                "demo",
                "https://example.invalid/demo.git",
                "1.21.1",
                "26.4",
                target_loader="neoforge",
                target_loader_version="26.4.0.19-beta",
                mdk_revision="3d7024a281f636d65be86d307fc644cd0e79efe3",
            )
            manifest = LockedManifest(
                req,
                "26.4.0.19-beta",
                minecraft_version="26.4",
                target_loader="neoforge",
                loader_version="26.4.0.19-beta",
                java_version="25",
                gradle_version="9.2.1",
                mdk_repository="https://github.com/NeoForgeMDKs/MDK-26.4-ModDevGradle.git",
                mdk_commit="3d7024a281f636d65be86d307fc644cd0e79efe3",
                source_commit=sha,
            )

            def _git_subcmd(argv):
                seq = list(argv)
                if not seq or seq[0] != "git":
                    return None
                idx = 1
                while idx < len(seq):
                    tok = str(seq[idx])
                    if tok in {"-c", "-C", "--git-dir", "--work-tree"}:
                        idx += 2
                        continue
                    if tok.startswith("-"):
                        idx += 1
                        continue
                    return tok
                return None

            def fake_exec(args, **kwargs):
                subcmd = _git_subcmd(args)
                if subcmd == "clone":
                    dest = Path(args[-1])
                    dest.mkdir(parents=True, exist_ok=True)
                    (dest / "gradlew").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    (dest / "gradle.properties").write_text(
                        "minecraft_version=26.4\nneo_version=26.4.0.0-beta\nmod_id=examplemod\n",
                        encoding="utf-8",
                    )
                    return subprocess.CompletedProcess(args, 0, "", "")
                if subcmd == "rev-parse":
                    return subprocess.CompletedProcess(args, 0, "3d7024a281f636d65be86d307fc644cd0e79efe3\n", "")
                return subprocess.CompletedProcess(args, 0, "", "")

            self.assertFalse((root / "toolchains" / "mdk").exists())
            with patch("modport.build_environment._exec", side_effect=fake_exec):
                mdk_ws, mod_id = prepare_mdk_probe_workspace(root, root / "artifacts/probe-validation/v1/mdk", manifest)
            self.assertEqual("examplemod", mod_id)
            self.assertTrue((root / "toolchains" / "mdk" / "gradlew").is_file())
            self.assertIn("neo_version=26.4.0.19-beta", (mdk_ws / "gradle.properties").read_text(encoding="utf-8"))

            # Synthesized MDK manifests materialize without network cloning
            root2, _ = make_run_root(base / "r2", run_id="run-synth-mdk")
            synth_req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.20.1", "1.21.1",
                target_loader="fabric", target_loader_version="0.16.10",
            )
            synth_manifest = LockedManifest(
                synth_req,
                "0.16.10",
                minecraft_version="1.21.1",
                target_loader="fabric",
                loader_version="0.16.10",
                java_version="21",
                gradle_version="8.12",
                mdk_repository="synthesized://fabric-1.21.1",
            )
            with patch.dict(os.environ, {"MODPORT_STORAGE_ROOT": str(base / "storage")}):
                restored = ensure_locked_mdk_materialized(root2, synth_manifest)
            self.assertTrue((restored / "build.gradle").is_file())

    def test_step_environment_existing_locked_materializes_missing_mdk(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, sha = make_run_root(base, run_id="run-env-handoff")
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.21.1", "26.4",
                target_loader="neoforge", target_loader_version="26.4.0.19-beta",
                skill_store=str(base / "empty-skills"),
            )
            manifest = LockedManifest(
                req,
                "26.4.0.19-beta",
                minecraft_version="26.4",
                target_loader="neoforge",
                loader_version="26.4.0.19-beta",
                java_version="25",
                gradle_version="9.2.1",
                mdk_repository="synthesized://neoforge-mdk",
                source_commit=sha,
            )
            (root / "artifacts/locked-manifest.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")
            ctx = make_step_context(
                root,
                ticket_id="environment",
                role="environment",
                base_sha=sha,
                input_artifacts={"source_meta": (json.dumps({"source_commit": sha, "request": req.to_dict()}), ".modport/in/source.json")},
            )
            with (
                patch.dict(os.environ, {"MODPORT_STORAGE_ROOT": str(base / "storage")}),
                patch("modport.build_environment.run_environment_deterministic_preflight", return_value={}),
            ):
                out = step_environment.fn(
                    ctx,
                    source={"mod_id": "demo", "source_commit": sha, "target_minecraft": "26.4", "target_loader": "neoforge"},
                )
            self.assertEqual("26.4", out["minecraft_version"])
            self.assertTrue((root / "toolchains/mdk/build.gradle").is_file())

    def test_validate_probe_candidate_uses_fatal_only_log_scan_for_mdk_runs(self) -> None:
        with TemporaryDirectory() as tmp:
            root, manifest = self._make_mdk_run(Path(tmp))
            files = _valid_26_probe_files()
            seen_fatal_flags: list[bool] = []

            def fake_server(r, ws, *, mod_ids=(), fatal_only_log_scan=False, **kw):
                del r, ws, kw
                seen_fatal_flags.append(bool(fatal_only_log_scan))
                if MISSING_MOD_CONTROL_ID in mod_ids:
                    rep = _baseline_report("server")
                    rep["status"] = "failed"
                    rep["missing_mods"] = [MISSING_MOD_CONTROL_ID]
                    return rep
                return _baseline_report("server")

            def fake_client(r, ws, *, fatal_only_log_scan=False, **kw):
                del r, ws, kw
                seen_fatal_flags.append(bool(fatal_only_log_scan))
                return _baseline_report("client")

            with (
                patch("modport.probe_lifecycle.compile_probe_against_mdk", return_value={"status": "passed", "exit_code": 0}),
                patch("modport.probe_lifecycle.compile_negctrl_against_mdk", return_value=(None, {"status": "unverified", "reason": "skip"})),
                patch("modport.probe_lifecycle.run_server_probe", side_effect=fake_server),
                patch("modport.probe_lifecycle.run_client_probe", side_effect=fake_client),
            ):
                res = validate_probe_candidate(root, files, manifest=manifest, execution_id="val-fatal-flag")
            self.assertEqual("passed", res["status"], res)
            self.assertEqual([True, True, True], seen_fatal_flags)


class ProbeWorkflowIntegrationTests(unittest.TestCase):
    def test_probe_prepare_runs_in_parallel_with_main_pipeline_and_joins_before_target_verify(self) -> None:
        probe_started = threading.Event()
        codemod_started = threading.Event()
        both_ran_concurrently = {"ok": False}
        order: list[str] = []

        def handle_probe_prepare(ctx: StepContext, **_kw):
            probe_started.set()
            if codemod_started.wait(timeout=5.0):
                both_ran_concurrently["ok"] = True
            order.append("probe_prepare")
            write_fixture_declared_artifacts(ctx)
            return {
                "status": "ready",
                "source": "cache",
                "needs_adapt": False,
                "target_loader": "neoforge",
                "target_minecraft": "26.4",
                "loader_version": "26.4.0.19-beta",
            }

        def handle_codemod_prepare(ctx: StepContext, **_kw):
            codemod_started.set()
            if probe_started.wait(timeout=5.0):
                both_ran_concurrently["ok"] = True
            order.append("codemod_prepare")
            write_fixture_declared_artifacts(ctx)
            return {
                "applied_changes": 0,
                "finding_count": 0,
                "preparation_status": "empty_valid",
                "resolved_kinds": [],
                "has_gradle_wrapper": True,
            }

        def handle_probe_lock(ctx: StepContext, **_kw):
            order.append("probe_lock")
            write_fixture_declared_artifacts(ctx)
            return {"status": "locked", "locked_dir": "artifacts/harness-wiring/locked-probe", "source": "cache"}

        def handle_target_verify(ctx: StepContext, **kw):
            order.append("target_verify")
            self.assertIn("probe", kw)
            write_fixture_declared_artifacts(ctx)
            return {
                "preflight_status": "passed",
                "alignment_status": "passed",
                "server_probe_status": "passed",
                "client_probe_status": "passed",
            }

        with TemporaryDirectory() as tmp:
            run_dir = (Path(tmp) / "run-parallel").resolve()
            handlers = registry(
                overrides={
                    "probe_prepare": handle_probe_prepare,
                    "codemod_prepare": handle_codemod_prepare,
                    "probe_lock": handle_probe_lock,
                    "target_verify": handle_target_verify,
                }
            )
            ops = MigrationOperations(handlers=handlers, isolation_mode="thread")
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.21.1", "26.4",
                source_revision="a" * 40, budget=Budget(max_seconds=600),
            )
            done = ops.run(req, run_dir=run_dir, run_id="probe-parallel-1")
            self.assertEqual("succeeded", done.status)
            self.assertTrue(both_ran_concurrently["ok"], "probe_prepare and codemod_prepare must run in parallel")
            self.assertLess(order.index("probe_lock"), order.index("target_verify"))

    def test_probe_adapter_loop_recovers_with_validation_feedback_and_isolated_empty_workspace(self) -> None:
        adapt_attempts: list[dict] = []
        adapt_sessions: set[str] = set()

        def handle_probe_prepare(ctx: StepContext, **_kw):
            write_fixture_declared_artifacts(ctx)
            (ctx.workspace / ".modport/out/probe-validation.json").write_text(
                json.dumps({"status": "failed", "phase": "compile", "errors": ["missing getScreenFactory"]}),
                encoding="utf-8",
            )
            return {
                "status": "needs_adapt",
                "source": "host_template_failed",
                "needs_adapt": True,
                "target_loader": "neoforge",
                "target_minecraft": "26.4",
                "loader_version": "26.4.0.19-beta",
                "phase": "compile",
                "errors": ["missing getScreenFactory"],
            }

        def handle_probe_adapter(ctx: StepContext, *, attempt: int = 1, feedback: str = "", **_kw):
            # Must NOT see any migrated mod git files (requires_git_commit=False)
            self.assertFalse((ctx.workspace / "src/main/java").exists())
            sess = ctx.session_id or "sess:probe_adapter"
            ctx.bind_session(sess)
            adapt_sessions.add(sess)
            adapt_attempts.append({"attempt": attempt, "feedback": feedback})
            write_fixture_declared_artifacts(ctx)
            return {"status": "submitted", "target_loader": "neoforge", "files_written": ["src/modport/probe/ModPortProbeClient.java"]}

        def handle_probe_validate(ctx: StepContext, *, attempt: int = 1, **_kw):
            write_fixture_declared_artifacts(ctx)
            if attempt == 1:
                (ctx.workspace / ".modport/out/probe-validation.json").write_text(
                    json.dumps({"status": "failed", "phase": "negative_control_client_fixture", "errors": ["missed render_smoke"]}),
                    encoding="utf-8",
                )
                return {"status": "failed", "phase": "negative_control_client_fixture", "errors": ["missed render_smoke"]}
            return {"status": "passed", "phase": "completed", "errors": []}

        with TemporaryDirectory() as tmp:
            run_dir = (Path(tmp) / "run-adapt").resolve()
            handlers = registry(
                overrides={
                    "probe_prepare": handle_probe_prepare,
                    "probe_adapter": handle_probe_adapter,
                    "probe_validate": handle_probe_validate,
                }
            )
            ops = MigrationOperations(handlers=handlers, isolation_mode="thread")
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.21.1", "26.4",
                source_revision="a" * 40, budget=Budget(max_seconds=600),
            )
            done = ops.run(req, run_dir=run_dir, run_id="probe-adapt-1")
            self.assertEqual("succeeded", done.status)
            self.assertEqual([1, 2], [a["attempt"] for a in adapt_attempts])
            self.assertIn("missing getScreenFactory", adapt_attempts[0]["feedback"])
            self.assertIn("missed render_smoke", adapt_attempts[1]["feedback"])
            self.assertEqual(1, len(adapt_sessions), f"probe_adapter should reuse one keyed session: {adapt_sessions}")

    def test_probe_adapter_exhausting_10_attempts_parks_run_cleanly(self) -> None:
        attempts_seen: list[int] = []

        def handle_probe_prepare(ctx: StepContext, **_kw):
            write_fixture_declared_artifacts(ctx)
            return {
                "status": "needs_adapt",
                "source": "author_required",
                "needs_adapt": True,
                "target_loader": "neoforge",
                "target_minecraft": "1.21.1",
                "loader_version": "21.1.220",
                "phase": "author_required",
                "errors": ["author required"],
            }

        def handle_probe_adapter(ctx: StepContext, *, attempt: int = 1, **_kw):
            attempts_seen.append(attempt)
            write_fixture_declared_artifacts(ctx)
            return {"status": "submitted", "target_loader": "neoforge", "files_written": []}

        def handle_probe_validate(ctx: StepContext, **_kw):
            write_fixture_declared_artifacts(ctx)
            return {"status": "failed", "phase": "compile", "errors": ["still fails compile"]}

        with TemporaryDirectory() as tmp:
            run_dir = (Path(tmp) / "run-exhaust").resolve()
            handlers = registry(
                overrides={
                    "probe_prepare": handle_probe_prepare,
                    "probe_adapter": handle_probe_adapter,
                    "probe_validate": handle_probe_validate,
                }
            )
            ops = MigrationOperations(handlers=handlers, isolation_mode="thread")
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.20.1", "1.21.1",
                source_revision="a" * 40, budget=Budget(max_seconds=600),
            )
            done = ops.run(req, run_dir=run_dir, run_id="probe-exhaust-1")
            self.assertEqual("waiting", done.status)
            self.assertEqual(list(range(1, MAX_PROBE_ADAPT_ATTEMPTS + 1)), attempts_seen)

    def test_probe_prepare_host_blocker_parks_immediately_without_invoking_probe_adapter(self) -> None:
        adapter_calls: list[int] = []

        def handle_probe_prepare(ctx: StepContext, **_kw):
            write_fixture_declared_artifacts(ctx)
            return {
                "status": "needs_adapt",
                "source": "host_template_failed",
                "needs_adapt": True,
                "host_blocker": True,
                "target_loader": "neoforge",
                "target_minecraft": "26.4",
                "loader_version": "26.4.0.19-beta",
                "phase": "mdk_missing",
                "errors": ["locked MDK directory is missing"],
            }

        def handle_probe_adapter(ctx: StepContext, *, attempt: int = 1, **_kw):
            adapter_calls.append(attempt)
            write_fixture_declared_artifacts(ctx)
            return {"status": "submitted", "target_loader": "neoforge", "files_written": []}

        with TemporaryDirectory() as tmp:
            run_dir = (Path(tmp) / "run-host-block").resolve()
            handlers = registry(
                overrides={
                    "probe_prepare": handle_probe_prepare,
                    "probe_adapter": handle_probe_adapter,
                }
            )
            ops = MigrationOperations(handlers=handlers, isolation_mode="thread")
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.21.1", "26.4",
                source_revision="a" * 40, budget=Budget(max_seconds=600),
            )
            done = ops.run(req, run_dir=run_dir, run_id="probe-host-block-1")
            self.assertEqual("waiting", done.status)
            self.assertEqual([], adapter_calls, "probe_adapter must not burn attempts on unrecoverable host blockers")
            parked = done.snapshot.get("parked_report") or {}
            self.assertEqual("host_probe_environment_blocked", parked.get("blocker"))
            self.assertEqual("mdk_missing", parked.get("phase"))

    def test_probe_validate_host_blocker_breaks_adaptation_loop_early(self) -> None:
        adapter_calls: list[int] = []

        def handle_probe_prepare(ctx: StepContext, **_kw):
            write_fixture_declared_artifacts(ctx)
            return {
                "status": "needs_adapt",
                "source": "author_required",
                "needs_adapt": True,
                "target_loader": "neoforge",
                "target_minecraft": "1.21.1",
                "loader_version": "21.1.220",
                "phase": "author_required",
                "errors": ["author required"],
            }

        def handle_probe_adapter(ctx: StepContext, *, attempt: int = 1, **_kw):
            adapter_calls.append(attempt)
            write_fixture_declared_artifacts(ctx)
            return {"status": "submitted", "target_loader": "neoforge", "files_written": []}

        def handle_probe_validate(ctx: StepContext, **_kw):
            write_fixture_declared_artifacts(ctx)
            return {
                "status": "failed",
                "phase": "build_sandbox_unavailable",
                "host_blocker": True,
                "errors": ["bwrap missing"],
            }

        with TemporaryDirectory() as tmp:
            run_dir = (Path(tmp) / "run-val-block").resolve()
            handlers = registry(
                overrides={
                    "probe_prepare": handle_probe_prepare,
                    "probe_adapter": handle_probe_adapter,
                    "probe_validate": handle_probe_validate,
                }
            )
            ops = MigrationOperations(handlers=handlers, isolation_mode="thread")
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.20.1", "1.21.1",
                source_revision="a" * 40, budget=Budget(max_seconds=600),
            )
            done = ops.run(req, run_dir=run_dir, run_id="probe-val-block-1")
            self.assertEqual("waiting", done.status)
            self.assertEqual([1], adapter_calls, "adaptation loop should stop after first host_blocker validation failure")
            parked = done.snapshot.get("parked_report") or {}
            self.assertEqual("host_probe_environment_blocked", parked.get("blocker"))
            self.assertEqual("build_sandbox_unavailable", parked.get("phase"))

    def test_subwf_probe_prepare_runs_only_current_reopen_epoch(self) -> None:
        from dispatcher_sdk.workflows import workflow
        from modport.sdk_workflows import step_environment, step_source, subwf_probe_prepare

        src_out = {
            "mod_id": "demo", "source_commit": "a" * 40, "source_minecraft": "1.20.1", "target_minecraft": "26.1",
            "source_loader": "fabric", "target_loader": "neoforge", "workflow_mode": "migration",
        }
        env_out = {"minecraft_version": "26.1", "neoforge_version": "26.1.2.130", "java_version": 25, "gradle_version": "9.2.1"}
        adapter_tickets: list[str] = []
        env_calls = [0]

        def handle_env(ctx: StepContext, **_kw):
            env_calls[0] += 1
            write_fixture_declared_artifacts(ctx)
            if env_calls[0] == 1:
                raise RuntimeError("environment_transient: initial setup interrupted")
            return dict(env_out)

        def handle_prep(ctx: StepContext, **_kw):
            write_fixture_declared_artifacts(ctx)
            return {
                "status": "needs_adapt", "source": "host_template_failed", "needs_adapt": True,
                "target_loader": "neoforge", "target_minecraft": "26.1", "loader_version": "26.1.2.130",
                "phase": "compile", "errors": ["compile error"],
            }

        def handle_adapter(ctx: StepContext, **_kw):
            adapter_tickets.append(str(ctx.ticket_id))
            write_fixture_declared_artifacts(ctx)
            return {"status": "submitted", "target_loader": "neoforge", "files_written": ["A.java"]}

        def handle_validate(ctx: StepContext, **_kw):
            write_fixture_declared_artifacts(ctx)
            return {"status": "failed", "phase": "compile", "errors": ["still fails"]}

        @workflow(name="probe_epoch_scope_wf")
        async def probe_epoch_scope_wf(ctx, req: dict):
            s = await step_source(req)
            e = await step_environment(source=s)
            return (await subwf_probe_prepare(env=e, source=s)).data

        with TemporaryDirectory() as tmp:
            eng = open_modport_workflow_engine(
                Path(tmp) / "epoch-scope",
                handlers=registry(
                    overrides={
                        "source": lambda ctx, *_a, **_k: (write_fixture_declared_artifacts(ctx), dict(src_out))[1],
                        "environment": handle_env,
                        "probe_prepare": handle_prep,
                        "probe_adapter": handle_adapter,
                        "probe_validate": handle_validate,
                    }
                ),
                enable_dbos=False,
            )
            try:
                r1 = eng.run(probe_epoch_scope_wf, {"run_id": "ep-1"}, run_id="ep-1", raise_on_park=False)
                self.assertEqual("failed", r1.status)
                eng.reopen_run("ep-1", reason="reopen env 1", reset_stage=None, release_waits=True, allow_cancelled=False)
                r2 = eng.run(probe_epoch_scope_wf, {"run_id": "ep-1"}, run_id="ep-1", raise_on_park=False)
                self.assertEqual("parked_action_required", r2.status)
                self.assertEqual(MAX_PROBE_ADAPT_ATTEMPTS, len(adapter_tickets))
                self.assertTrue(all("[e1_a" in tid for tid in adapter_tickets), adapter_tickets)
                self.assertFalse(any("[e0_a" in tid for tid in adapter_tickets), adapter_tickets)
            finally:
                eng.close()

    def test_v1_pre_probe_frozen_definition_and_envelope_remain_fully_compatible(self) -> None:
        req = MigrationRequest(
            "curios", "https://example.invalid/curios.git", "26.3", "26.4",
            source_revision="a" * 40, budget=Budget(max_seconds=600),
        )
        canonical_req = req.to_dict()
        pre_probe_def = WorkflowDefinition(canonical_req).to_dict(include_probe_stages=False)
        new_def = WorkflowDefinition(canonical_req).to_dict(include_probe_stages=True)

        # Both frozen v1 forms authenticate cleanly
        self.assertEqual(pre_probe_def, validate_frozen_definition({"request": canonical_req, "definition": pre_probe_def}))
        self.assertEqual(new_def, validate_frozen_definition({"request": canonical_req, "definition": new_def}))

        # Envelope built from pre-probe header omits adaptive_probe; new header sets adaptive_probe=True
        pre_env = build_native_request_envelope({"run_id": "r-pre", "request": canonical_req, "definition": pre_probe_def})
        new_env = build_native_request_envelope({"run_id": "r-new", "request": canonical_req, "definition": new_def})
        self.assertNotIn("adaptive_probe", pre_env)
        self.assertTrue(new_env.get("adaptive_probe"))

        # Replay of a pre-probe envelope runs exact v1 graph without invoking probe_prepare
        probe_called = {"called": False}

        def fail_if_called(ctx: StepContext, **_kw):
            del ctx, _kw
            probe_called["called"] = True
            raise AssertionError("probe_prepare must not run for pre-probe v1 runs")

        with TemporaryDirectory() as tmp:
            eng = open_modport_workflow_engine(Path(tmp) / "v1-replay", handlers=registry(overrides={"probe_prepare": fail_if_called}), enable_dbos=False)
            try:
                res = eng.run(modport_migration_workflow, pre_env, run_id="r-pre")
                self.assertEqual("succeeded", res.status, res.error)
                self.assertFalse(probe_called["called"])
            finally:
                eng.close()


class CachedNegativeControlToolchainTests(unittest.TestCase):
    def _assert_negctrl_compiles(self, mc_prefix: str) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        toolchain = _find_cached_26_x_toolchain(repo_root, mc_prefix)
        if toolchain is None:
            self.skipTest(f"Cached JDK 25 / NeoForge {mc_prefix} jars are not present on this host")
        javac, jars = toolchain
        cp = ":".join(str(jar) for jar in jars)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            staged = stage_negative_control_fixture(root, f"compile-{mc_prefix}", target_loader="neoforge", target_minecraft=mc_prefix)
            assert staged is not None
            sources = sorted(str(p) for p in Path(staged["host_dir"]).rglob("*.java"))
            out_dir = root / "classes"
            out_dir.mkdir()
            result = subprocess.run(
                [str(javac), "--release", "25", "-proc:none", "-cp", cp, "-d", str(out_dir), *sources],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(0, result.returncode, msg=result.stdout + "\n" + result.stderr)
            self.assertTrue((out_dir / "modport/negctrl/ModPortNegCtrlMod.class").is_file())
            self.assertTrue((out_dir / "modport/negctrl/ModPortNegCtrlClient.class").is_file())

    def test_negctrl_fixture_compiles_against_cached_neoforge_26_1(self) -> None:
        self._assert_negctrl_compiles("26.1")

    def test_negctrl_fixture_compiles_against_cached_neoforge_26_3(self) -> None:
        self._assert_negctrl_compiles("26.3")

    def test_negctrl_fixture_compiles_against_cached_neoforge_26_4(self) -> None:
        self._assert_negctrl_compiles("26.4")


if __name__ == "__main__":
    unittest.main()
