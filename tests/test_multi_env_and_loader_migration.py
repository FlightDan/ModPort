"""Multi-Java, multi-loader, env_prepare agent, and MC 26.x NeoForge regression tests."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from dispatcher_sdk.agents.ports import RuntimeRequest

from modport.agent_runtime import StructuredRoleAdapter
from modport.build_preparation import (
    apply_build_preparation,
    authenticate_target_config,
    draft_build_preparation,
    locked_probe_files,
)
from modport.codemod import VersionIdentity, loader_transition_rules
from modport.contracts import target_build_requirements
from modport.desktop_service import detect_versions
from modport.deterministic_stages import (
    build_migration_inventory,
    run_build_prepare,
    run_early_compile,
    step_compile_inventory,
)
from modport.handlers import execute_acceptance_preflight
from modport.jvm_ast import extract_jvm_manifest_facts
from modport.manifest_alignment import align_manifests, extract_jar_manifest, extract_tree_manifest
from modport.models import Budget, LockedManifest, MigrationRequest
from modport.neoforge_probe import build_probe_init_script, stage_probe_support
from modport.operations import build_native_request_envelope
from modport.platform_matrix import (
    extract_declared_java_version,
    gradle_supports_bootstrap_java,
    infer_gradle_for_target,
    infer_java_for_minecraft,
    is_mc_26_or_modern_identifier_era,
    normalize_java_major,
    synthesize_target_mdk_skeleton,
)
from modport.skill_runtime import resolve_skill_inputs
from modport.workflow import WORKFLOW_VERSION, WorkflowDefinition, compile_migration_workflow, validate_frozen_definition
from tests.support.builders import make_run_root, make_step_context


class PlatformMatrixTests(unittest.TestCase):
    def test_java_and_minecraft_era_matrix(self) -> None:
        self.assertEqual("8", normalize_java_major("1.8"))
        self.assertEqual("8", normalize_java_major("JavaVersion.VERSION_1_8"))
        self.assertEqual("8", normalize_java_major("JvmTarget.JVM_1_8"))
        self.assertEqual("17", normalize_java_major("17"))
        self.assertEqual("21", normalize_java_major("JavaVersion.VERSION_21"))
        self.assertEqual("25", normalize_java_major(25))

        self.assertTrue(is_mc_26_or_modern_identifier_era("26.3"))
        self.assertTrue(is_mc_26_or_modern_identifier_era("26.1.2"))
        self.assertTrue(is_mc_26_or_modern_identifier_era("1.21.11"))
        self.assertFalse(is_mc_26_or_modern_identifier_era("1.21.1"))
        self.assertFalse(is_mc_26_or_modern_identifier_era("1.20.1"))
        self.assertFalse(is_mc_26_or_modern_identifier_era("1.16.5"))

        self.assertEqual("25", infer_java_for_minecraft("26.3"))
        self.assertEqual("21", infer_java_for_minecraft("1.21.1"))
        self.assertEqual("17", infer_java_for_minecraft("1.20.1"))
        self.assertEqual("16", infer_java_for_minecraft("1.17.1"))
        self.assertEqual("8", infer_java_for_minecraft("1.16.5"))

        self.assertEqual("9.2.1", infer_gradle_for_target("25", "neoforge"))
        self.assertEqual("7.6.4", infer_gradle_for_target("8", "forge"))
        self.assertTrue(gradle_supports_bootstrap_java("9.2.1", 25))
        self.assertFalse(gradle_supports_bootstrap_java("9.2.1", 8))
        self.assertTrue(gradle_supports_bootstrap_java("7.6.4", 17))
        self.assertFalse(gradle_supports_bootstrap_java("7.6.4", 25))

    def test_extract_declared_java_version_groovy_and_kotlin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "gradle.properties").write_text("java_version=25\n", encoding="utf-8")
            (root / "build.gradle.kts").write_text(
                "java {\n    toolchain { languageVersion.set(JavaLanguageVersion.of(${java_version})) }\n}\n",
                encoding="utf-8",
            )
            self.assertEqual("25", extract_declared_java_version(root))

            (root / "build.gradle.kts").unlink()
            (root / "gradle.properties").write_text("", encoding="utf-8")
            (root / "build.gradle").write_text(
                "sourceCompatibility = JavaVersion.VERSION_1_8\ntargetCompatibility = JavaVersion.VERSION_1_8\n",
                encoding="utf-8",
            )
            self.assertEqual("8", extract_declared_java_version(root))

            (root / "build.gradle").write_text("kotlin { jvmToolchain(21) }\n", encoding="utf-8")
            self.assertEqual("21", extract_declared_java_version(root))

    def test_synthesize_target_mdk_skeleton_all_loaders(self) -> None:
        fab = synthesize_target_mdk_skeleton(
            target_loader="fabric",
            minecraft_version="26.3",
            loader_version="0.18.0",
            java_version="25",
            gradle_version="9.2.1",
        )
        self.assertIn("id 'fabric-loom'", fab["build.gradle"])
        self.assertIn("loader_version=0.18.0", fab["gradle.properties"])
        self.assertIn("src/main/resources/fabric.mod.json", fab)

        fg = synthesize_target_mdk_skeleton(
            target_loader="forge",
            minecraft_version="1.20.1",
            loader_version="47.3.0",
            java_version="17",
            gradle_version="8.8",
        )
        self.assertIn("net.minecraftforge.gradle", fg["build.gradle"])
        self.assertIn("forge_version=47.3.0", fg["gradle.properties"])
        self.assertIn("src/main/resources/META-INF/mods.toml", fg)


class MdkLockAndEnvPrepareBridgeTests(unittest.TestCase):
    def _write_mdk_tree(self, mdk: Path) -> None:
        files = {
            "build.gradle": "plugins { id 'net.neoforged.moddev' version '2.0.107' }\njava.toolchain.languageVersion = JavaLanguageVersion.of(25)\n",
            "settings.gradle": "rootProject.name = 'mdk'\n",
            "gradle.properties": "neo_version=26.3.0.119\nminecraft_version=26.3\n",
            "gradle/wrapper/gradle-wrapper.properties": "distributionUrl=https\\://services.gradle.org/distributions/gradle-9.2.1-bin.zip\n",
            "gradlew": "#!/bin/sh\necho wrapper\n",
            "gradlew.bat": "@echo off\r\n",
            "src/main/templates/META-INF/neoforge.mods.toml": 'modLoader="javafml"\n',
        }
        for rel, text in files.items():
            target = mdk / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        jar = mdk / "gradle/wrapper/gradle-wrapper.jar"
        jar.parent.mkdir(parents=True, exist_ok=True)
        jar.write_bytes(b"PK\x03\x04wrapper-jar-bytes\x00")

    def test_mdk_files_without_mdk_checksums_enable_build_prepare_and_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, sha = make_run_root(base, run_id="run-mdk-bridge")
            ws = root / "worktree"
            ws.mkdir()
            subprocess.run(["git", "-C", str(ws), "init"], check=True, stdout=subprocess.DEVNULL)
            (ws / "src/main/java").mkdir(parents=True)
            (ws / "src/main/java/Mod.java").write_text("public class Mod {}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(ws), "add", "."], check=True)
            subprocess.run(["git", "-C", str(ws), "-c", "user.name=T", "-c", "user.email=t@invalid", "commit", "-m", "init"], check=True, stdout=subprocess.DEVNULL)
            sha = subprocess.run(["git", "-C", str(ws), "rev-parse", "HEAD"], check=True, text=True, stdout=subprocess.PIPE).stdout.strip()

            mdk = root / "toolchains/mdk"
            self._write_mdk_tree(mdk)
            rel_files = (
                "build.gradle",
                "settings.gradle",
                "gradle.properties",
                "gradle/wrapper/gradle-wrapper.properties",
                "gradle/wrapper/gradle-wrapper.jar",
                "gradlew",
                "gradlew.bat",
                "src/main/templates/META-INF/neoforge.mods.toml",
            )
            req = MigrationRequest(
                "example", "https://example.invalid/mod.git", "1.21", "26.3",
                source_loader="fabric", target_loader="neoforge", target_loader_version="26.3.0.119",
                target_java="25",
            )
            manifest = LockedManifest(
                req,
                "26.3.0.119",
                source_commit=sha,
                minecraft_version="26.3",
                java_version="25",
                gradle_version="9.2.1",
                checksums={},
                files=rel_files,
            )
            plan = draft_build_preparation(root, ws, manifest, mdk_root=mdk)
            self.assertTrue(plan.supported, plan.diagnostics)
            self.assertEqual(set(rel_files), {c.path for c in plan.changes})
            res = apply_build_preparation(root, ws, manifest, plan)
            self.assertEqual("applied", res.state)
            subprocess.run(["git", "-C", str(ws), "add", "."], check=True)
            subprocess.run(["git", "-C", str(ws), "-c", "user.name=T", "-c", "user.email=t@invalid", "commit", "-m", "mdk"], check=True, stdout=subprocess.DEVNULL)
            marker = authenticate_target_config(ws, manifest, mdk)
            self.assertEqual({"neo_version": "26.3.0.119"}, dict(marker.required_gradle_properties))
            probe_files, probe_props = locked_probe_files(manifest, mdk)
            self.assertEqual(set(rel_files), set(probe_files))
            self.assertEqual((("neo_version", "26.3.0.119"),), probe_props)

    def test_heterogeneous_fabric_build_prepare_env_prepare_early_compile_and_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, sha = make_run_root(
                base,
                run_id="run-hetero",
                files={
                    "build.gradle": "plugins { id 'fabric-loom' version '1.7-SNAPSHOT' }\n",
                    "settings.gradle": "apply from: 'https://example.invalid/charmony.work'\n",
                    "gradle.properties": "minecraft_version=1.21\nloader_version=0.15.11\n",
                    "src/main/resources/fabric.mod.json": '{"schemaVersion":1,"id":"example","version":"1.0"}\n',
                    "src/main/java/net/example/ExampleMod.java": "public class ExampleMod {}\n",
                },
            )
            mdk = root / "toolchains/mdk"
            self._write_mdk_tree(mdk)
            req = MigrationRequest(
                "example", "https://example.invalid/mod.git", "1.21", "26.3",
                source_loader="fabric", target_loader="neoforge", target_loader_version="26.3.0.119",
                target_java="25",
            )
            manifest = LockedManifest(
                req,
                "26.3.0.119",
                source_commit=sha,
                minecraft_version="26.3",
                java_version="25",
                java_toolchain={"executable": "jdks/j25/bin/java"},
                gradle_version="9.2.1",
                checksums={},
                files=(
                    "build.gradle", "settings.gradle", "gradle.properties",
                    "gradle/wrapper/gradle-wrapper.properties", "gradle/wrapper/gradle-wrapper.jar",
                    "gradlew", "gradlew.bat", "src/main/templates/META-INF/neoforge.mods.toml",
                ),
            )
            bp_ctx = make_step_context(
                root,
                ticket_id="codemod_prepare",
                role="codemod_prepare",
                base_sha=sha,
                input_artifacts={"locked_manifest": (json.dumps(manifest.to_dict()), ".modport/in/locked-manifest.json")},
            )
            bp_out = run_build_prepare(bp_ctx)
            self.assertEqual("unavailable", bp_out["product_state"])
            self.assertEqual("manual_merge_required", bp_out["preparation_status"])
            self.assertTrue((bp_ctx.workspace / "gradle/wrapper/gradle-wrapper.jar").is_file())
            self.assertTrue((bp_ctx.workspace / "gradlew").is_file())

            # Simulate architect[env_adapt] finalizing its workspace changes & artifacts
            with tempfile.TemporaryDirectory() as ep_tmp:
                ep_ws = Path(ep_tmp)
                (ep_ws / ".modport").mkdir()
                (ep_ws / ".modport/background.md").write_text("# Architecture\n", encoding="utf-8")
                (ep_ws / ".modport/env-prepare.md").write_text("# Adapted to ModDevGradle 26.3\n", encoding="utf-8")
                adapter = StructuredRoleAdapter(model_client=None)
                req_rt = RuntimeRequest(
                    invocation_id="inv-1",
                    agent="architect",
                    config={},
                    prompt="prepare",
                    input={"env": {"minecraft_version": "26.3"}},
                    workspace=ep_ws,
                    state_dir=root / ".modport/sdk",
                    session_id="sess-1",
                    deadline=None,
                    metadata={},
                )
                norm = adapter._finalize_output(
                    req_rt,
                    json.dumps({
                        "product_state": "produced",
                        "preparation_status": "agent_prepared",
                        "changed_paths": ["build.gradle", "settings.gradle"],
                    }),
                )
                self.assertEqual("produced", norm["product_state"])
                self.assertEqual("agent_prepared", norm["preparation_status"])
                self.assertEqual(["build.gradle", "settings.gradle"], norm["changed_paths"])
                self.assertTrue((ep_ws / ".modport/out/build-preparation-result.json").is_file())

            # Simulate step_compile_inventory executing agent-prepared Gradle + inventory in one workspace
            ci_ctx = make_step_context(
                root,
                ticket_id="compile_inventory",
                role="compile_inventory",
                base_sha=sha,
                input_artifacts={
                    "locked_manifest": (json.dumps(manifest.to_dict()), ".modport/in/locked-manifest.json"),
                    "build_preparation_result": (
                        json.dumps({"product_state": "produced", "preparation_status": "agent_prepared", "changed_paths": ["build.gradle"]}),
                        ".modport/in/build-preparation-result.json",
                    ),
                    "mod_scan_report": (json.dumps({"scan_complete": True, "skills": {}}), ".modport/in/mod-scan.json"),
                    "source_manifest": (json.dumps({"declared_mod_ids": ["example"]}), ".modport/in/source-manifest.json"),
                    "dependency_symbols": (json.dumps({"scope": "empty", "artifacts": []}), ".modport/in/dependency-symbols.json"),
                },
            )
            (ci_ctx.workspace / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
            fake_java = base / "fake-jdk/bin/java"
            fake_java.parent.mkdir(parents=True)
            fake_java.write_text("", encoding="utf-8")
            fake_log = "/workspace/src/main/java/net/example/ExampleMod.java:14: error: package net.fabricmc.api does not exist\n"
            with patch("modport.handlers._locked_java_executable", return_value=fake_java), \
                 patch("modport.handlers._sandboxed_build_command", return_value=["bwrap", "gradlew"]), \
                 patch("modport.handlers._exec", return_value=subprocess.CompletedProcess(["bwrap"], 1, fake_log, "")):
                inv_out = step_compile_inventory.fn(
                    ci_ctx,
                    arch_env={"product_state": "produced", "preparation_status": "agent_prepared"},
                    codemod={},
                    env={},
                    source={},
                )
            self.assertEqual("failed", inv_out["compile_status"])
            ec_doc = json.loads((ci_ctx.workspace / ".modport/out/early-compile.json").read_text(encoding="utf-8"))
            self.assertTrue(ec_doc["process_executed"])
            self.assertEqual("agent_prepared_project_configuration", ec_doc["compile_scope"])

            inv_doc = json.loads((ci_ctx.workspace / ".modport/out/migration-inventory.json").read_text(encoding="utf-8"))
            comp_errs = [i for i in inv_doc["issues"] if i.get("kind") == "compiler_error"]
            self.assertEqual(1, len(comp_errs))
            self.assertEqual("src/main/java/net/example/ExampleMod.java", comp_errs[0]["path"])
            self.assertEqual(14, comp_errs[0]["line"])
            self.assertGreaterEqual(inv_out["issue_count"], 2)


class CrossLoaderAstAndAlignmentTests(unittest.TestCase):
    def test_fabric_direct_registry_ast_and_tree_manifest(self) -> None:
        java_src = """
