"""Tests for @Mixin target bytecode verification, incomplete rule scan reporting, and deterministic hint delivery."""

from __future__ import annotations

import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from dispatcher_sdk.agents import RuntimeRequest

from modport.agent_runtime import StructuredRoleAdapter
from modport.build_environment import step_environment
from modport.deterministic_stages import build_migration_inventory, run_mod_scan, step_compile_inventory
from modport.goal_planning import build_unit_goal_doc, slice_deterministic_hints_for_paths
from modport.mixin_target_check import verify_mixin_targets
from modport.models import LockedManifest, MigrationRequest
from modport.sdk_compat import sdk_release
from modport.web_data import _step
from tests.support.builders import make_run_root, make_step_context


def _build_class_bytes(
    name: str,
    *,
    superclass: str = "java/lang/Object",
    interfaces: tuple[str, ...] = (),
    fields: tuple[tuple[str, str], ...] = (),
    methods: tuple[tuple[str, str], ...] = (),
) -> bytes:
    """Build valid JVM major-61 classfile bytes with exact constant pool, hierarchy, and members."""
    pool_entries: list[bytes] = []

    def add_utf8(text: str) -> int:
        raw = text.encode("utf-8")
        pool_entries.append(b"\x01" + struct.pack(">H", len(raw)) + raw)
        return len(pool_entries)

    def add_class(internal: str) -> int:
        u_idx = add_utf8(internal)
        pool_entries.append(b"\x07" + struct.pack(">H", u_idx))
        return len(pool_entries)

    this_idx = add_class(name)
    super_idx = add_class(superclass) if superclass else 0
    iface_idxs = [add_class(iface) for iface in interfaces]
    field_idxs = [(add_utf8(fname), add_utf8(fdesc)) for fname, fdesc in fields]
    method_idxs = [(add_utf8(mname), add_utf8(mdesc)) for mname, mdesc in methods]

    out = bytearray()
    out.extend(struct.pack(">IHHH", 0xCAFEBABE, 0, 61, len(pool_entries) + 1))
    for entry in pool_entries:
        out.extend(entry)
    out.extend(struct.pack(">HHHH", 0x0021, this_idx, super_idx, len(iface_idxs)))
    for i_idx in iface_idxs:
        out.extend(struct.pack(">H", i_idx))
    out.extend(struct.pack(">H", len(field_idxs)))
    for n_idx, d_idx in field_idxs:
        out.extend(struct.pack(">HHHH", 0x0001, n_idx, d_idx, 0))
    out.extend(struct.pack(">H", len(method_idxs)))
    for n_idx, d_idx in method_idxs:
        out.extend(struct.pack(">HHHH", 0x0001, n_idx, d_idx, 0))
    out.extend(struct.pack(">H", 0))
    return bytes(out)


