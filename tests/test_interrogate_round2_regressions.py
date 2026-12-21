"""Regression tests for all 29 Round-2 /interrogate adversarial audit findings (R2-01..R2-29) and SDK defects #15/#16."""
from __future__ import annotations

import itertools
import json
import multiprocessing as mp
import os
from pathlib import Path
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch
import zipfile

from dispatcher_sdk.agents import AgentApp
from dispatcher_sdk.agents.ports import AgentRuntimeAdapter, RuntimeResult
from dispatcher_sdk.workflows import BlobStore, Decision, GitStore, Role, StepContext, WorkflowEngine, step, workflow
from dispatcher_sdk.workflows._run_lease import acquire_run_lease, release_run_lease

import modport.build_environment as be_mod
import modport.desktop_state as ds_mod
from modport import lifecycle
from modport.artifact_verification import execute_artifact_verification
from modport.build_environment import _provision_gradle_wrapper_files, _sandboxed_build_command
from modport.codemod import VersionIdentity, apply_codemod, loader_transition_rules, plan_codemod
from modport.desktop_driver import DesktopWatchdog, PersistentSupervisor, _publish_worker_terminal, save_host_environment
from modport.desktop_state import DesktopState, read_sdk_token_budget_readonly
from modport.development import _normalize_plan_tasks, _path, _patterns_overlap
from modport.evidence import workspace_lock
from modport.goal_planning import matches_owned_pattern
from modport.handlers import execute_client_smoke, execute_server_probe, step_delivery, step_target_verify
from modport.manifest_alignment import align_manifests, extract_jar_manifest, extract_tree_manifest
from modport.mixin_target_check import verify_mixin_targets
from modport.models import Budget, MigrationRequest
from modport.native_projection import read_run_snapshot_readonly
from modport.neoforge_probe import (
    _select_probe_templates,
    _summarize_probe_result,
    parse_probe_report,
    run_server_probe,
)
from modport.operations import MigrationOperations
from modport.platform_matrix import synthesize_target_mdk_skeleton
from modport.probe_contract import (
    required_exercised_keys,
    required_registry_keys,
    validate_probe_report_against_contract,
    validate_probe_source_tree,
)
from modport.probe_fixtures import MISSING_MOD_CONTROL_ID
from modport.probe_lifecycle import lock_probe_files, step_probe_prepare, validate_probe_candidate
from modport.runner import DriverLease, DriverLeaseBusyError, hold_driver_lock_nonblocking, is_driver_lease_held
from modport.runtime_cow import begin_runtime_tx, settle_runtime_tx
from modport.sdk_compat import sdk_state_db_path, sdk_state_dir
from modport.sdk_workflows import open_modport_workflow_engine, subwf_probe_prepare
from modport.shared_environment import (
    SharedEnvironmentLayout,
    SharedEnvironmentOccupied,
    prepare_leased_command,
    shared_environment_lease,
    storage_root_context,
)
from modport.target_session import _GRADLE_LAUNCHER, nested_gradle_environment


def _build_synthetic_class(
    internal_name: str,
    *,
    super_name: str = "java/lang/Object",
    methods: tuple[tuple[str, str], ...] = (),
    fields: tuple[tuple[str, str], ...] = (),
    class_signature: str | None = None,
    runtime_visible_ann_type: str | None = None,
) -> bytes:
    pool: list[bytes] = []
    utf8_idx: dict[str, int] = {}
    cls_idx: dict[str, int] = {}

    def add_utf8(val: str) -> int:
        if val not in utf8_idx:
            raw = val.encode("utf-8")
            pool.append(b"\x01" + struct.pack(">H", len(raw)) + raw)
            utf8_idx[val] = len(pool)
        return utf8_idx[val]

    def add_cls(name: str) -> int:
        if name not in cls_idx:
            u = add_utf8(name)
            pool.append(b"\x07" + struct.pack(">H", u))
            cls_idx[name] = len(pool)
        return cls_idx[name]

    this_i = add_cls(internal_name)
    super_i = add_cls(super_name)
    field_entries = [(add_utf8(n), add_utf8(d)) for n, d in fields]
    method_entries = [(add_utf8(n), add_utf8(d)) for n, d in methods]
    cls_attrs: list[bytes] = []
    if class_signature is not None:
        sig_name = add_utf8("Signature")
        sig_val = add_utf8(class_signature)
        cls_attrs.append(struct.pack(">HIH", sig_name, 2, sig_val))
    if runtime_visible_ann_type is not None:
        rva_name = add_utf8("RuntimeVisibleAnnotations")
        ann_t = add_utf8(runtime_visible_ann_type)
        ann_body = struct.pack(">HHH", 1, ann_t, 0)
        cls_attrs.append(struct.pack(">HI", rva_name, len(ann_body)) + ann_body)

    out = bytearray(struct.pack(">IHHH", 0xCAFEBABE, 0, 65, len(pool) + 1))
    for item in pool:
        out.extend(item)
    out.extend(struct.pack(">HHHH", 0x0021, this_i, super_i, 0))
    out.extend(struct.pack(">H", len(field_entries)))
    for n_i, d_i in field_entries:
        out.extend(struct.pack(">HHHH", 0x0001, n_i, d_i, 0))
    out.extend(struct.pack(">H", len(method_entries)))
    for n_i, d_i in method_entries:
        out.extend(struct.pack(">HHHH", 0x0001, n_i, d_i, 0))
    out.extend(struct.pack(">H", len(cls_attrs)))
    for attr in cls_attrs:
        out.extend(attr)
    return bytes(out)


def _client_state_lines(execution_id: str) -> str:
    rows = [
        {"stage": "startup", "sequence": 0, "elapsed_ms": 5, "stage_elapsed_ms": 5, "screen": ""},
        {"stage": "resource_loading", "sequence": 1, "elapsed_ms": 12, "stage_elapsed_ms": 4, "screen": ""},
        {"stage": "title", "sequence": 2, "elapsed_ms": 25, "stage_elapsed_ms": 10, "screen": "TitleScreen"},
        {"stage": "finished", "sequence": 3, "elapsed_ms": 40, "stage_elapsed_ms": 5, "screen": "TitleScreen"},
    ]
    return "".join(
        "MODPORT_CLIENT_STATE "
        + json.dumps({
            "schema_version": 1,
            "kind": "client_diagnostic",
            "execution_id": execution_id,
            "overlay": "",
            "world_present": False,
            "player_present": False,
            "last_test": "",
            "error_code": "",
            "detail": "",
            **r,
        })
        + "\n"
        for r in rows
    )


def _observer_loop(root_str: str, stop_ev: Any) -> None:
    while not stop_ev.is_set():
        is_driver_lease_held(root_str)