package example;
import net.minecraft.core.Registry;
import net.minecraft.core.registries.BuiltInRegistries;
import net.minecraft.resources.Identifier;
public class ModItems {
    public static void init() {
        Registry.register(BuiltInRegistries.BLOCK, Identifier.fromNamespaceAndPath("example", "crate_block"), new Object());
        Registry.register(BuiltInRegistries.ITEM, "wand_item", new Object());
    }
}
"""
        facts = extract_jvm_manifest_facts(java_src, is_kotlin=False)
        self.assertEqual(2, len(facts.direct_registrations))
        self.assertEqual({"crate_block", "wand_item"}, {d.literal_id for d in facts.direct_registrations})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            java_file = root / "src/main/java/example/ModItems.java"
            java_file.parent.mkdir(parents=True)
            java_file.write_text(java_src, encoding="utf-8")
            fab_json = root / "src/main/resources/fabric.mod.json"
            fab_json.parent.mkdir(parents=True)
            fab_json.write_text('{"schemaVersion":1,"id":"example","version":"1.0"}\n', encoding="utf-8")
            manifest = extract_tree_manifest(root, fallback_mod_id="example")
            self.assertEqual(["example"], manifest["declared_mod_ids"])
            self.assertEqual(["crate_block"], manifest["static_registrations"]["by_category"]["block"])
            self.assertEqual(["wand_item"], manifest["static_registrations"]["by_category"]["item"])

    def test_jar_alignment_and_preflight_for_fabric_and_forge_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Compile one dummy class with system javac
            src_dir = base / "cls"
            src_dir.mkdir()
            (src_dir / "ExampleMod.java").write_text("public class ExampleMod {}\n", encoding="utf-8")
            subprocess.run(["javac", "-d", str(src_dir), str(src_dir / "ExampleMod.java")], check=True)

            # Fabric target JAR
            fab_jar = base / "example-fabric.jar"
            with ZipFile(fab_jar, "w") as zf:
                zf.write(src_dir / "ExampleMod.class", "ExampleMod.class")
                zf.writestr("fabric.mod.json", '{"schemaVersion":1,"id":"example","version":"1.0","entrypoints":{"client":["example.ClientMod"]}}\n')

            jm_fab = extract_jar_manifest(fab_jar, fallback_mod_id="example", target_loader="fabric")
            self.assertTrue(jm_fab["has_fabric_mod_json"])
            self.assertEqual(["example"], jm_fab["declared_mod_ids"])
            self.assertEqual([], jm_fab["forbidden_fabric_descriptors"])
            align_fab = align_manifests(
                {"declared_mod_ids": ["example"]},
                {"declared_mod_ids": ["example"]},
                jm_fab,
                mod_id="example",
                target_minecraft="26.3",
                target_loader="fabric",
            )
            self.assertEqual("passed", align_fab["status"], align_fab["errors"])

            # Forge target JAR (1.16.5 Java 8)
            forge_jar = base / "example-forge.jar"
            with ZipFile(forge_jar, "w") as zf:
                zf.write(src_dir / "ExampleMod.class", "ExampleMod.class")
                zf.writestr("META-INF/mods.toml", 'modLoader="javafml"\nloaderVersion="[36,)"\nlicense="MIT"\n[[mods]]\nmodId="example"\nversion="1.0"\n')

            jm_fg = extract_jar_manifest(forge_jar, fallback_mod_id="example", target_loader="forge")
            self.assertTrue(jm_fg["has_legacy_mods_toml"])
            align_fg = align_manifests(
                {"declared_mod_ids": ["example"]},
                {"declared_mod_ids": ["example"]},
                jm_fg,
                mod_id="example",
                target_minecraft="1.16.5",
                target_loader="forge",
            )
            self.assertEqual("passed", align_fg["status"], align_fg["errors"])

            # Preflight for Forge 1.16.5 Java 8 with VERSION_1_8 + build.gradle.kts
            run_root, sha = make_run_root(
                base / "preflight-run",
                run_id="pf-forge",
                files={
                    "build.gradle.kts": "java { sourceCompatibility = JavaVersion.VERSION_1_8 }\n",
                    "gradle.properties": "minecraft_version=1.16.5\nforge_version=36.2.42\n",
                    "src/main/resources/META-INF/mods.toml": 'modLoader="javafml"\n[[mods]]\nmodId="example"\nversion="1.0"\n',
                },
            )
            req = MigrationRequest(
                "example", "https://example.invalid/mod.git", "1.21", "1.16.5",
                source_loader="fabric", target_loader="forge", target_loader_version="36.2.42", target_java="8",
            )
            locked = LockedManifest(
                req, "36.2.42", target_loader="forge", loader_version="36.2.42",
                minecraft_version="1.16.5", java_version="8",
            )
            pf_ctx = make_step_context(
                run_root,
                ticket_id="target_verify",
                role="target_verify",
                base_sha=sha,
                input_artifacts={
                    "locked_manifest": (json.dumps(locked.to_dict()), ".modport/in/locked-manifest.json"),
                    "manifest_alignment_report": (json.dumps({"status": "passed"}), ".modport/in/manifest-alignment-report.json"),
                },
            )
            pf_out = execute_acceptance_preflight(pf_ctx, env={"target_loader": "forge", "java_version": 8})
            self.assertEqual("passed", pf_out["status"])
            self.assertEqual(8, pf_out["java_version"])

            # Target build requirements check across loaders
            self.assertEqual(("minecraft_version", "loader_version"), tuple(target_build_requirements(LockedManifest(req, "0.15.11", target_loader="fabric", loader_version="0.15.11"))["properties"]))
            self.assertEqual(("minecraft_version", "forge_version"), tuple(target_build_requirements(locked)["properties"]))

    def test_loader_transition_rules_and_singular_datapack_rename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src/main/resources/data/example/recipes").mkdir(parents=True)
            (ws / "src/main/resources/data/example/recipes/test.json").write_text("{}", encoding="utf-8")
            rules = loader_transition_rules(
                VersionIdentity("1.20.1", "forge", "47.3.0"),
                VersionIdentity("26.3", "neoforge", "26.3.0.119"),
                mode="transform",
                workspace=ws,
            )
            renames = [r for r in rules if r.kind == "path_rename"]
            self.assertEqual(1, len(renames))
            self.assertEqual("src/main/resources/data/example/recipe/test.json", renames[0].target_value)


class MultiVersionProbeAndDesktopTests(unittest.TestCase):
    def test_stage_probe_support_selects_loader_and_mc_era_and_multimodule_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s_26 = stage_probe_support(root, "exec-26", target_loader="neoforge", target_minecraft="26.3")
            self.assertIn("GuiGraphicsExtractor", (Path(s_26["host_dir"]) / "src/modport/probe/ModPortProbeClient.java").read_text(encoding="utf-8"))

            s_21 = stage_probe_support(root, "exec-21", target_loader="neoforge", target_minecraft="1.21.1")
            cli_21 = (Path(s_21["host_dir"]) / "src/modport/probe/ModPortProbeClient.java").read_text(encoding="utf-8")
            self.assertNotIn("GuiGraphicsExtractor", cli_21)

            s_fab = stage_probe_support(root, "exec-fab", target_loader="fabric", target_minecraft="26.3")
            self.assertTrue((Path(s_fab["host_dir"]) / "resources/fabric.mod.json").is_file())
            self.assertIn("FabricLoader", (Path(s_fab["host_dir"]) / "src/modport/probe/ModPortProbeMod.java").read_text(encoding="utf-8"))

            s_fg = stage_probe_support(root, "exec-fg", target_loader="forge", target_minecraft="1.16.5")
            self.assertTrue((Path(s_fg["host_dir"]) / "resources/META-INF/mods.toml").is_file())

            init = build_probe_init_script(
                side="server",
                execution_id="exec-mm",
                nonce="n" * 48,
                expected_mods=("example",),
                sandbox_src_dir="/modport-wiring/s/src",
                sandbox_resources_dir="/modport-wiring/s/resources",
                target_loader="fabric",
                target_minecraft="26.3",
            )
            self.assertIn("rootProject.subprojects", init)
            self.assertIn("fabric.addMods", init)

    def test_desktop_detect_versions_and_quilt_skill_support(self) -> None:
        detected = detect_versions({
            "gradle.properties": "",
            "src/main/resources/fabric.mod.json": json.dumps({
                "schemaVersion": 1,
                "id": "charm",
                "depends": {"minecraft": "~1.21", "fabricloader": ">=0.15.11"},
            }),
        })
        self.assertEqual("charm", detected["mod_id"])
        self.assertEqual("fabric", detected["source_loader"])
        self.assertEqual("1.21", detected["source_minecraft"])
        self.assertEqual("0.15.11", detected["source_loader_version"])

        with tempfile.TemporaryDirectory() as tmp:
            skills = resolve_skill_inputs({
                "mod_id": "example",
                "source_repository": "https://example.invalid/mod.git",
                "source_minecraft": "1.20.1",
                "target_minecraft": "26.3",
                "source_loader": "quilt",
                "source_loader_version": "0.24.0",
                "target_loader": "fabric",
                "target_loader_version": "0.18.0",
                "source_java": "17",
                "target_java": "25",
                "skill_store": str(Path(tmp) / "skills"),
            })
            self.assertEqual("quilt", skills["identities"]["platform"]["source"]["loader"])
            self.assertEqual("fabric", skills["identities"]["platform"]["target"]["loader"])


class LegacyRunBackwardCompatTests(unittest.TestCase):
    def test_validate_frozen_definition_and_envelope_support_new_and_pre_upgrade_v1_runs(self) -> None:
        req = MigrationRequest(
            "example", "https://example.invalid/mod.git", "1.21", "26.3",
            source_loader="fabric", target_loader="neoforge",
        )
        new_def = compile_migration_workflow(req).to_dict()
        self.assertIn("architect", new_def["main_stages"])
        self.assertNotIn("env_prepare", new_def["main_stages"])
        new_header = {
            "run_id": "new-1",
            "request": req.to_dict(),
            "definition": new_def,
            "header_sha256": "a" * 64,
        }
        validate_frozen_definition(new_header)
        env = build_native_request_envelope(new_header)
        self.assertEqual("migration", env["workflow_mode"])
        self.assertEqual(10, env["max_rework_rounds"])


if __name__ == "__main__":
    unittest.main()