def _write_target_jar(path: Path, classes: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for internal, raw in classes.items():
            zf.writestr(f"{internal}.class", raw)
    return path


class MixinTargetCheckTests(unittest.TestCase):
    def _fixture_jars(self, base: Path) -> list[Path]:
        mc_jar = _write_target_jar(
            base / "mc.jar",
            {
                "net/minecraft/world/entity/Entity": _build_class_bytes(
                    "net/minecraft/world/entity/Entity",
                    fields=(("level", "Lnet/minecraft/world/level/Level;"), ("tickCount", "I")),
                    methods=(
                        ("<init>", "(Lnet/minecraft/world/entity/EntityType;Lnet/minecraft/world/level/Level;)V"),
                        ("baseTick", "()V"),
                        ("move", "(Lnet/minecraft/world/entity/MoverType;Lnet/minecraft/world/phys/Vec3;)V"),
                    ),
                ),
                "net/minecraft/world/entity/LivingEntity": _build_class_bytes(
                    "net/minecraft/world/entity/LivingEntity",
                    superclass="net/minecraft/world/entity/Entity",
                    interfaces=("net/neoforged/neoforge/common/extensions/ILivingEntityExtension",),
                    fields=(("lastHurtByPlayerTime", "I"), ("swinging", "Z")),
                    methods=(
                        ("tick", "()V"),
                        ("hurtServer", "(Lnet/minecraft/server/level/ServerLevel;Lnet/minecraft/world/damagesource/DamageSource;F)Z"),
                        ("heal", "(F)V"),
                    ),
                ),
                "net/minecraft/client/gui/NewWidget": _build_class_bytes(
                    "net/minecraft/client/gui/NewWidget",
                    methods=(("render", "(IIF)V"),),
                ),
            },
        )
        nf_jar = _write_target_jar(
            base / "neoforge.jar",
            {
                "net/neoforged/neoforge/common/extensions/ILivingEntityExtension": _build_class_bytes(
                    "net/neoforged/neoforge/common/extensions/ILivingEntityExtension",
                    methods=(("onAddedToLevel", "()V"),),
                ),
            },
        )
        return [mc_jar, nf_jar]

    def test_verify_mixin_targets_detects_all_mismatch_kinds_without_false_positives(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            jars = self._fixture_jars(base)
            ws = base / "ws"
            (ws / "src/main/resources").mkdir(parents=True)
            (ws / "src/main/java/com/example/mixin").mkdir(parents=True)
            (ws / "src/main/kotlin/com/example/mixin").mkdir(parents=True)

            (ws / "src/main/resources/example.mixins.json").write_text(
                json.dumps({
                    "package": "com.example.mixin",
                    "mixins": ["LivingEntityMixin", "MovedClassMixin", "GhostMixin"],
                    "client": ["PseudoModMixin", "KtEntityMixin"],
                }),
                encoding="utf-8",
            )
            (ws / "src/main/java/com/example/mixin/LivingEntityMixin.java").write_text(
                """package com.example.mixin;
import net.minecraft.world.entity.LivingEntity;
import org.spongepowered.asm.mixin.*;
import org.spongepowered.asm.mixin.injection.*;
import org.spongepowered.asm.mixin.gen.*;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;

@Mixin(LivingEntity.class)
public abstract class LivingEntityMixin {
    @Shadow protected int shadow$lastHurtByPlayerTime;
    @Shadow protected int shadow$tickCount;
    @Shadow protected int missingShadowField;
    @Shadow public abstract void heal(float amount, int extra);
    @Overwrite public void oldOverwrite() {}
    @Accessor("missingAcc") public abstract int getMissingAcc();
    @Accessor public abstract boolean isSwinging();
    @Invoker("missingInvoke") public abstract void callMissingInvoke();
    @Inject(method = {"baseTick", "onAddedToLevel", "tick(I)V", "hurt"}, at = {
        @At(value = "INVOKE", target = "Lnet/minecraft/world/entity/LivingEntity;baseTick()V"),
        @At(value = "INVOKE", target = "Lnet/minecraft/world/entity/Entity;move(I)V"),
        @At(value = "FIELD", target = "Lnet/minecraft/world/entity/Entity;level:Ljava/lang/Object;"),
        @At(value = "NEW", target = "(Ljava/lang/String;)Lnet/minecraft/world/entity/Entity;")
    })
    private void onTick() {}
    @WrapOperation(method = "heal", at = @At(value = "INVOKE", target = "Lnet/minecraft/world/entity/Entity;missingHelper()V"))
    private void wrapHeal() {}
}
""",
                encoding="utf-8",
            )
            (ws / "src/main/java/com/example/mixin/MovedClassMixin.java").write_text(
                """package com.example.mixin;
import net.minecraft.client.gui.components.NewWidget;
import org.spongepowered.asm.mixin.Mixin;

@Mixin(NewWidget.class)
public class MovedClassMixin {}
""",
                encoding="utf-8",
            )
            (ws / "src/main/java/com/example/mixin/PseudoModMixin.java").write_text(
                """package com.example.mixin;
import me.shedaniel.rei.api.ClientPlugin;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Pseudo;

@Pseudo
@Mixin(ClientPlugin.class)
public class PseudoModMixin {
    @org.spongepowered.asm.mixin.injection.Inject(method = "registerScreens", at = @org.spongepowered.asm.mixin.injection.At("HEAD"))
    private void onReg() {}
}
""",
                encoding="utf-8",
            )
            (ws / "src/main/kotlin/com/example/mixin/KtEntityMixin.kt").write_text(
                """package com.example.mixin
import net.minecraft.world.entity.Entity
import org.spongepowered.asm.mixin.Mixin
import org.spongepowered.asm.mixin.injection.At
import org.spongepowered.asm.mixin.injection.Inject

@Mixin(Entity::class)
class KtEntityMixin {
    @Inject(method = ["removedMethod"], at = [At(value = "INVOKE", target = "Lnet/minecraft/world/entity/Entity;baseTick()V")])
    fun onRemoved() {}
}
""",
                encoding="utf-8",
            )

            report = verify_mixin_targets(ws, jar_paths=jars)
            self.assertTrue(report["mixin_check_complete"])
            self.assertEqual(4, report["checked_mixins"])
            self.assertIn("me/shedaniel/rei/api/ClientPlugin", report["unindexed_external_targets"])

            kinds = {row["mismatch_kind"] for row in report["mismatches"]}
            for expected_kind in (
                "missing_mixin_source",
                "missing_target_class",
                "missing_shadow_field",
                "shadow_method_signature_mismatch",
                "missing_overwrite_method",
                "missing_accessor_field",
                "missing_invoker_method",
                "injector_descriptor_mismatch",
                "missing_injector_method",
                "at_invoke_descriptor_mismatch",
                "at_field_descriptor_mismatch",
                "at_new_descriptor_mismatch",
                "missing_at_invoke_method",
            ):
                self.assertIn(expected_kind, kinds, f"missing expected mismatch kind {expected_kind!r}; got {report['mismatches']}")

            # Declared @Shadow(prefix="shadow$"), @Accessor("isSwinging"), @Pseudo, and @At(INVOKE) on inherited receiver must NOT trigger errors,
            # while @Shadow / @Inject on members declared only on superclass/interface MUST be flagged (SpongePowered Mixin declared-only rule).
            summaries = " | ".join(row["summary"] for row in report["mismatches"])
            self.assertNotIn("lastHurtByPlayerTime", summaries)
            self.assertNotIn("LivingEntity;baseTick()V", summaries)
            self.assertNotIn("isSwinging", summaries)
            self.assertNotIn("registerScreens", summaries)
            self.assertIn("tickCount", summaries)
            self.assertIn("'baseTick'", summaries)
            self.assertIn("'onAddedToLevel'", summaries)

            # Verify moved-class candidate recommendation and close-match hurt -> hurtServer recommendation.
            moved = next(row for row in report["mismatches"] if row["mismatch_kind"] == "missing_target_class")
            self.assertIn("net/minecraft/client/gui/NewWidget", moved["recommendation"])
            hurt_mm = next(row for row in report["mismatches"] if "hurt" in row["summary"] and row["mismatch_kind"] == "missing_injector_method")
            self.assertIn("hurtServer", hurt_mm["recommendation"])
            tick_desc = next(row for row in report["mismatches"] if row["mismatch_kind"] == "injector_descriptor_mismatch")
            self.assertIn("tick()V", tick_desc["recommendation"])


class IncompleteScanAndHintsPipelineTests(unittest.TestCase):
    def test_scan_py_accepts_fabric_and_quilt_loaders(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            src_dir = base / "mod"
            src_dir.mkdir()
            (src_dir / "Example.java").write_text("import net.fabricmc.api.ModInitializer;\n", encoding="utf-8")
            rules_path = base / "rules.json"
            rules_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "source": {"minecraft": "1.21", "loader": "fabric", "loader_version": "0.15.11"},
                    "target": {"minecraft": "26.3", "loader": "neoforge", "loader_version": "26.3.0.119"},
                    "known_gaps": [],
                    "manual_checks": [],
                    "rules": [{
                        "id": "fabric-mod-init",
                        "category": "lifecycle",
                        "summary": "Replace ModInitializer",
                        "recommendation": "Port ModInitializer to NeoForge @Mod constructor",
                        "verification": "compile",
                        "evidence": [{"source": "https://example.invalid/doc", "locator": "v1", "supports": "test"}],
                        "files": ["*.java"],
                        "pattern": r"net\.fabricmc\.api\.ModInitializer",
                        "flags": [],
                        "examples": {"match": ["net.fabricmc.api.ModInitializer"], "no_match": ["net.neoforged.fml.common.Mod"]},
                    }],
                }),
                encoding="utf-8",
            )
            out_dir = base / "out"
            scanner = Path(__file__).resolve().parents[1] / "src/modport/skill_tools/scan.py"
            proc = subprocess.run(
                [
                    sys.executable, "-I", str(scanner),
                    "--root", str(src_dir),
                    "--rules", str(rules_path),
                    "--output", str(out_dir),
                    "--source-minecraft", "1.21",
                    "--source-loader", "fabric",
                    "--source-loader-version", "0.15.11",
                    "--target-minecraft", "26.3",
                    "--target-loader", "neoforge",
                    "--target-loader-version", "26.3.0.119",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(0, proc.returncode, proc.stderr)
            report = json.loads((out_dir / "scan.json").read_text(encoding="utf-8"))
            self.assertTrue(report["scan_complete"])
            self.assertEqual(1, len(report["findings"]))

            # Also verify --source-loader quilt passes argparse validation.
            proc_q = subprocess.run(
                [
                    sys.executable, "-I", str(scanner),
                    "--root", str(src_dir),
                    "--rules", str(rules_path),
                    "--output", str(base / "out2"),
                    "--source-minecraft", "1.21",
                    "--source-loader", "quilt",
                    "--source-loader-version", "0.15.11",
                    "--target-minecraft", "26.3",
                    "--target-loader", "neoforge",
                    "--target-loader-version", "26.3.0.119",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(2, proc_q.returncode)
            self.assertIn("source version mismatch", proc_q.stderr)

    def test_missing_rules_mark_scan_incomplete_and_slice_unit_hints(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root, sha = make_run_root(
                Path(raw),
                run_id="missing-rules",
                files={"src/main/java/pkg/A.java": "class A {}\n", "src/client/java/pkg/B.java": "class B {}\n"},
            )
            resolved_doc = {
                "exact_versions": True,
                "resolved_kinds": [],
                "missing_kinds": ["platform", "java"],
                "identities": {},
                "skill_references": {},
            }
            ctx = make_step_context(root, ticket_id="codemod_prepare", role="codemod_prepare", base_sha=sha)
            out = run_mod_scan(ctx, source={"source_commit": sha}, resolved_doc=resolved_doc)
            self.assertFalse(out["scan_complete"])
            self.assertEqual(["platform", "java"], out["missing_skill_kinds"])
            scan_doc = json.loads((ctx.workspace / ".modport/out/mod-scan.json").read_text(encoding="utf-8"))
            self.assertFalse(scan_doc["scan_complete"])
            self.assertTrue(scan_doc["skills"]["platform"]["report"]["missing_rules"])

            # Add one scan finding with recommendation + one mixin mismatch, then build inventory and unit goal.
            scan_doc["skills"]["java"]["report"] = {
                "scan_complete": True,
                "rules": [{"id": "J1", "summary": "Avoid removed JDK API", "recommendation": "Use Path.of"}],
                "findings": [{"rule_id": "J1", "path": "src/main/java/pkg/A.java", "line": 4, "match": "Paths.get"}],
                "known_gaps": [],
            }
            mixin_doc = {
                "mixin_check_complete": True,
                "checked_mixins": 1,
                "mismatch_count": 1,
                "mismatches": [{
                    "mismatch_kind": "missing_target_class",
                    "path": "src/client/java/pkg/B.java",
                    "line": 7,
                    "target_class": "net/minecraft/Old",
                    "summary": "@Mixin class 'B' targets missing class 'net/minecraft/Old'.",
                    "recommendation": "Update target to net/minecraft/New",
                }],
            }
            inv_ctx = make_step_context(
                root,
                ticket_id="compile_inventory",
                role="compile_inventory",
                base_sha=sha,
                input_artifacts={
                    "mod_scan_report": (json.dumps(scan_doc), ".modport/in/mod-scan.json"),
                    "source_manifest": (json.dumps({"declared_mod_ids": ["demo"]}), ".modport/in/source-manifest.json"),
                    "dependency_symbols": (json.dumps({"scope": "empty", "artifacts": []}), ".modport/in/dependency-symbols.json"),
                },
            )
            inv_out = build_migration_inventory(inv_ctx, compile_doc={"status": "completed"}, compile_log_text="", mixin_check=mixin_doc)
            self.assertFalse(inv_out["source_scan_complete"])
            self.assertEqual(["platform"], inv_out["missing_skill_kinds"])
            inv_doc = json.loads((inv_ctx.workspace / ".modport/out/migration-inventory.json").read_text(encoding="utf-8"))
            kinds = {i["kind"] for i in inv_doc["issues"]}
            self.assertIn("scan_incomplete", kinds)
            self.assertIn("scan_finding", kinds)
            self.assertIn("mixin_target_mismatch", kinds)

            plan_doc = {
                "tasks": [
                    {"id": "unit_main", "dependencies": [], "owned_paths": ["src/main/**"]},
                    {"id": "unit_client", "dependencies": [], "owned_paths": ["src/client/**"]},
                ]
            }
            goal_main = build_unit_goal_doc(inv_ctx.workspace, plan_doc=plan_doc, unit="unit_main", inv_doc=inv_doc)
            goal_client = build_unit_goal_doc(inv_ctx.workspace, plan_doc=plan_doc, unit="unit_client", inv_doc=inv_doc)
            self.assertEqual(1, goal_main["deterministic_hints"]["owned_hint_count"])
            self.assertEqual("Use Path.of", goal_main["deterministic_hints"]["hints"][0]["recommendation"])
            self.assertEqual(1, goal_client["deterministic_hints"]["owned_hint_count"])
            self.assertEqual("mixin_target_mismatch", goal_client["deterministic_hints"]["hints"][0]["kind"])

    def test_handoff_candidate_environment_preflight_and_coder_injection_plus_ui_text(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            with patch.dict("os.environ", {"MODPORT_STORAGE_ROOT": str(base / "cold-storage")}):
                self._check_handoff_candidate_environment_preflight(base)

    def _check_handoff_candidate_environment_preflight(self, base: Path) -> None:
        if True:
            files = {
                "src/main/resources/demo.mixins.json": json.dumps({"package": "com.demo.mixin", "mixins": ["DemoMixin"]}),
                "src/main/java/com/demo/mixin/DemoMixin.java": (
                    "package com.demo.mixin;\n"
                    "import net.minecraft.world.entity.Entity;\n"
                    "import org.spongepowered.asm.mixin.Mixin;\n"
                    "import org.spongepowered.asm.mixin.injection.At;\n"
                    "import org.spongepowered.asm.mixin.injection.Inject;\n"
                    "@Mixin(Entity.class)\n"
                    "public class DemoMixin {\n"
                    "    @Inject(method = \"brokenMethod\", at = @At(\"HEAD\"))\n"
                    "    private void hook() {}\n"
                    "}\n"
                ),
            }
            root, sha = make_run_root(base, run_id="handoff-env", files=files)
            req = MigrationRequest(
                mod_id="demo",
                source_repository="https://example.invalid/demo.git",
                source_minecraft="1.21",
                target_minecraft="26.3",
                source_loader="fabric",
                target_loader="neoforge",
                source_loader_version="0.15.11",
                target_loader_version="26.3.0.119",
                source_java="21",
                target_java="25",
                skill_store=str(base / "empty-skills"),
            )
            manifest = LockedManifest(
                request=req,
                neoforge_version="26.3.0.119",
                minecraft_version="26.3",
                target_loader="neoforge",
                loader_version="26.3.0.119",
                java_version="25",
                gradle_version="9.2.1",
                sdk_version=sdk_release(),
            )
            (root / "artifacts/locked-manifest.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")

            # 1) Cold cache warmup failure degrades gracefully without failing step_environment.
            ctx = make_step_context(
                root,
                ticket_id="environment",
                role="environment",
                base_sha=sha,
                input_artifacts={"source_meta": (json.dumps({"source_commit": sha, "request": req.to_dict()}), ".modport/in/source.json")},
            )
            with patch(
                "modport.build_environment._ensure_cached_target_jars_for_locked_manifest",
                return_value="cold_cache_warmup_unavailable: offline_test",
            ):
                env_out = step_environment.fn(
                    ctx,
                    source={
                        "mod_id": "demo",
                        "source_commit": sha,
                        "source_minecraft": "1.21",
                        "target_minecraft": "26.3",
                        "source_loader": "fabric",
                        "target_loader": "neoforge",
                        "source_loader_version": "0.15.11",
                        "source_java": "21",
                        "workflow_mode": "migration",
                    },
                )
            self.assertFalse(env_out["scan_complete"])
            self.assertEqual(["platform", "java"], env_out["missing_skill_kinds"])
            self.assertFalse(env_out["mixin_check_complete"])
            self.assertEqual(1, env_out["mixin_checked_count"])
            self.assertTrue((ctx.workspace / ".modport/out/deterministic-hints.json").is_file())
            self.assertTrue((root / "artifacts/deterministic-hints.json").is_file())

            # 2) With cached JAR available, step_environment detects the broken @Mixin target and StructuredRoleAdapter injects it.
            mc_jar = _write_target_jar(
                base / "mc.jar",
                {
                    "net/minecraft/world/entity/Entity": _build_class_bytes(
                        "net/minecraft/world/entity/Entity",
                        methods=(("baseTick", "()V"),),
                    )
                },
            )
            with patch("modport.build_environment._ensure_cached_target_jars_for_locked_manifest", return_value=None), \
                 patch("modport.mixin_target_check.resolve_target_platform_jars", return_value={"mc_jars": [mc_jar], "loader_jars": [], "all_jars": [mc_jar], "diagnostics": []}):
                env_out2 = step_environment.fn(
                    ctx,
                    source={
                        "mod_id": "demo",
                        "source_commit": sha,
                        "source_minecraft": "1.21",
                        "target_minecraft": "26.3",
                        "source_loader": "fabric",
                        "target_loader": "neoforge",
                        "source_loader_version": "0.15.11",
                        "source_java": "21",
                        "workflow_mode": "migration",
                    },
                )
            self.assertTrue(env_out2["mixin_check_complete"])
            self.assertEqual(1, env_out2["mixin_mismatch_count"])

            # Verify coder[__integrate__] receives _modport_deterministic_hints on round 1.
            coder_ws = base / "coder-ws"
            (coder_ws / ".modport/in").mkdir(parents=True)
            (coder_ws / ".modport/in/deterministic-hints.json").write_text(
                (ctx.workspace / ".modport/out/deterministic-hints.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            adapter = StructuredRoleAdapter(run_dir=root)
            prepared = adapter._prepare_role_request(
                RuntimeRequest(
                    invocation_id="inv-coder",
                    agent="coder",
                    config={},
                    prompt="migrate",
                    input={"unit": "__integrate__", "env": env_out2},
                    workspace=coder_ws,
                    state_dir=root / ".modport/sdk",
                    session_id="s1",
                    deadline=None,
                    metadata={},
                )
            )
            injected = prepared.input.get("_modport_deterministic_hints")
            self.assertIsInstance(injected, dict)
            self.assertFalse(injected["scan_complete"])
            self.assertEqual(["platform", "java"], injected["missing_skill_kinds"])
            self.assertEqual(1, injected["owned_hint_count"])
            self.assertEqual("mixin_target_mismatch", injected["hints"][0]["kind"])

            # 3) Verify web_data._step surfaces incomplete rule scan and @Mixin mismatch counts.
            step_card = _step(
                "environment",
                {
                    "task_id": "environment",
                    "dependencies": [],
                    "attempts": [{
                        "state": "succeeded",
                        "command": {"payload": {}},
                        "kernel_snapshot": {"attempt": 1},
                        "result": {"value": {"status": "completed", "outputs": env_out2}},
                    }],
                },
            )
            self.assertIn("规则扫描：未完整覆盖（缺少版本对规则：platform, java）", step_card["result"])
            self.assertIn("@Mixin 目标核对：已核对 1 个，发现 1 处目标/签名不匹配", step_card["result"])

            # 4) Slice helper bounds large payloads cleanly.
            sliced = slice_deterministic_hints_for_paths(
                json.loads((ctx.workspace / ".modport/out/deterministic-hints.json").read_text(encoding="utf-8")),
                ["src/other/**"],
                workspace=coder_ws,
            )
            self.assertEqual(0, sliced["owned_hint_count"])

    def test_execute_target_build_refreshes_deterministic_hints_and_mixin_check(self) -> None:
        from modport.handlers import execute_target_build

        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            root = base / "run"
            ws = base / "ws"
            root.mkdir()
            (root / "artifacts").mkdir(parents=True)
            (ws / "src/main/resources/META-INF").mkdir(parents=True)
            (ws / "src/main/java/com/example/mixin").mkdir(parents=True)
            (ws / "build/libs").mkdir(parents=True)
            (ws / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
            (ws / "src/main/resources/META-INF/neoforge.mods.toml").write_text(
                'modLoader="javafml"\nloaderVersion="[1,)"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n'
                '[[mixins]]\nconfig="demo.mixins.json"\n',
                encoding="utf-8",
            )
            (ws / "src/main/resources/demo.mixins.json").write_text(
                json.dumps({"package": "com.example.mixin", "mixins": ["BrokenMixin"]}),
                encoding="utf-8",
            )
            (ws / "src/main/java/com/example/mixin/BrokenMixin.java").write_text(
                "package com.example.mixin;\n"
                "import net.minecraft.world.entity.Entity;\n"
                "import org.spongepowered.asm.mixin.Mixin;\n"
                "import org.spongepowered.asm.mixin.injection.At;\n"
                "import org.spongepowered.asm.mixin.injection.Inject;\n"
                "@Mixin(Entity.class)\n"
                "public class BrokenMixin {\n"
                "    @Inject(method = \"removedTarget\", at = @At(\"HEAD\"))\n"
                "    private void hook() {}\n"
                "}\n",
                encoding="utf-8",
            )
            jar_path = ws / "build/libs/demo-1.0.0.jar"
            with zipfile.ZipFile(jar_path, "w") as zf:
                zf.writestr("META-INF/neoforge.mods.toml", '[[mods]]\nmodId="demo"\nversion="1.0.0"\n[[mixins]]\nconfig="demo.mixins.json"\n')
                zf.writestr("demo.mixins.json", json.dumps({"package": "com.example.mixin", "mixins": ["BrokenMixin"]}))
                zf.writestr("com/example/mixin/BrokenMixin.class", _build_class_bytes("com/example/mixin/BrokenMixin"))

            mc_jar = _write_target_jar(
                base / "mc.jar",
                {"net/minecraft/world/entity/Entity": _build_class_bytes("net/minecraft/world/entity/Entity", methods=(("baseTick", "()V"),))},
            )
            ctx = make_step_context(
                root,
                ticket_id="target_integrate_build",
                role="target_integrate_build",
                workspace=ws,
                base_sha="b" * 40,
            )
            fake_proc = subprocess.CompletedProcess(args=["gradlew"], returncode=0, stdout="BUILD SUCCESSFUL", stderr="")
            with (
                patch("modport.handlers._locked_java_home", return_value=Path("/usr/lib/jvm/java-25")),
                patch("modport.handlers._sandboxed_build_command", return_value=["true"]),
                patch("modport.handlers._exec", return_value=fake_proc),
                patch(
                    "modport.mixin_target_check.resolve_target_platform_jars",
                    return_value={"mc_jars": [mc_jar], "loader_jars": [], "all_jars": [mc_jar], "diagnostics": []},
                ),
            ):
                built = execute_target_build(
                    ctx,
                    env={"minecraft_version": "26.3", "target_loader": "neoforge"},
                    source={"mod_id": "demo", "target_minecraft": "26.3", "target_loader": "neoforge"},
                )
            self.assertEqual("passed", built["status"])
            mixin_out = json.loads((ws / ".modport/out/mixin-target-check.json").read_text(encoding="utf-8"))
            self.assertTrue(mixin_out["mixin_check_complete"])
            self.assertEqual(1, mixin_out["mismatch_count"])
            hints_out = json.loads((root / "artifacts/deterministic-hints.json").read_text(encoding="utf-8"))
            self.assertEqual(1, hints_out["mixin_target_check"]["mismatch_count"])
            self.assertEqual("missing_injector_method", hints_out["mixin_target_check"]["mismatches"][0]["mismatch_kind"])

    def test_coder_integrate_contract_allows_preupgrade_env_and_lazy_mixin_hints_plus_rework_refresh(self) -> None:
        from dispatcher_sdk.workflows import StepHandle, testrun_workflow
        from modport.sdk_workflows import modport_migration_workflow
        from modport.triad_contracts import AGENT_ROLES, STEPS, expected_roles_for_mode

        integrate_role = AGENT_ROLES["coder"].for_instance("__integrate__")
        self.assertEqual(
            {
                "locked_manifest": ".modport/in/locked-manifest.json",
                "integration_report": ".modport/in/integration-report.json",
            },
            dict(integrate_role.consumed_artifacts),
        )

        orig_env = STEPS["environment"]
        preupgrade_env = StepHandle(
            orig_env.fn,
            name=orig_env.name,
            input_schema=orig_env.input_schema,
            output_schema=orig_env.output_schema,
            declared_artifacts={k: v for k, v in orig_env.declared_artifacts.items() if k != "deterministic_hints"},
            consumed_artifacts=orig_env.consumed_artifacts,
            produces_git_commit=orig_env.produces_git_commit,
            requires_git_commit=orig_env.requires_git_commit,
            reworkable=False,
            session_mode="new",
        )
        with patch("modport.sdk_workflows.step_environment", preupgrade_env):
            res = testrun_workflow(
                modport_migration_workflow,
                {
                    "run_id": "handoff-preupgrade-env",
                    "workflow_mode": "migration",
                    "validation_scope": "full",
                    "exact_scan_versions": True,
                    "handoff_candidate": True,
                    "max_rework_rounds": 4,
                },
                expected_roles=expected_roles_for_mode("migration", "full", True, handoff_candidate=True),
                mock_steps=True,
                exercise_rework=True,
            )
        self.assertEqual("succeeded", res.status, f"diagnostics={res.diagnostics}")
        self.assertEqual([], res.diagnostics)

        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            root = base / "run"
            ws = base / "ws"
            (root / "artifacts").mkdir(parents=True)
            (ws / ".modport/in").mkdir(parents=True)
            (ws / "src/main/resources").mkdir(parents=True)
            (ws / "src/main/java/com/example/mixin").mkdir(parents=True)
            (ws / "src/main/resources/demo.mixins.json").write_text(
                json.dumps({"package": "com.example.mixin", "mixins": ["BrokenMixin"]}),
                encoding="utf-8",
            )
            (ws / "src/main/java/com/example/mixin/BrokenMixin.java").write_text(
                "package com.example.mixin;\n"
                "import net.minecraft.world.entity.Entity;\n"
                "import org.spongepowered.asm.mixin.Mixin;\n"
                "import org.spongepowered.asm.mixin.injection.At;\n"
                "import org.spongepowered.asm.mixin.injection.Inject;\n"
                "@Mixin(Entity.class)\n"
                "public class BrokenMixin {\n"
                "    @Inject(method = \"removedTarget\", at = @At(\"HEAD\"))\n"
                "    private void hook() {}\n"
                "}\n",
                encoding="utf-8",
            )
            (ws / ".modport/in/locked-manifest.json").write_text(
                json.dumps({"minecraft_version": "26.3", "target_loader": "neoforge", "loader_version": "26.3.0.119"}),
                encoding="utf-8",
            )
            mc_jar = _write_target_jar(
                base / "mc.jar",
                {"net/minecraft/world/entity/Entity": _build_class_bytes("net/minecraft/world/entity/Entity", methods=(("baseTick", "()V"),))},
            )
            adapter = StructuredRoleAdapter(run_dir=root)

            # 1) Missing deterministic-hints everywhere -> lazy mixin check computes, caches to artifacts/, and injects.
            with patch(
                "modport.mixin_target_check.resolve_target_platform_jars",
                return_value={"mc_jars": [mc_jar], "loader_jars": [], "all_jars": [mc_jar], "diagnostics": []},
            ):
                prepared_lazy = adapter._prepare_role_request(
                    RuntimeRequest(
                        invocation_id="inv-lazy",
                        agent="coder",
                        config={},
                        prompt="fix",
                        input={"unit": "__integrate__", "_sdk_rework_feedback": {"instructions": "Fix mixin"}},
                        workspace=ws,
                        state_dir=root / ".modport/sdk",
                        session_id="s-lazy",
                        deadline=None,
                        metadata={},
                    )
                )
            cached_path = root / "artifacts/deterministic-hints.json"
            self.assertTrue(cached_path.is_file())
            lazy_hints = prepared_lazy.input.get("_modport_deterministic_hints")
            self.assertIsInstance(lazy_hints, dict)
            self.assertEqual(1, lazy_hints["owned_hint_count"])
            self.assertEqual("mixin_target_mismatch", lazy_hints["hints"][0]["kind"])

            # 2) On rework, refreshed artifacts/deterministic-hints.json wins over stale .modport/in/deterministic-hints.json.
            (ws / ".modport/in/deterministic-hints.json").write_text(
                json.dumps({
                    "schema_version": 1,
                    "scan_complete": False,
                    "missing_skill_kinds": [],
                    "scan_findings": [{"rule_id": "stale-rule", "recommendation": "Stale hint"}],
                    "mixin_target_check": {"mixin_check_complete": True, "mismatch_count": 0, "mismatches": []},
                }),
                encoding="utf-8",
            )
            cached_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "scan_complete": True,
                    "missing_skill_kinds": [],
                    "scan_findings": [{"rule_id": "fresh-rule", "recommendation": "Fresh hint"}],
                    "mixin_target_check": {"mixin_check_complete": True, "mismatch_count": 0, "mismatches": []},
                }),
                encoding="utf-8",
            )
            prepared_rework = adapter._prepare_role_request(
                RuntimeRequest(
                    invocation_id="inv-rework",
                    agent="coder",
                    config={},
                    prompt="fix",
                    input={"unit": "__integrate__", "_sdk_rework_feedback": {"instructions": "Fix again"}},
                    workspace=ws,
                    state_dir=root / ".modport/sdk",
                    session_id="s-rework",
                    deadline=None,
                    metadata={},
                )
            )
            rework_hints = prepared_rework.input.get("_modport_deterministic_hints")
            self.assertIsInstance(rework_hints, dict)
            self.assertEqual(1, rework_hints["owned_hint_count"])
            self.assertEqual("Fresh hint", rework_hints["hints"][0]["recommendation"])


if __name__ == "__main__":
    unittest.main()