class InterrogateRound2RegressionTests(unittest.TestCase):
    def test_r2_01_bytecode_descriptor_annotation_and_signature_loader_remnants(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cases = [
                (
                    "neoforge",
                    "forbidden_forge_references",
                    "forge_bytecode_remnant_in_jar",
                    _build_synthetic_class(
                        "com/example/DemoHandler",
                        methods=(("onTick", "(Lnet/minecraftforge/event/TickEvent;)V"),),
                        runtime_visible_ann_type="Lnet/minecraftforge/eventbus/api/SubscribeEvent;",
                    ),
                ),
                (
                    "neoforge",
                    "forbidden_fabric_references",
                    "fabric_bytecode_remnant_in_jar",
                    _build_synthetic_class(
                        "com/example/DemoFabricSig",
                        class_signature="Ljava/lang/Object;Ljava/util/function/Consumer<Lnet/fabricmc/api/ClientModInitializer;>;",
                    ),
                ),
                (
                    "fabric",
                    "forbidden_neoforge_references",
                    "neoforge_bytecode_remnant_in_jar",
                    _build_synthetic_class(
                        "com/example/DemoNeoField",
                        fields=(("bus", "Lnet/neoforged/bus/api/IEventBus;"),),
                    ),
                ),
            ]
            for idx, (loader, field_key, violation_code, cls_bytes) in enumerate(cases):
                jar_p = base / f"case-{idx}.jar"
                with zipfile.ZipFile(jar_p, "w") as zf:
                    if loader == "fabric":
                        zf.writestr("fabric.mod.json", '{"schemaVersion":1,"id":"demo","version":"1.0.0"}')
                    else:
                        zf.writestr("META-INF/neoforge.mods.toml", 'modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n')
                    zf.writestr("com/example/Demo.class", cls_bytes)
                jm = extract_jar_manifest(jar_p, fallback_mod_id="demo", target_loader=loader)
                self.assertTrue(jm[field_key], f"Expected {field_key} to be populated for {loader}: {jm}")
                aligned = align_manifests(None, None, jm, mod_id="demo", target_minecraft="1.21.1", target_loader=loader)
                self.assertEqual("failed", aligned["status"])
                self.assertIn(violation_code, {v["code"] for v in aligned["violations"]})

    def test_r2_02_artifact_verification_uses_isolated_runtime_classes_dir_and_is_retryable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve() / "run-av"
            ws = root / "ws"
            sdir = sdk_state_dir(root)
            (root / "artifacts").mkdir(parents=True)
            sdir.mkdir(parents=True)
            (ws / ".modport/in").mkdir(parents=True)
            (ws / "gradlew").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (ws / "gradlew").chmod(0o755)
            jar_p = ws / ".modport/in/handoff.jar"
            with zipfile.ZipFile(jar_p, "w") as zf:
                zf.writestr("META-INF/neoforge.mods.toml", 'modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n')
                zf.writestr("com/example/Demo.class", _build_synthetic_class("com/example/Demo"))
            ctx = StepContext(
                ticket_id="target_verify", rev=1, workspace=ws,
                blobs=BlobStore(sdir / ".sdk" / "blobs"),
                git=GitStore(sdir / ".sdk" / "git" / "repo.git"),
                base_sha="a" * 40, rework_feedback=None, session_id=None,
                declared_artifacts={}, role="target_verify", ticket_kind="step",
            )
            seen_dirs: list[Path] = []
            regs = {k: [] for k in required_registry_keys("neoforge", "26.1.2")}

            def fake_probe(side: str):
                def _run(*_a, binary_classes_dir: Path, **_kw):
                    seen_dirs.append(binary_classes_dir)
                    self.assertEqual("classes", binary_classes_dir.name)
                    self.assertTrue(binary_classes_dir.is_relative_to(root / "artifacts" / "artifact-runtime"))
                    self.assertTrue((binary_classes_dir / "com/example/Demo.class").is_file())
                    res_doc = {
                        "status": "passed",
                        "process_executed": True,
                        "reached_title": True,
                        "loaded_mods": ["demo"],
                        "missing_mods": [],
                        "runtime_registries": regs,
                        "exercised_counts": {k: 0 for k in required_exercised_keys(side, "neoforge", "26.1.2")},
                        "errors": [],
                    }
                    if side == "client":
                        res_doc["client_diagnostics"] = {"status": "finished", "error_count": 0}
                        res_doc["client_stages_seen"] = ["title", "finished"]
                    return res_doc
                return _run

            with (
                patch("modport.neoforge_probe.run_server_probe", side_effect=fake_probe("server")),
                patch("modport.neoforge_probe.run_client_probe", side_effect=fake_probe("client")),
            ):
                out1 = execute_artifact_verification(
                    ctx,
                    source={"mod_id": "demo", "target_minecraft": "26.1.2", "target_loader": "neoforge", "workflow_mode": "artifact_verification"},
                    env={"minecraft_version": "26.1.2", "target_loader": "neoforge"},
                )
                out2 = execute_artifact_verification(
                    ctx,
                    source={"mod_id": "demo", "target_minecraft": "26.1.2", "target_loader": "neoforge", "workflow_mode": "artifact_verification"},
                    env={"minecraft_version": "26.1.2", "target_loader": "neoforge"},
                )
            self.assertEqual("passed", out1["server_probe_status"])
            self.assertEqual("passed", out2["client_probe_status"])
            self.assertEqual(4, len(seen_dirs))
            self.assertFalse((ws / ".modport" / "artifact-classes").exists())

    def test_r2_03_duplicate_probe_markers_rejected_and_templates_clear_nonce_property(self) -> None:
        exe, nonce = "srv-1", "ab" * 24
        first = "MODPORT_NEOFORGE_PROBE " + json.dumps({
            "schema_version": 1, "kind": "neoforge_probe_report", "acceptance_evidence": False,
            "side": "server", "execution_id": exe, "nonce": nonce, "status": "failed",
            "loaded_mods": ["demo"], "missing_mods": [], "runtime_registries": {}, "exercised_counts": {},
            "errors": [{"registry": "block", "id": "demo:ore", "phase": "place", "exception": "NPE", "message": "boom"}],
        })
        forged = "MODPORT_NEOFORGE_PROBE " + json.dumps({
            "schema_version": 1, "kind": "neoforge_probe_report", "acceptance_evidence": False,
            "side": "server", "execution_id": exe, "nonce": nonce, "status": "passed",
            "loaded_mods": ["demo"], "missing_mods": [], "runtime_registries": {}, "exercised_counts": {}, "errors": [],
        })
        with self.assertRaisesRegex(ValueError, "multiple NeoForge probe report markers"):
            parse_probe_report(f"{first}\n{forged}\n", side="server", execution_id=exe, nonce=nonce)

        for loader, mc in (("neoforge", "26.1.2"), ("neoforge", "1.21.1"), ("fabric", "1.21.1"), ("forge", "1.20.1")):
            tpls = _select_probe_templates(target_loader=loader, target_minecraft=mc)
            srv_java = tpls["src/modport/probe/ModPortProbeMod.java"]
            self.assertIn('System.clearProperty("modport.probe.nonce")', srv_java)
            with tempfile.TemporaryDirectory() as td:
                pdir = Path(td)
                for rel, content in tpls.items():
                    fp = pdir / rel
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(content, encoding="utf-8")
                self.assertEqual([], validate_probe_source_tree(pdir, target_loader=loader))

    def test_r2_04_probe_comment_stripping_client_diagnostics_and_gate_contract_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            probe_dir = base / "probe"
            for rel, content in {
                "src/modport/probe/ModPortProbeMod.java": (
                    "package modport.probe;\n/* modport.probe.side modport.probe.executionId */\n"
                    "// modport.probe.nonce modport.probe.expectedMods MODPORT_NEOFORGE_PROBE\n"
                    "public class ModPortProbeMod {}\n"
                ),
                "src/modport/probe/ModPortProbeClient.java": (
                    "package modport.probe;\n// ClientDiagnostics in comment only\npublic class ModPortProbeClient {}\n"
                ),
                "resources/META-INF/neoforge.mods.toml": 'modLoader="javafml"\n[[mods]]\nmodId="modport_probe"\n',
            }.items():
                p = probe_dir / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            errs = validate_probe_source_tree(probe_dir, target_loader="neoforge")
            self.assertGreaterEqual(len(errs), 6, errs)

            payload = {
                "schema_version": 1, "kind": "neoforge_probe_report", "acceptance_evidence": False,
                "side": "client", "execution_id": "cli-1", "nonce": "n1", "status": "passed",
                "reached_title": True, "loaded_mods": ["demo"], "missing_mods": [],
                "runtime_registries": {k: [] for k in required_registry_keys("neoforge", "26.1.2")},
                "exercised_counts": {k: 0 for k in required_exercised_keys("client", "neoforge", "26.1.2")},
                "errors": [],
            }
            for bad_prefix in ("", 'MODPORT_CLIENT_STATE {"bad": true}\n'):
                bad_sum = _summarize_probe_result(
                    root=base, workspace=base, execution_id="cli-1", side="client", nonce="n1",
                    expected_mods=["demo"],
                    completed=subprocess.CompletedProcess(["gradlew"], 0, bad_prefix + "MODPORT_NEOFORGE_PROBE " + json.dumps(payload) + "\n"),
                    timed_out=False, log_path=base / "cli.log", include_client_diagnostics=True, write_workspace_summary=False,
                )
                self.assertEqual("failed", bad_sum["status"])

            good_sum = _summarize_probe_result(
                root=base, workspace=base, execution_id="cli-1", side="client", nonce="n1",
                expected_mods=["demo"],
                completed=subprocess.CompletedProcess(["gradlew"], 0, _client_state_lines("cli-1") + "MODPORT_NEOFORGE_PROBE " + json.dumps(payload) + "\n"),
                timed_out=False, log_path=base / "cli.log", include_client_diagnostics=True, write_workspace_summary=False,
            )
            self.assertEqual("passed", good_sum["status"], good_sum)
            self.assertEqual([], validate_probe_report_against_contract(
                good_sum, side="client", expected_mods=["demo"], target_loader="neoforge", target_minecraft="26.1.2", expect_pass=True
            ))

            # Gate enforcement against empty runtime_registries / exercised_counts
            root = base / "run-gate"
            ws = root / "ws"
            sdir = sdk_state_dir(root)
            (root / "artifacts").mkdir(parents=True)
            sdir.mkdir(parents=True)
            (ws / ".modport/in").mkdir(parents=True)
            (ws / ".modport/in/source-manifest.json").write_text('{"declared_mod_ids":["demo"]}', encoding="utf-8")
            toml = ws / "src/main/resources/META-INF/neoforge.mods.toml"
            toml.parent.mkdir(parents=True)
            toml.write_text('modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n', encoding="utf-8")
            jar = base / "demo.jar"
            with zipfile.ZipFile(jar, "w") as zf:
                zf.writestr("META-INF/neoforge.mods.toml", 'modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n')
                zf.writestr("com/example/Demo.class", _build_synthetic_class("com/example/Demo"))
            ctx = StepContext(
                ticket_id="target_verify", rev=1, workspace=ws,
                blobs=BlobStore(sdir / ".sdk" / "blobs"),
                git=GitStore(sdir / ".sdk" / "git" / "repo.git"),
                base_sha="a" * 40, rework_feedback=None, session_id=None,
                declared_artifacts={}, role="target_verify", ticket_kind="step",
            )
            empty_srv = {"status": "passed", "process_executed": True, "loaded_mods": ["demo"], "runtime_registries": {}, "exercised_counts": {}, "errors": []}
            empty_cli = {**empty_srv, "reached_title": True, "client_diagnostics": {"status": "absent"}, "client_stages_seen": []}
            with patch("modport.neoforge_probe.run_server_probe", return_value=empty_srv):
                with self.assertRaisesRegex(RuntimeError, "neoforge_server_probe_failed"):
                    execute_server_probe(
                        ctx,
                        env={"minecraft_version": "26.1.2", "target_loader": "neoforge"},
                        source={"mod_id": "demo", "target_minecraft": "26.1.2", "target_loader": "neoforge"},
                        sealed_jars=[("build/libs/demo.jar", jar)],
                    )
            with patch("modport.neoforge_probe.run_client_probe", return_value=empty_cli):
                with self.assertRaisesRegex(RuntimeError, "neoforge_client_probe_failed"):
                    execute_client_smoke(
                        ctx,
                        env={"minecraft_version": "26.1.2", "target_loader": "neoforge"},
                        source={"mod_id": "demo", "target_minecraft": "26.1.2", "target_loader": "neoforge"},
                        sealed_jars=[("build/libs/demo.jar", jar)],
                    )

    def test_r2_05_negctrl_timeout_not_cached_and_unverified_probe_propagated_to_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            storage = base / "storage"
            jdk = storage / "cache/gradle/9.2.1/jdks/jdk-25/bin/java"
            jdk.parent.mkdir(parents=True)
            jdk.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            jdk.chmod(0o755)
            manifest = {
                "minecraft_version": "26.1.2", "neoforge_version": "26.1.2.106", "gradle_version": "9.2.1", "java_version": "25",
                "java_toolchain": {"executable": "jdks/jdk-25/bin/java", "java_sha256": "0" * 64,
                                   "version_output": 'openjdk version "25.0.1"', "verification_log": "logs/java.log"},
                "source_commit": "a" * 40, "mdk_commit": "b" * 40, "sdk_version": "0.9.0.dev1", "workflow_version": 1,
                "request": {"source_repository": "https://example.invalid/demo.git", "source_revision": "HEAD",
                            "source_loader": "forge", "source_minecraft": "1.20.1", "target_loader": "neoforge",
                            "target_minecraft": "26.1.2", "mod_id": "demo"},
            }

            def fake_exec(args, *, cwd, log, timeout=None, cancel_check=None, **kw):
                del log, cancel_check, kw
                spec = json.loads(Path(args[args.index("--spec") + 1]).read_text(encoding="utf-8"))
                argv = spec["argv"]
                joined = " ".join(argv)
                if ":compileModportNegctrlJava" in joined:
                    raise subprocess.TimeoutExpired(argv, timeout or 600, output=b"timeout\n")
                if ":compileModportProbeJava" in joined:
                    return subprocess.CompletedProcess(args, 0, "BUILD SUCCESSFUL\n")
                init = argv[argv.index("--init-script") + 1]
                text = (Path(cwd) / "artifacts" / "harness-wiring" / Path(init).name).read_text(encoding="utf-8")
                side = re.search(r"modport\.probe\.side', '(\w+)'", text).group(1)
                nonce = re.search(r"modport\.probe\.nonce', '([0-9a-f]+)'", text).group(1)
                exe = re.search(r"modport\.probe\.executionId', '([^']+)'", text).group(1)
                expected = [m for m in re.search(r"modport\.probe\.expectedMods', '([^']*)'", text).group(1).split(",") if m]
                loaded = [m for m in expected if m != MISSING_MOD_CONTROL_ID]
                missing = [m for m in expected if m == MISSING_MOD_CONTROL_ID]
                rep = {
                    "schema_version": 1, "kind": "neoforge_probe_report", "acceptance_evidence": False,
                    "side": side, "execution_id": exe, "nonce": nonce,
                    "status": "failed" if missing else "passed",
                    "loaded_mods": ["minecraft", "neoforge", "modport_probe", *loaded],
                    "missing_mods": missing,
                    "runtime_registries": {k: [] for k in required_registry_keys("neoforge", "26.1.2")},
                    "exercised_counts": {k: 0 for k in required_exercised_keys(side, "neoforge", "26.1.2")},
                    "errors": [], "reached_title": True,
                }
                prefix = _client_state_lines(exe) if side == "client" else ""
                return subprocess.CompletedProcess(args, 0, prefix + "MODPORT_NEOFORGE_PROBE " + json.dumps(rep) + "\n")

            root = base / "run-a"
            ws = root / "ws"
            (ws / ".modport/in").mkdir(parents=True)
            (root / "artifacts").mkdir(parents=True)
            (root / "logs").mkdir()
            (root / ".modport/sdk/blobs/objects").mkdir(parents=True)
            (root / "artifacts/locked-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (ws / ".modport/in/locked-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            mdk = root / "toolchains/mdk"
            mdk.mkdir(parents=True)
            (mdk / "gradlew").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (mdk / "gradle.properties").write_text("mod_id=examplemod\nminecraft_version=26.1.2\nneo_version=26.1.2.106\n", encoding="utf-8")
            ctx = SimpleNamespace(workspace=ws, blobs=SimpleNamespace(root=root / ".modport/sdk/blobs/objects"),
                                  ticket_id="run-a/probe_prepare", _cancel_check=None)
            with storage_root_context(storage), patch("modport.build_environment._exec", side_effect=fake_exec):
                out = step_probe_prepare.fn(
                    ctx,
                    env={"target_loader": "neoforge", "minecraft_version": "26.1.2", "loader_version": "26.1.2.106"},
                    source={"target_loader": "neoforge", "target_minecraft": "26.1.2", "mod_id": "demo"},
                    epoch=0,
                )
            self.assertEqual("needs_adapt", out["status"])
            self.assertEqual("negative_control_compile", out["phase"])
            self.assertEqual([], list((storage / "cache/probes").rglob("metadata.json")) if (storage / "cache/probes").exists() else [])

            # Also verify probe metadata / unverified_checks propagate through lock -> target_verify -> delivery
            tpls = _select_probe_templates(target_loader="neoforge", target_minecraft="26.1.2")
            lock_probe_files(
                root,
                tpls,
                target_loader="neoforge",
                metadata={"source": "probe_adapter", "unverified_checks": ["negative_control_faulty_fixture"]},
            )
            ws_v = root / "ws-verify"
            (ws_v / ".modport/in").mkdir(parents=True)
            (ws_v / "build.gradle").write_text(
                "java { toolchain { languageVersion = JavaLanguageVersion.of(25) } }\n",
                encoding="utf-8",
            )
            (ws_v / "gradle.properties").write_text("minecraft_version=26.1.2\nneo_version=26.1.2.106\n", encoding="utf-8")
            (ws_v / "gradle/wrapper").mkdir(parents=True)
            (ws_v / "gradle/wrapper/gradle-wrapper.properties").write_text(
                "distributionUrl=https\\://services.gradle.org/distributions/gradle-9.2.1-bin.zip\n",
                encoding="utf-8",
            )
            toml = ws_v / "src/main/resources/META-INF/neoforge.mods.toml"
            toml.parent.mkdir(parents=True)
            toml.write_text('modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n', encoding="utf-8")
            jar_v = ws_v / "build/libs/demo.jar"
            jar_v.parent.mkdir(parents=True)
            with zipfile.ZipFile(jar_v, "w") as zf:
                zf.writestr("META-INF/neoforge.mods.toml", 'modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n')
                zf.writestr("com/example/Demo.class", _build_synthetic_class("com/example/Demo"))
            pkg_json = json.dumps({"jars": [{"relative_path": "build/libs/demo.jar", "size_bytes": jar_v.stat().st_size}]})
            (ws_v / ".modport/in/packaged-jars.json").write_text(pkg_json, encoding="utf-8")
            (ws_v / ".modport/in/primary-mod.jar").write_bytes(jar_v.read_bytes())
            (ws_v / ".modport/in/locked-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (ws_v / ".modport/in/manifest-alignment-report.json").write_text('{"schema_version":1,"status":"passed"}', encoding="utf-8")
            (ws_v / ".modport/in/source-manifest.json").write_text('{"declared_mod_ids":["demo"]}', encoding="utf-8")
            sdir = sdk_state_dir(root)
            v_ctx = StepContext(
                ticket_id="target_verify", rev=1, workspace=ws_v,
                blobs=BlobStore(sdir / ".sdk" / "blobs"),
                git=GitStore(sdir / ".sdk" / "git" / "repo.git"),
                base_sha="a" * 40, rework_feedback=None, session_id=None,
                declared_artifacts={}, role="target_verify", ticket_kind="step",
            )
            ok_srv = {
                "status": "passed", "process_executed": True, "loaded_mods": ["demo"],
                "runtime_registries": {k: [] for k in required_registry_keys("neoforge", "26.1.2")},
                "exercised_counts": {k: 0 for k in required_exercised_keys("server", "neoforge", "26.1.2")},
                "errors": [],
            }
            ok_cli = {
                **ok_srv, "reached_title": True,
                "exercised_counts": {k: 0 for k in required_exercised_keys("client", "neoforge", "26.1.2")},
                "client_diagnostics": {"status": "finished", "error_count": 0},
                "client_stages_seen": ["title", "finished"],
            }
            with (
                patch("modport.neoforge_probe.run_server_probe", return_value=ok_srv),
                patch("modport.neoforge_probe.run_client_probe", return_value=ok_cli),
            ):
                ver_out = step_target_verify.fn(
                    v_ctx,
                    source={"mod_id": "demo", "target_minecraft": "26.1.2", "target_loader": "neoforge", "workflow_mode": "migration"},
                    env={"minecraft_version": "26.1.2", "neoforge_version": "26.1.2.106", "java_version": 25, "gradle_version": "9.2.1"},
                    build={"status": "passed", "merged_head_sha": "a" * 40, "primary_jar_rel": "build/libs/demo.jar", "jar_count": 1, "alignment_status": "passed"},
                    probe={"status": "locked", "locked_dir": "artifacts/harness-wiring/locked-probe", "source": "probe_adapter", "unverified_checks": ["negative_control_faulty_fixture"]},
                )
            self.assertEqual("probe_adapter", ver_out["probe_source"])
            self.assertEqual(["negative_control_faulty_fixture"], ver_out["probe_unverified_checks"])
            deliv_out = step_delivery.fn(
                v_ctx,
                source={"mod_id": "demo", "target_minecraft": "26.1.2", "target_loader": "neoforge"},
                env={"minecraft_version": "26.1.2", "target_loader": "neoforge"},
                build={"status": "passed", "merged_head_sha": "a" * 40, "primary_jar_rel": "build/libs/demo.jar", "jar_count": 1, "alignment_status": "passed"},
                verify=ver_out,
            )
            self.assertEqual(["negative_control_faulty_fixture"], deliv_out["probe_unverified_checks"])
            deliv_doc = json.loads((root / "artifacts/delivery-report.json").read_text(encoding="utf-8"))
            self.assertIn("probe:negative_control_faulty_fixture", deliv_doc["pending_verification"])

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bwrap"), "requires Linux bubblewrap")
    def test_r2_06_r2_07_failed_probe_quarantined_and_readonly_workspace_session_build_dir(self) -> None:
        fake_gradlew = (
            "#!/bin/bash\nset -eu\n"
            "has_sbd=0\ninit=''\n"
            "for a in \"$@\"; do\n"
            "  case \"$a\" in -Pmodport.sessionBuildDirectory=*) has_sbd=1 ;; esac\n"
            "done\n"
            "while [ $# -gt 0 ]; do\n"
            "  if [ \"$1\" = \"--init-script\" ]; then init=\"$2\"; shift; fi\n"
            "  shift\n"
            "done\n"
            "if [ \"$has_sbd\" -ne 1 ]; then mkdir -p /workspace/build/fail; exit 2; fi\n"
            "python3 - \"$init\" <<'PY'\n"
            "import json, os, pathlib, re, sys\n"
            "t = open(sys.argv[1], encoding='utf-8').read()\n"
            "nonce = re.search(r\"modport\\.probe\\.nonce', '([0-9a-f]+)'\", t).group(1)\n"
            "exe = re.search(r\"modport\\.probe\\.executionId', '([^']+)'\", t).group(1)\n"
            "w = pathlib.Path(os.environ['MODPORT_TARGET_RUNTIME_DIR']) / 'games/runServer/world'\n"
            "w.mkdir(parents=True, exist_ok=True)\n"
            "(w / 'dirty.txt').write_text(exe)\n"
            "rep = {'schema_version':1,'kind':'neoforge_probe_report','acceptance_evidence':False,\n"
            "       'side':'server','execution_id':exe,'nonce':nonce,'status':'failed',\n"
            "       'loaded_mods':[],'missing_mods':['demo'],'runtime_registries':{},'exercised_counts':{},'errors':['boom']}\n"
            "print('MODPORT_NEOFORGE_PROBE ' + json.dumps(rep), flush=True)\n"
            "PY\nexit 0\n"
        )
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            storage, root = base / "storage", base / "run"
            ws = root / "ws"
            storage.mkdir()
            ws.mkdir(parents=True)
            (root / "artifacts").mkdir(parents=True)
            (root / "logs").mkdir()
            (ws / "gradlew").write_text(fake_gradlew, encoding="utf-8")
            (ws / "gradlew").chmod(0o755)
            jdk = storage / "cache/gradle/9.2.1/jdks/jdk-25/bin/java"
            jdk.parent.mkdir(parents=True)
            jdk.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            jdk.chmod(0o755)
            manifest = {
                "minecraft_version": "26.1.2", "neoforge_version": "26.1.2.106", "gradle_version": "9.2.1", "java_version": "25",
                "java_toolchain": {"executable": "jdks/jdk-25/bin/java", "java_sha256": "0" * 64,
                                   "version_output": 'openjdk version "25.0.1"', "verification_log": "logs/java.log"},
                "source_commit": "a" * 40, "mdk_commit": "b" * 40, "sdk_version": "0.9.0.dev1", "workflow_version": 1,
                "request": {"source_repository": "https://example.invalid/demo.git", "source_revision": "HEAD",
                            "source_loader": "forge", "source_minecraft": "1.20.1", "target_loader": "neoforge",
                            "target_minecraft": "26.1.2", "mod_id": "demo"},
            }
            (root / "artifacts/locked-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            self.assertFalse((ws / "build").exists())
            with storage_root_context(storage):
                s1 = run_server_probe(root, ws, execution_id="probe-fail-1", manifest=manifest, mod_ids=["demo"], write_workspace_summary=False, timeout_seconds=60)
            self.assertEqual(0, s1["exit_code"])
            self.assertEqual("failed", s1["status"])
            env_root = storage / "test-environments/26.1.2/neoforge-26.1.2.106/default"
            self.assertEqual(0, json.loads((env_root / "current.json").read_text())["seq"])
            self.assertFalse((env_root / "committed/0/games/runServer/world/dirty.txt").exists())
            self.assertTrue(list((root / "artifacts/quarantined-runtime").rglob("*-quarantine-receipt.json")))

        # Writable outer launcher still omits -Pmodport.sessionBuildDirectory=
        ns: dict[str, Any] = {}
        exec(_GRADLE_LAUNCHER, ns)
        writable_env = nested_gradle_environment("/gradle-cache", "/launcher", build_root="/modport-build", build_cache="/bc", readonly_workspace=False)
        ro_env = nested_gradle_environment("/gradle-cache", "/launcher", build_root="/modport-build", build_cache="/bc", readonly_workspace=True)
        with tempfile.TemporaryDirectory() as bdir:
            writable_env["MODPORT_BUILD_ROOT"] = bdir
            ro_env["MODPORT_BUILD_ROOT"] = bdir
            outer_w = ns["command"](["/workspace/gradlew", ":compileJava"], writable_env)
            outer_ro = ns["command"](["/workspace/gradlew", ":runServer"], ro_env)
        self.assertFalse(any(a.startswith("-Pmodport.sessionBuildDirectory=") for a in outer_w))
        self.assertTrue(any(a.startswith("-Pmodport.sessionBuildDirectory=") for a in outer_ro))

    def test_r2_08_r2_09_r2_10_tags_function_neoforge_descriptor_era_and_forge_mdk_expand(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # R2-08: tags/functions plural flagged on MC >= 1.21 and codemod-renamed to tags/function
            ws = base / "ws-tags"
            fn_tag = ws / "src/main/resources/data/minecraft/tags/functions/load.json"
            fn_tag.parent.mkdir(parents=True)
            fn_tag.write_text('{"values":["demo:init"]}\n', encoding="utf-8")
            (ws / "src/main/resources/META-INF").mkdir(parents=True)
            (ws / "src/main/resources/META-INF/neoforge.mods.toml").write_text('modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0"\n', encoding="utf-8")
            tm = extract_tree_manifest(ws, fallback_mod_id="demo")
            self.assertEqual(["src/main/resources/data/minecraft/tags/functions/load.json"], tm["legacy_plural_datapack_paths"])
            fn_jar = base / "legacy-fn-tags.jar"
            with zipfile.ZipFile(fn_jar, "w") as zf:
                zf.writestr("META-INF/neoforge.mods.toml", 'modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n')
                zf.writestr("com/example/Demo.class", _build_synthetic_class("com/example/Demo"))
                zf.writestr("data/minecraft/tags/functions/load.json", '{"values":["demo:init"]}\n')
            jm_fn = extract_jar_manifest(fn_jar, fallback_mod_id="demo", target_loader="neoforge")
            self.assertEqual(["data/minecraft/tags/functions/load.json"], jm_fn["legacy_plural_datapack_paths"])
            al = align_manifests(None, tm, jm_fn, mod_id="demo", target_minecraft="1.21.1", target_loader="neoforge")
            self.assertEqual("failed", al["status"])
            self.assertIn("unmigrated_legacy_datapack_directory", {v["code"] for v in al["violations"]})

            src_id = VersionIdentity("1.20.1", "forge", "47.3.0")
            tgt_id = VersionIdentity("1.21.1", "neoforge", "21.1.90")
            plan = plan_codemod(
                ws,
                source_identity=src_id,
                target_identity=tgt_id,
                rules=loader_transition_rules(src_id, tgt_id, mode="transform", workspace=ws),
            )
            apply_codemod(ws, plan)
            self.assertFalse(fn_tag.exists())
            self.assertTrue((ws / "src/main/resources/data/minecraft/tags/function/load.json").is_file())

            # R2-09: NeoForge 1.20.4 uses mods.toml, 1.20.5/1.20.6 requires neoforge.mods.toml
            for mc, good_desc, bad_desc in (
                ("1.20.4", "META-INF/mods.toml", "META-INF/neoforge.mods.toml"),
                ("1.20.5", "META-INF/neoforge.mods.toml", "META-INF/mods.toml"),
                ("1.20.6", "META-INF/neoforge.mods.toml", "META-INF/mods.toml"),
            ):
                good_jar = base / f"good-{mc}.jar"
                bad_jar = base / f"bad-{mc}.jar"
                for jp, dp in ((good_jar, good_desc), (bad_jar, bad_desc)):
                    with zipfile.ZipFile(jp, "w") as zf:
                        zf.writestr(dp, 'modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n')
                        zf.writestr("com/example/Demo.class", _build_synthetic_class("com/example/Demo"))
                g_al = align_manifests(None, None, extract_jar_manifest(good_jar, target_loader="neoforge"), mod_id="demo", target_minecraft=mc, target_loader="neoforge")
                b_al = align_manifests(None, None, extract_jar_manifest(bad_jar, target_loader="neoforge"), mod_id="demo", target_minecraft=mc, target_loader="neoforge")
                self.assertEqual("passed", g_al["status"], (mc, g_al))
                self.assertEqual("failed", b_al["status"], (mc, b_al))

            # R2-10: Synthesized Forge MDK has processResources placeholder expansion
            forge_skel = synthesize_target_mdk_skeleton(
                target_loader="forge", minecraft_version="1.20.1", loader_version="47.3.0", java_version="17", gradle_version="8.8"
            )
            self.assertIn("processResources", forge_skel["build.gradle"])
            self.assertIn("META-INF/mods.toml", forge_skel["build.gradle"])
            self.assertIn("expand replaceProperties", forge_skel["build.gradle"])

    def test_r2_11_r2_12_mixin_declared_only_members_symlink_root_and_package_dir_names(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            dep_jar = base / "mc.jar"
            with zipfile.ZipFile(dep_jar, "w") as zf:
                zf.writestr(
                    "net/minecraft/world/entity/Entity.class",
                    _build_synthetic_class(
                        "net/minecraft/world/entity/Entity",
                        methods=(("<init>", "()V"), ("tick", "()V"), ("baseSecret", "()V")),
                        fields=(("tickCount", "I"),),
                    ),
                )
                zf.writestr(
                    "net/minecraft/world/entity/LivingEntity.class",
                    _build_synthetic_class(
                        "net/minecraft/world/entity/LivingEntity",
                        super_name="net/minecraft/world/entity/Entity",
                        methods=(("<init>", "()V"), ("aiStep", "()V")),
                    ),
                )

            real_ws = base / "real_ws"
            # Package path intentionally uses 'target', 'run', 'out', and 'build' segments (R2-12)
            mixin_java = real_ws / "src/main/java/com/demo/target/run/out/build/LivingMixin.java"
            mixin_java.parent.mkdir(parents=True)
            mixin_java.write_text(
                "package com.demo.target.run.out.build;\n"
                "import org.spongepowered.asm.mixin.Mixin;\n"
                "import org.spongepowered.asm.mixin.Shadow;\n"
                "import org.spongepowered.asm.mixin.gen.Accessor;\n"
                "import org.spongepowered.asm.mixin.gen.Invoker;\n"
                "import org.spongepowered.asm.mixin.injection.At;\n"
                "import org.spongepowered.asm.mixin.injection.Inject;\n"
                "@Mixin(net.minecraft.world.entity.LivingEntity.class)\n"
                "public abstract class LivingMixin {\n"
                "    @Shadow private int tickCount;\n"
                "    @Inject(method = \"tick()V\", at = @At(\"HEAD\")) private void onTick() {}\n"
                "    @Inject(method = \"aiStep()V\", at = @At(value = \"INVOKE\", target = \"Lnet/minecraft/world/entity/LivingEntity;tick()V\")) private void onStep() {}\n"
                "    @Invoker(\"baseSecret\") abstract void callBaseSecret();\n"
                "}\n",
                encoding="utf-8",
            )
            cfg = real_ws / "src/main/resources/demo.mixins.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(
                json.dumps({"package": "com.demo.target.run.out.build", "mixins": ["LivingMixin"]}),
                encoding="utf-8",
            )

            link_ws = base / "ws_symlink"
            link_ws.symlink_to(real_ws, target_is_directory=True)
            report = verify_mixin_targets(link_ws, jar_paths=[dep_jar])
            self.assertTrue(report["mixin_check_complete"])
            self.assertEqual(1, report["checked_mixins"])
            kinds = {m["mismatch_kind"] for m in report["mismatches"]}
            self.assertIn("missing_shadow_field", kinds)
            self.assertIn("missing_injector_method", kinds)
            self.assertIn("missing_invoker_method", kinds)
            # @At(INVOKE) on LivingEntity;tick()V resolves across hierarchy and must NOT report missing_at_invoke_target
            self.assertNotIn("missing_at_invoke_target", kinds)

            dangling = base / "dangling_ws"
            dangling.symlink_to(base / "does_not_exist")
            bad_rep = verify_mixin_targets(dangling, jar_paths=[dep_jar])
            self.assertFalse(bad_rep["mixin_check_complete"])

    def test_r2_13_continue_and_reopen_with_start_stage_release_run_level_waits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for idx, fn in enumerate((
                lambda r, rid: lifecycle.continue_run(r, rid, reason="unblock", start_stage="target_verify"),
                lambda r, rid: lifecycle.reopen_run(r, rid, reason="unblock", start_stage="target_verify"),
            )):
                root = Path(td) / f"r-{idx}"
                rid = f"run-{idx}"
                req = MigrationRequest("demo", "https://example.invalid/demo.git", "1.20.1", "1.21.1")
                MigrationOperations().submit(req, run_dir=root, run_id=rid)
                eng = open_modport_workflow_engine(root, enable_dbos=False)
                try:
                    eng.store.register_or_invalidate_ticket(
                        run_id=rid, ticket_id="root/target_verify", scope_path="root",
                        role="target_verify", instance_key=None, kind="step",
                        reworkable=False, owner_loop_key=None, input_digest="d1", input_lineage=[], payload={},
                    )
                    eng.store.settle_ticket(
                        run_id=rid, ticket_id="root/target_verify", rev=1, role="target_verify",
                        instance_key=None, input_digest="d1", input_lineage=[],
                        data={"preflight_status": "passed", "alignment_status": "passed", "server_probe_status": "passed", "client_probe_status": "passed"},
                        artifacts={}, git_commit=None, session_id=None, invocation_id=None,
                    )
                    eng.store.open_wait(rid, "external:operator_gate", payload={"reason": "gate"})
                    eng.store.update_run_status(rid, "waiting")
                finally:
                    eng.close()
                fn(root, rid)
                obs = lifecycle.read_driver_observation_readonly(root, rid)
                self.assertEqual("running", obs["status"])
                self.assertEqual([], obs["open_waits"])

    def test_r2_14_wrapped_and_supervisor_budget_errors_enforce_hard_stop(self) -> None:
        from dispatcher_sdk import ApplicationSpec, BudgetSpec
        from dispatcher_sdk.adapters.callable import CallableAgentAdapter
        from dispatcher_sdk.workflows import SupervisionPolicy

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "sup-budget"
            root.mkdir()
            spec = ApplicationSpec.from_mapping({
                "schema_version": 1,
                "agents": {"supervisor": {"runtime": {"name": "tok"}, "reworkable": False}},
            })

            def _sup_exec(req, hp):
                del req
                hp.charge_turn(tokens=800, input_tokens=700, output_tokens=100)
                return {"action": "abort", "reason": "stop"}

            app = AgentApp(
                spec=spec,
                state_dir=root / "sdk",
                adapters={"tok": CallableAgentAdapter(_sup_exec)},
            )

            @step(name="fail_step")
            def s_fail(ctx):
                del ctx
                raise RuntimeError("step boom")

            r_sup = Role("supervisor", reworkable=False)

            @workflow(name="sup_budget_wf", supervision=SupervisionPolicy(supervisor=r_sup, max_retries=1))
            async def sup_budget_wf(ctx):
                del ctx
                return (await s_fail()).data

            eng = WorkflowEngine(state_dir=root / "sdk", agent_app=app, enable_dbos=False)
            try:
                eng.configure_run_budget("b1", BudgetSpec(tokens=500))
                res = eng.run(sup_budget_wf, run_id="b1", raise_on_park=False)
                self.assertEqual("failed", res.status)
                run_row = eng.store.get_run("b1")
                self.assertTrue(lifecycle.is_hard_stop_error(run_row["error"]), run_row["error"])
            finally:
                eng.close()
                app.close()

            # Check read_sdk_token_budget_readonly marks exhausted=True on failed BudgetError run
            run_dir = Path(td) / "mp-budget"
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.20.1", "1.21.1",
                workflow_mode="skill_generation", skill_kind="platform",
                budget=Budget(max_seconds=3600, max_tokens=1000, max_rework_rounds=1, execution_max_attempts=1),
            )
            MigrationOperations().submit(req, run_dir=run_dir, run_id="mp-b1")
            mp_eng = open_modport_workflow_engine(run_dir, enable_dbos=False)
            try:
                mp_eng.configure_run_budget("mp-b1", BudgetSpec(tokens=1000))
                mp_eng.budget.charge(mp_eng.run_budget_scope_id("mp-b1"), tokens=800)
                mp_eng.store.update_run_status(
                    "mp-b1",
                    "failed",
                    error={"type": "WorkflowExecutionError", "error_type": "BudgetError", "message": "tokens budget exceeded: 1100 > 1000"},
                )
            finally:
                mp_eng.close()
            tb = read_sdk_token_budget_readonly(run_dir, "mp-b1")
            self.assertTrue(tb["exhausted"], tb)
            rec = lifecycle.watchdog_recover(run_dir, "mp-b1")
            self.assertEqual("terminal", rec["status"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux OFD driver lock semantics")
    def test_r2_15_r2_16_non_stealing_liveness_probe_and_watchdog_lock_contention(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "lease-race"
            root.mkdir()
            (root / ".modport-driver.lock").touch()
            ctx = mp.get_context("fork")
            stop = ctx.Event()
            obs_proc = ctx.Process(target=_observer_loop, args=(str(root), stop))
            obs_proc.start()
            busy = 0
            try:
                t_end = time.monotonic() + 1.0
                while time.monotonic() < t_end:
                    try:
                        with DriverLease(root, "r-15"):
                            pass
                    except DriverLeaseBusyError:
                        busy += 1
            finally:
                stop.set()
                obs_proc.join(5)
            self.assertEqual(0, busy)

            # R2-16: watchdog_recover & DesktopWatchdog.step() handle continuation & driver lock contention
            state = DesktopState(Path(td) / "desktop")
            iid = "desktop-" + ("6" * 32)
            rdir = state.run_dir(iid)
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.20.1", "1.21.1",
                workflow_mode="skill_generation", skill_kind="platform",
            )
            MigrationOperations().submit(req, run_dir=rdir, run_id=iid)
            state.register(iid, "Demo")
            eng = open_modport_workflow_engine(rdir, enable_dbos=False)
            try:
                r = eng.store.get_run(iid)
                lease = acquire_run_lease(eng.store, iid, "d1", request_json=json.dumps(r["request"], sort_keys=True, separators=(",", ":")))
                eng.store.update_run_status(iid, "failed", error={"type": "RuntimeError", "message": "boom"})
                release_run_lease(eng.store, lease)
            finally:
                eng.close()
            wd = DesktopWatchdog(state, iid, respawn_driver=lambda _: {"kind": "worker", "pid": 1})
            with patch("modport.desktop_driver.process_identity_state", return_value=False):
                with workspace_lock(rdir / ".locks" / "continuation"):
                    step_res = wd.step()
                self.assertEqual("recovery_blocked", step_res["reason"])
            with hold_driver_lock_nonblocking(rdir):
                rec_res = lifecycle.watchdog_recover(rdir, iid)
            self.assertEqual("blocked", rec_res["status"])

    def test_r2_17_r2_18_terminal_workspace_reservation_release_and_monotonic_cancel_race(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            state = DesktopState(base / "desktop")
            for idx, final_status in enumerate(("succeeded", "cancelled"), 1):
                ws_dir = base / f"ws-{idx}"
                ws_dir.mkdir()
                iid = "desktop-" + (str(idx) * 32)
                rdir = state.run_dir(iid)
                req = MigrationRequest("demo", "https://example.invalid/demo.git", "1.20.1", "1.21.1", workflow_mode="skill_generation", skill_kind="platform")
                MigrationOperations().submit(req, run_dir=rdir, run_id=iid)
                state.register(iid, "Demo")
                state.reserve_workspace(iid, ws_dir)
                eng = open_modport_workflow_engine(rdir, enable_dbos=False)
                try:
                    r = eng.store.get_run(iid)
                    lease = acquire_run_lease(eng.store, iid, "drv-1", request_json=json.dumps(r["request"], sort_keys=True, separators=(",", ":")))
                    if final_status == "succeeded":
                        eng.store.update_run_status(iid, "succeeded", result={"ok": True})
                    release_run_lease(eng.store, lease)
                finally:
                    eng.close()
                if final_status == "succeeded":
                    hdr = json.loads((rdir / "run.json").read_text(encoding="utf-8"))
                    hdr["watchdog_policy"] = {"enabled": False}
                    (rdir / "run.json").write_text(json.dumps(hdr), encoding="utf-8")
                    _publish_worker_terminal(state, hdr, read_run_snapshot_readonly(rdir, iid))
                else:
                    MigrationOperations().cancel(rdir, iid)
                    PersistentSupervisor(state).suppress_watchdog(iid, reason="user_cancelled")
                    DesktopWatchdog(state, iid).step()
                # Re-reserving ws_dir under a new instance must succeed immediately
                new_iid = "desktop-" + (chr(ord("a") + idx) * 32)
                state.register(new_iid, "Next")
                state.reserve_workspace(new_iid, ws_dir)

            # R2-18: concurrent cancel_run during ensure_run_driver_active stays cancelled & stopped
            iid_race = "desktop-" + ("f" * 32)
            rdir_race = state.run_dir(iid_race)
            MigrationOperations().submit(
                MigrationRequest("demo", "https://example.invalid/demo.git", "1.20.1", "1.21.1", workflow_mode="skill_generation", skill_kind="platform"),
                run_dir=rdir_race, run_id=iid_race,
            )
            state.register(iid_race, "Race")
            real_managed = ds_mod.managed_state
            raced: list[bool] = []

            def racing_managed(hdr):
                s = real_managed(hdr)
                if not raced:
                    raced.append(True)
                    lifecycle.cancel_run(rdir_race, iid_race, reason="user_cancelled")
                    state.request_stop(iid_race)
                    (rdir_race / "desktop-watchdog-control.json").write_text(
                        json.dumps({"instance": iid_race, "suppressed": True, "reason": "user_cancelled"}),
                        encoding="utf-8",
                    )
                return s

            spawned: list[str] = []

            class _SupStub:
                def check(self):
                    return (False, "none")

                def command(self, inst_id: str) -> list[str]:
                    spawned.append(inst_id)
                    return ["/bin/true"]

            with patch.object(ds_mod, "managed_state", side_effect=racing_managed):
                out = lifecycle.ensure_run_driver_active(rdir_race, iid_race, supervisor=_SupStub())
            self.assertFalse(out["driver_launched"])
            self.assertEqual([], spawned)
            self.assertEqual("stopped", state.get(iid_race)["desired_state"])
            self.assertTrue(json.loads((rdir_race / "desktop-watchdog-control.json").read_text())["suppressed"])

    def test_r2_19_r2_21_r2_22_invalidated_rework_target_and_consumed_inline_faults_on_reopen_recover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve() / "r-inv"
            req = MigrationRequest("demo", "https://example.invalid/demo.git", "1.20.1", "1.21.1")
            MigrationOperations().submit(req, run_dir=root, run_id="r-inv")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                for unit, st in (("u1", "settled"), ("u2", "invalidated")):
                    tid = f"root/coder[{unit}]"
                    eng.store.register_or_invalidate_ticket(
                        run_id="r-inv", ticket_id=tid, scope_path="root", role="coder",
                        instance_key=unit, kind="role", reworkable=True, owner_loop_key=None,
                        input_digest=f"d-{unit}", input_lineage=[], payload={},
                    )
                    if st == "settled":
                        eng.store.settle_ticket(
                            run_id="r-inv", ticket_id=tid, rev=1, role="coder", instance_key=unit,
                            input_digest=f"d-{unit}", input_lineage=[],
                            data={"unit": unit, "status": "completed", "touched_files": []},
                            artifacts={}, git_commit=None, session_id=None, invocation_id=None,
                        )
                    else:
                        eng.store.set_ticket_state("r-inv", tid, "invalidated")
                eng.store.update_run_status("r-inv", "parked_action_required", parked_report={"reason": "fix u1"})
            finally:
                eng.close()

            rec = lifecycle.inspect_rework_recommendation_readonly(root, "r-inv")
            avail_ids = {t["ticket_id"] for t in rec["available_targets"]}
            self.assertIn("root/coder[u1]", avail_ids)
            self.assertNotIn("root/coder[u2]", avail_ids)
            with self.assertRaisesRegex(ValueError, r"coder\[u2\].*invalidated"):
                lifecycle.submit_rework_or_unblock(root, "r-inv", target_ticket_ids=["coder[u2]"], instructions="bad")

            # R2-21 & R2-22: real subwf_probe_prepare does not re-execute historical faulted attempts on reopen_run or recover_failed_run
            from modport.sdk_workflows import step_environment, step_source
            from modport.triad_contracts import AGENT_ROLES, STEPS

            def _mk_probe_handler(role_name: str, fn, call_log: list[str]):
                handle = STEPS.get(role_name) or AGENT_ROLES[role_name]

                def _wrapped(ctx, *args, **kw):
                    call_log.append(f"{role_name}:{getattr(ctx, 'ticket_id', '?')}")
                    out = fn(ctx, *args, **kw)
                    for art_name, decl in handle.declared_artifacts.items():
                        p = Path(ctx.workspace) / decl.path
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(json.dumps({"artifact": art_name}), encoding="utf-8")
                    return out

                return _wrapped

            src_out = {
                "mod_id": "demo", "source_commit": "a" * 40, "source_minecraft": "1.20.1", "target_minecraft": "1.21.1",
                "source_loader": "forge", "target_loader": "neoforge", "workflow_mode": "migration",
            }
            env_out = {"minecraft_version": "1.21.1", "neoforge_version": "21.1.1", "java_version": 21, "gradle_version": "8.10"}
            prep_out = {
                "status": "needs_adapt", "source": "template", "needs_adapt": True, "target_loader": "neoforge",
                "target_minecraft": "1.21.1", "loader_version": "21.1.1", "phase": "compile", "errors": ["x"],
            }

            @workflow(name="probe_recover_and_reopen_wf")
            async def probe_recover_and_reopen_wf(ctx, req: dict):
                s = await step_source(req)
                e = await step_environment(source=s)
                return (await subwf_probe_prepare(env=e, source=s)).data

            # R2-22: recover_failed_run after transient probe_lock error does not re-execute faulted e0_a1
            calls_rec: list[str] = []
            fail_lock = [True]

            def _adapt_rec(ctx, **kw):
                del ctx
                if kw.get("attempt", 0) == 1:
                    raise RuntimeError("attempt 1 compile fault")
                return {"status": "submitted", "target_loader": "neoforge", "files_written": ["A.java"]}

            def _lock_rec(ctx, **kw):
                del ctx, kw
                if fail_lock[0]:
                    fail_lock[0] = False
                    raise RuntimeError("transient lock io fault")
                return {"status": "locked", "locked_dir": "/x", "source": "adapted"}

            weng = WorkflowEngine(
                state_dir=Path(td).resolve() / "r-probe-recover" / "sdk",
                handlers={
                    "source": _mk_probe_handler("source", lambda ctx, *_a, **_k: dict(src_out), calls_rec),
                    "environment": _mk_probe_handler("environment", lambda ctx, **_k: dict(env_out), calls_rec),
                    "probe_prepare": _mk_probe_handler("probe_prepare", lambda ctx, **_k: dict(prep_out), calls_rec),
                    "probe_adapter": _mk_probe_handler("probe_adapter", _adapt_rec, calls_rec),
                    "probe_validate": _mk_probe_handler("probe_validate", lambda ctx, **_k: {"status": "passed", "phase": "ok", "errors": []}, calls_rec),
                    "probe_lock": _mk_probe_handler("probe_lock", _lock_rec, calls_rec),
                },
                enable_dbos=False,
            )
            try:
                r1 = weng.run(probe_recover_and_reopen_wf, {"run_id": "pr-1"}, run_id="pr-1", raise_on_park=False)
                self.assertEqual("failed", r1.status)
                calls_rec.clear()
                cur = weng.store.get_run("pr-1")
                weng.recover_failed_run("pr-1", reason="auto", expected_epoch=0, expected_revision=cur["revision"])
                r2 = weng.run(probe_recover_and_reopen_wf, {"run_id": "pr-1"}, run_id="pr-1", raise_on_park=False)
                self.assertEqual("succeeded", r2.status)
                self.assertEqual([], [c for c in calls_rec if c.startswith("probe_adapter:")])
            finally:
                weng.close()

            # R2-21: reopen_run(reset_stage=None) after 10 adapter faults does not re-execute e0_*
            calls_reopen: list[str] = []
            adapter_ok = [False]

            def _adapt_reopen(ctx, **kw):
                del ctx, kw
                if not adapter_ok[0]:
                    raise RuntimeError("model 503")
                return {"status": "submitted", "target_loader": "neoforge", "files_written": ["A.java"]}

            reng = WorkflowEngine(
                state_dir=Path(td).resolve() / "r-probe-reopen" / "sdk",
                handlers={
                    "source": _mk_probe_handler("source", lambda ctx, *_a, **_k: dict(src_out), calls_reopen),
                    "environment": _mk_probe_handler("environment", lambda ctx, **_k: dict(env_out), calls_reopen),
                    "probe_prepare": _mk_probe_handler("probe_prepare", lambda ctx, **_k: dict(prep_out), calls_reopen),
                    "probe_adapter": _mk_probe_handler("probe_adapter", _adapt_reopen, calls_reopen),
                    "probe_validate": _mk_probe_handler("probe_validate", lambda ctx, **_k: {"status": "passed", "phase": "ok", "errors": []}, calls_reopen),
                    "probe_lock": _mk_probe_handler("probe_lock", lambda ctx, **_k: {"status": "locked", "locked_dir": "/x", "source": "adapted"}, calls_reopen),
                },
                enable_dbos=False,
            )
            try:
                p1 = reng.run(probe_recover_and_reopen_wf, {"run_id": "pr-2"}, run_id="pr-2", raise_on_park=False)
                self.assertEqual("parked_action_required", p1.status)
                calls_reopen.clear()
                reng.reopen_run("pr-2", reason="fixed model", reset_stage=None, release_waits=True, allow_cancelled=False)
                adapter_ok[0] = True
                p2 = reng.run(probe_recover_and_reopen_wf, {"run_id": "pr-2"}, run_id="pr-2", raise_on_park=False)
                self.assertEqual("succeeded", p2.status)
                self.assertEqual([], [c for c in calls_reopen if c.startswith("probe_adapter:") and "[e0_" in c])
            finally:
                reng.close()

    def test_r2_20_owned_paths_exact_overlap_and_charclass_validation(self) -> None:
        for bad in ("src/[]Foo.java", "src/[!]Foo.java", "src/[z-a].java", "src/[a/b].java"):
            with self.assertRaises(ValueError):
                _path(bad)
            self.assertFalse(matches_owned_pattern("src/aFoo.java", bad))

        self.assertTrue(_patterns_overlap("src/main/**.java/**", "src/main/client"))
        self.assertFalse(matches_owned_pattern("src.java", "src/**.java"))
        self.assertFalse(_patterns_overlap("src/**.java", "src.java"))
        with self.assertRaises(ValueError):
            _normalize_plan_tasks({
                "tasks": [
                    {"id": "u1", "owned_paths": ["src/main/**.java/**"]},
                    {"id": "u2", "owned_paths": ["src/main/client"]},
                ]
            })

        segs = ("src", "main", "**", "*", "*.java", "**.java", "client", "[A-Z]*.java")
        conc_segs = ("src", "main", "client", "Foo.java", "Bar.java")
        pats = sorted({
            _path("/".join(c))
            for d in (1, 2)
            for c in itertools.product(segs, repeat=d)
        })
        concs = ["/".join(c) for d in (1, 2, 3) for c in itertools.product(conc_segs, repeat=d)]
        matched = {p: frozenset(c for c in concs if matches_owned_pattern(c, p)) for p in pats}
        for i, a in enumerate(pats):
            for b in pats[i + 1 :]:
                if matched[a] & matched[b]:
                    self.assertTrue(_patterns_overlap(a, b), f"Missed overlap: {a!r} vs {b!r} on {sorted(matched[a] & matched[b])[0]!r}")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc environ & watchdog process semantics")
    def test_r2_23_r2_24_r2_25_kill9_lease_recovery_and_watchdog_prelease_retries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            # R2-23: cow_runtime=False occupied.json recovered once SIGKILLed wrapper & child are dead
            storage = base / "storage"
            cache_dir = storage / "cache/minecraft/1.21.1/static"
            run_dir = base / "run-lease"
            run_dir.mkdir(parents=True)
            open_modport_workflow_engine(run_dir, enable_dbos=False).close()
            ws = run_dir / "ws"
            ws.mkdir()
            owner = {
                "run_dir": str(run_dir), "run_id": "r1", "task_id": None,
                "state_path": str(sdk_state_db_path(run_dir)), "source_id": "modport-sdk-0.9",
                "execution_id": "exec-r2-23", "attempt": 1, "fence": 1,
            }
            layout = SharedEnvironmentLayout(storage, storage / "cache", None, None, cache_dir, None, None, None, cow_runtime=False)
            child_pid_file = base / "child.pid"
            payload_cmd = [
                sys.executable, "-c",
                f"import os, time; open({str(child_pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)",
            ]
            argv = prepare_leased_command(payload_cmd, layout=layout, cwd=ws, spec_path=ws / "spec.json", deadline_epoch=time.time() + 120, owner=owner)
            proc = subprocess.Popen(argv, start_new_session=True)
            marker = storage / ".modport-shared-locks" / cache_dir.relative_to(storage) / "occupied.json"
            for _ in range(100):
                if marker.exists() and child_pid_file.exists():
                    break
                time.sleep(0.03)
            self.assertTrue(marker.exists())
            child_pid = int(child_pid_file.read_text())
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
            # While descendant is still alive, lease MUST remain occupied!
            with self.assertRaises(SharedEnvironmentOccupied):
                with shared_environment_lease(storage, [cache_dir], deadline_epoch=time.time() + 2):
                    pass
            os.kill(child_pid, signal.SIGKILL)
            for _ in range(50):
                if not Path(f"/proc/{child_pid}").exists():
                    break
                time.sleep(0.03)
            with shared_environment_lease(storage, [cache_dir], deadline_epoch=time.time() + 5):
                self.assertFalse(marker.exists())

            # R2-24 & R2-25: DesktopWatchdog retries pre-lease failures and unstarted Runs without driver_history
            state = DesktopState(base / "desktop")
            iid = "desktop-" + ("d" * 32)
            rdir = state.run_dir(iid)
            MigrationOperations().submit(
                MigrationRequest(
                    "demo", "https://example.invalid/demo.git", "1.20.1", "1.21.1",
                    workflow_mode="skill_generation", skill_kind="platform",
                    budget=Budget(max_seconds=3600, max_rework_rounds=1, execution_max_attempts=1),
                ),
                run_dir=rdir, run_id=iid,
            )
            state.register(iid, "Unstarted")
            save_host_environment(state, iid, {})
            spawns = [0]
            now = [time.time()]
            wd = DesktopWatchdog(state, iid, clock=lambda: now[0], respawn_driver=lambda _: spawns.__setitem__(0, spawns[0] + 1) or {"kind": "w", "pid": 0})
            now[0] += 2
            self.assertEqual("driver_unknown", wd.step()["reason"])
            self.assertEqual(0, spawns[0])
            now[0] += 60
            self.assertEqual("dead_driver_restarted", wd.step()["reason"])
            self.assertEqual(1, spawns[0])
            now[0] += 30
            self.assertEqual("dead_driver_restarted", wd.step()["reason"])
            self.assertEqual(2, spawns[0])
            now[0] += 3600
            self.assertEqual("original_budget_settlement_requested", wd.step()["reason"])
            self.assertEqual(3, spawns[0])
            now[0] += 30
            term = wd.step()
            self.assertEqual("terminal", term["state"])
            self.assertEqual("original_budget_exhausted", term["reason"])

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bwrap"), "requires Linux bubblewrap")
    def test_r2_26_r2_27_r2_28_r2_29_mdk_staging_readonly_pin_wrapper_isolation_and_crashed_tx_quarantine(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            # R2-26: interrupted MDK git clone leaves no broken toolchains/mdk
            root_env = base / "run-env"
            ws_env = root_env / "ws"
            (ws_env / ".modport/in").mkdir(parents=True)
            (root_env / "logs").mkdir(parents=True)
            (root_env / ".modport/sdk/blobs/objects").mkdir(parents=True)
            req = {
                "source_repository": "https://example.invalid/demo.git", "source_revision": "HEAD",
                "source_loader": "forge", "source_minecraft": "1.20.1", "target_loader": "neoforge",
                "target_minecraft": "1.21.1", "mod_id": "demo",
            }
            (ws_env / ".modport/in/source.json").write_text(json.dumps({"request": req, "source_commit": "a" * 40}), encoding="utf-8")
            ctx_env = SimpleNamespace(
                workspace=ws_env, blobs=SimpleNamespace(root=root_env / ".modport/sdk/blobs/objects"),
                ticket_id="environment", _cancel_check=None,
            )
            xml = b"<metadata><versioning><versions><version>21.1.77</version></versions></versioning></metadata>"
            real_exec = be_mod._exec

            clone_intercepted = {"count": 0}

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

            def interrupted_clone(args, **kw):
                seq = list(args)
                if _git_subcmd(seq) == "clone":
                    clone_intercepted["count"] += 1
                    subprocess.run(["git", "init", "-q", str(seq[-1])], check=True)
                    raise subprocess.TimeoutExpired(seq, kw.get("timeout"))
                return real_exec(args, **kw)

            with (
                storage_root_context(base / "storage-env"),
                patch.object(be_mod, "_resolve_neoforge_metadata", return_value=(xml, {"kind": "test"})),
                patch.object(be_mod, "_exec", side_effect=interrupted_clone),
            ):
                with self.assertRaises(subprocess.TimeoutExpired):
                    be_mod.step_environment.fn(ctx_env, source={"target_minecraft": "1.21.1", "target_loader": "neoforge"})
            self.assertEqual(1, clone_intercepted["count"])
            self.assertFalse((root_env / "toolchains/mdk").exists())

            # R2-28: _provision_gradle_wrapper_files never copies gradle-wrapper.jar or gradlew from sibling Runs
            other_run_wrap = base / "runs/other/worktrees/source/gradle/wrapper"
            other_run_wrap.mkdir(parents=True)
            (other_run_wrap / "gradle-wrapper.jar").write_bytes(b"UNTRUSTED_OTHER_RUN_JAR")
            (base / "runs/other/worktrees/source/gradlew").write_text("#!/bin/sh\necho untrusted\n", encoding="utf-8")
            this_mdk = base / "runs/this/toolchains/mdk"
            this_mdk.mkdir(parents=True)
            with storage_root_context(base / "empty-storage"):
                _provision_gradle_wrapper_files(this_mdk)
            self.assertFalse((this_mdk / "gradle/wrapper/gradle-wrapper.jar").exists())
            self.assertNotIn("untrusted", (this_mdk / "gradlew").read_text(encoding="utf-8"))

            # R2-27: readonly baseline pin protects mount_source across >= KEEP_BASELINES commits until wrapper runs
            storage_cow = base / "storage-cow"
            run_a = base / "run-a"
            ws_a = run_a / "ws"
            run_b = base / "run-b"
            storage_cow.mkdir()
            ws_a.mkdir(parents=True)
            run_b.mkdir(parents=True)
            (run_a / "artifacts").mkdir(parents=True)
            manifest = {
                "minecraft_version": "26.1.2", "neoforge_version": "26.1.2.106", "gradle_version": "9.2.1",
                "java_version": "25", "source_commit": "a" * 40, "mdk_commit": "b" * 40,
                "sdk_version": "0.9.0.dev1", "workflow_version": 1, "request": req | {"target_minecraft": "26.1.2"},
            }
            (run_a / "artifacts/locked-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            op_a = {"stage_id": "coder", "run_dir": str(run_a), "command_id": "cmd-1", "payload": {"locked_manifest": manifest}, "options": {"deadline_epoch": time.time() + 60.0}}
            with storage_root_context(storage_cow):
                cmd = _sandboxed_build_command(run_a, ws_a, ["true"], operation=op_a, timeout_seconds=30.0)
                spec = json.loads(Path(cmd[cmd.index("--spec") + 1]).read_text(encoding="utf-8"))
                mount_src = Path(spec["runtime_tx"]["mount_source"])
                env_dir = storage_cow / "test-environments/26.1.2/neoforge-26.1.2.106"
                for i in range(4):
                    tx = begin_runtime_tx(env_dir, "default", execution_id=f"b-{i}", nonce=f"{i}" * 16)
                    settle_runtime_tx(run_b, tx, exit_code=0)
                self.assertTrue(mount_src.is_dir())
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(0, proc.returncode, proc.stderr)

            # R2-29: unsettled crashed CoW tx dir is quarantined on subsequent settlement
            env_crash = base / "env-crash"
            run_crash = base / "run-crash"
            run_crash.mkdir()
            (env_crash / "games/world").mkdir(parents=True)
            (env_crash / "games/world/level.dat").write_bytes(b"clean")
            tx_crashed = begin_runtime_tx(env_crash, "default", execution_id="root/target_verify", nonce="aaaa1111bbbb2222")
            assert tx_crashed.tx_dir is not None
            (tx_crashed.tx_dir / "games/world/crash-reports").mkdir(parents=True)
            (tx_crashed.tx_dir / "games/world/crash-reports/crash.txt").write_text("boom", encoding="utf-8")
            tx_retry = begin_runtime_tx(env_crash, "default", execution_id="root/target_verify", nonce="cccc3333dddd4444")
            self.assertEqual("committed", settle_runtime_tx(run_crash, tx_retry, exit_code=0)["outcome"])
            self.assertEqual([], list((env_crash / "default/tx").iterdir()))
            self.assertTrue(list((run_crash / "artifacts/quarantined-runtime").rglob("crash.txt")))

    def test_round2_review_hardening_gaps_and_cached_probe_javac(self) -> None:
        from dispatcher_sdk.agents.model_client import ModelClient, ModelTurnResponse
        from modport.build_environment import _is_valid_materialized_mdk
        from modport.goal_planning import compile_owned_pattern_branches
        from modport.handlers import _resolve_probe_metadata
        from modport.neoforge_probe import stage_probe_support
        from modport.probe_cache import publish_cached_probe, read_cached_probe
        from modport.probe_contract import expected_probe_files, probe_contract_document
        from modport.shared_environment import _verify_probe_tx_output
        from tests.test_probes_and_manifest_alignment import _find_cached_26_x_toolchain

        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()

            # 1. NeoForge 1.20.4 (<20.5) probe contract, templates, cache, lock, and JAR manifest use META-INF/mods.toml
            self.assertEqual(
                (
                    "src/modport/probe/ModPortProbeMod.java",
                    "src/modport/probe/ModPortProbeClient.java",
                    "resources/META-INF/mods.toml",
                ),
                expected_probe_files("neoforge", "1.20.4"),
            )
            tpl_1204 = _select_probe_templates(target_loader="neoforge", target_minecraft="1.20.4")
            self.assertIn("resources/META-INF/mods.toml", tpl_1204)
            self.assertNotIn("resources/META-INF/neoforge.mods.toml", tpl_1204)
            self.assertIn(
                "resources/META-INF/mods.toml",
                probe_contract_document("neoforge", "1.20.4", loader_version="20.4.237")["required_files"],
            )
            cache_root = base / "probe-cache-1204"
            publish_cached_probe(
                "neoforge", "1.20.4", "20.4.237", tpl_1204,
                validation_report={"status": "passed", "phase": "completed"},
                source="probe_adapter", cache_root=cache_root,
            )
            cached_1204 = read_cached_probe("neoforge", "1.20.4", "20.4.237", cache_root=cache_root)
            self.assertIsNotNone(cached_1204)
            assert cached_1204 is not None
            self.assertIn("resources/META-INF/mods.toml", cached_1204["files"])
            lock_root = base / "lock-1204"
            lock_probe_files(
                lock_root, tpl_1204, target_loader="neoforge", target_minecraft="1.20.4",
                metadata={"source": "probe_adapter", "target_minecraft": "1.20.4", "unverified_checks": ["negative_control_faulty_fixture"]},
            )
            staged_1204 = stage_probe_support(lock_root, "exe-1204", target_loader="neoforge", target_minecraft="1.20.4")
            self.assertEqual("locked", staged_1204["probe_source"])
            self.assertTrue((Path(staged_1204["host_dir"]) / "resources/META-INF/mods.toml").is_file())
            # Partial probe_meta dict with source only still backfills unverified_checks from locked-probe-manifest.json
            resolved_meta = _resolve_probe_metadata(lock_root, {"source": "probe_adapter"})
            self.assertEqual(["negative_control_faulty_fixture"], resolved_meta["probe_unverified_checks"])

            dual_jar = base / "dual-1204.jar"
            with zipfile.ZipFile(dual_jar, "w") as zf:
                zf.writestr("META-INF/mods.toml", 'modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n')
                zf.writestr("META-INF/neoforge.mods.toml", 'modLoader="javafml"\n[[mods]]\nmodId="${unexpanded}"\nversion="1.0.0"\n')
                zf.writestr("com/example/Demo.class", _build_synthetic_class("com/example/Demo"))
            jm_1204 = extract_jar_manifest(dual_jar, target_loader="neoforge", target_minecraft="1.20.4")
            self.assertEqual(["demo"], jm_1204["declared_mod_ids"])
            aligned_1204 = align_manifests(None, None, jm_1204, mod_id="demo", target_minecraft="1.20.4", target_loader="neoforge")
            self.assertEqual("passed", aligned_1204["status"], aligned_1204)

            # 2. Host-executed client probe report omitting client_diagnostics is rejected by contract validation
            no_diag_cli = {
                "status": "passed",
                "process_executed": True,
                "reached_title": True,
                "loaded_mods": ["demo"],
                "missing_mods": [],
                "runtime_registries": {k: [] for k in required_registry_keys("neoforge", "26.1.2")},
                "exercised_counts": {k: 0 for k in required_exercised_keys("client", "neoforge", "26.1.2")},
                "errors": [],
            }
            diag_errs = validate_probe_report_against_contract(
                no_diag_cli, side="client", expected_mods=["demo"], target_loader="neoforge", target_minecraft="26.1.2", expect_pass=True
            )
            self.assertTrue(any("lifecycle diagnostics" in e for e in diag_errs), diag_errs)

            # 3. _verify_probe_tx_output enforces contract keys on CoW settlement
            bad_tx_report = "MODPORT_NEOFORGE_PROBE " + json.dumps({
                "schema_version": 1, "kind": "neoforge_probe_report", "acceptance_evidence": False,
                "side": "server", "execution_id": "tx-1", "nonce": "n-tx", "status": "passed",
                "loaded_mods": ["demo"], "missing_mods": [],
                "runtime_registries": {}, "exercised_counts": {}, "errors": [],
            }) + "\n"
            tx_reasons = _verify_probe_tx_output(
                {
                    "side": "server", "execution_id": "tx-1", "nonce": "n-tx",
                    "expected_mods": ["demo"], "target_loader": "neoforge", "target_minecraft": "26.1.2",
                },
                bad_tx_report,
            )
            self.assertTrue(any("probe contract errors" in r for r in tx_reasons), tx_reasons)

            # 4. Post-hoc exceeded token budget persists actual spend across continue_run and prevents extra LLM call; DeadlineExceeded is hard-stop
            self.assertTrue(lifecycle.is_hard_stop_error({"type": "DeadlineExceeded", "message": "workflow deadline exceeded"}))

            class _Metered(ModelClient):
                def __init__(self, seq: list[int]) -> None:
                    self.seq = seq
                    self.calls = 0

                def complete_turn(self, messages, tools, **kw):
                    tok = self.seq[min(self.calls, len(self.seq) - 1)]
                    self.calls += 1
                    return ModelTurnResponse(text="not ready", tool_calls=[], input_tokens=tok, output_tokens=0)

            ds = DesktopState(base / "ds-budget")
            iid_b = "desktop-" + ("6" * 32)
            rdir_b = ds.run_dir(iid_b)
            req_b = MigrationRequest(
                mod_id="m", source_repository="https://example.invalid/m.git",
                source_minecraft="1.20.1", target_minecraft="1.21.1",
                workflow_mode="skill_generation", skill_kind="platform",
                budget=Budget(max_seconds=3600, max_tokens=1000, max_rework_rounds=0, execution_max_attempts=1),
            )

            def _hs(ctx, env):
                del env
                (ctx.workspace / ".modport/out").mkdir(parents=True, exist_ok=True)
                (ctx.workspace / ".modport/out/source.json").write_text('{"source_commit":"' + "a" * 40 + '"}', encoding="utf-8")
                (ctx.workspace / ".modport/out/source-manifest.json").write_text('{"declared_mod_ids":["m"]}', encoding="utf-8")
                return {
                    "mod_id": "m", "source_commit": "a" * 40, "source_minecraft": "1.20.1",
                    "target_minecraft": "1.21.1", "source_loader": "forge", "target_loader": "neoforge",
                    "workflow_mode": "skill_generation",
                }

            def _he(ctx, *, source):
                del source
                (ctx.workspace / ".modport/out").mkdir(parents=True, exist_ok=True)
                for fn in ("locked-manifest.json", "mdk-files.json", "deterministic-hints.json"):
                    (ctx.workspace / f".modport/out/{fn}").write_text("{}", encoding="utf-8")
                return {
                    "minecraft_version": "1.21.1", "neoforge_version": "21.1.100", "java_version": 21,
                    "gradle_version": "8.10", "target_loader": "neoforge", "loader_version": "21.1.100",
                }

            def _hsl(ctx, *, source, env):
                del source, env
                (ctx.workspace / ".modport/out").mkdir(parents=True, exist_ok=True)
                (ctx.workspace / ".modport/out/skill-lookup.json").write_text(
                    '{"store":".","requested_kinds":["platform"],"identities":{}}', encoding="utf-8"
                )
                return {"requested_kinds": ["platform"], "reusable_kinds": [], "identities": {}}

            mc = _Metered([800, 500, 800])
            ops_b = MigrationOperations(handlers={"source": _hs, "environment": _he, "skill_lookup": _hsl}, model_client=mc)
            ops_b.submit(req_b, run_dir=rdir_b, run_id=iid_b)
            ds.register(iid_b, "M")
            ops_b.resume(rdir_b, iid_b)
            self.assertEqual(2, mc.calls)
            tb_b = read_sdk_token_budget_readonly(rdir_b, iid_b)
            self.assertEqual(1300, tb_b["used_tokens"])
            self.assertTrue(tb_b["exhausted"])
            lifecycle.continue_run(rdir_b, iid_b, reason="attempt continue")
            self.assertTrue(read_sdk_token_budget_readonly(rdir_b, iid_b)["exhausted"])
            res_after = ops_b.resume(rdir_b, iid_b)
            self.assertEqual("failed", res_after.status)
            self.assertEqual(2, mc.calls)

            # 5. DesktopWatchdog post-deadline settlement transitions wf_runs to failed and releases workspace_reservations
            ws_local = base / "local-ws"
            ws_local.mkdir()
            iid_w = "desktop-" + ("5" * 32)
            rdir_w = ds.run_dir(iid_w)
            MigrationOperations().submit(
                MigrationRequest(
                    mod_id="m", source_repository="https://example.invalid/m.git",
                    source_minecraft="1.20.1", target_minecraft="1.21.1",
                    workflow_mode="skill_generation", skill_kind="platform",
                    budget=Budget(max_seconds=60, max_rework_rounds=0, execution_max_attempts=1),
                ),
                run_dir=rdir_w, run_id=iid_w,
            )
            ds.register(iid_w, "MW")
            ds.reserve_workspace(iid_w, ws_local)
            now_w = [time.time()]
            wd_w = DesktopWatchdog(ds, iid_w, clock=lambda: now_w[0], respawn_driver=lambda _: {"kind": "w", "pid": 0})
            now_w[0] += 120
            self.assertEqual("original_budget_settlement_requested", wd_w.step()["reason"])
            now_w[0] += 30
            with workspace_lock(rdir_w / ".locks" / "continuation"):
                busy_step = wd_w.step()
                self.assertEqual("running", busy_step["state"])
                self.assertEqual("budget_settlement_lock_busy", busy_step["reason"])
            settled_step = wd_w.step()
            self.assertEqual("terminal", settled_step["state"])
            self.assertEqual("original_budget_exhausted", settled_step["reason"])
            self.assertEqual("failed", lifecycle.read_driver_observation_readonly(rdir_w, iid_w)["status"])
            with ds.transaction() as db:
                rem_res = db.execute("SELECT 1 FROM workspace_reservations WHERE instance=?", (iid_w,)).fetchall()
            self.assertEqual([], rem_res)

            # 6. Empty/gitless MDK dir rejected & owned_paths excessive intrasegment '**' bounded
            empty_mdk = base / "empty-mdk"
            empty_mdk.mkdir()
            self.assertFalse(_is_valid_materialized_mdk(empty_mdk))
            with self.assertRaisesRegex(ValueError, "excessive intrasegment"):
                _path("/".join(["a**b**c"] * 6))
            self.assertLessEqual(len(compile_owned_pattern_branches("/".join(["a**b**c"] * 8), strict=False)), 64)

            # 7. Compile shipped 26.x Java probe templates (CAPTURED_NONCE + System.clearProperty + ClientDiagnostics) with real javac if cached
            repo_root = Path(__file__).resolve().parents[1]
            toolchain = (
                _find_cached_26_x_toolchain(repo_root, "26.4")
                or _find_cached_26_x_toolchain(repo_root, "26.3")
                or _find_cached_26_x_toolchain(repo_root, "26.1")
            )
            if toolchain is not None:
                javac_bin, jars = toolchain
                staged_26 = stage_probe_support(base / "javac-26", "compile-probe-26", target_loader="neoforge", target_minecraft="26.4", use_locked_probe=False)
                java_sources = sorted(str(p) for p in Path(staged_26["host_dir"]).rglob("*.java"))
                classes_out = base / "javac-26-out"
                classes_out.mkdir()
                comp_res = subprocess.run(
                    [str(javac_bin), "--release", "25", "-proc:none", "-cp", ":".join(str(j) for j in jars), "-d", str(classes_out), *java_sources],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(0, comp_res.returncode, comp_res.stderr)


if __name__ == "__main__":
    unittest.main()
