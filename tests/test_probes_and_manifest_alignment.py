"""Manifest alignment, NeoForge probes, source compile probes, game client harness, and target protocol tests."""
from __future__ import annotations

# --- Source: test_manifest_alignment.py ---
import json

from pathlib import Path

import struct

import tempfile

import unittest

from zipfile import ZipFile

from modport.manifest_alignment import (
    MAX_TEXT_FILE_BYTES,
    align_manifests,
    extract_jar_manifest,
    extract_tree_manifest,
    normalize_datapack_path,
    target_uses_singular_datapacks,
)

def _write_files(base: Path, files: dict[str, str | bytes]) -> None:
    for rel, content in files.items():
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")

def _write_jar(jar_path: Path, entries: dict[str, str | bytes]) -> None:
    jar_path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(jar_path, "w") as archive:
        for rel, content in entries.items():
            archive.writestr(rel, content)

def _source_fixture() -> dict[str, str]:
    return {
        "gradle.properties": "mod_id=examplemod\n",
        "src/main/resources/META-INF/mods.toml": (
            'modLoader="javafml"\n'
            'loaderVersion="[47,)"\n'
            '[[mods]]\n'
            'modId="${mod_id}"\n'
            'version="1.0.0"\n'
        ),
        "src/main/java/com/example/ExampleMod.java": (
            "package com.example;\n"
            "public class ExampleMod {\n"
            "    public static final DeferredRegister<Block> BLOCKS = DeferredRegister.create(ForgeRegistries.BLOCKS, \"examplemod\");\n"
            "    public static final DeferredRegister<Item> ITEMS = DeferredRegister.create(ForgeRegistries.ITEMS, \"examplemod\");\n"
            "    public static final RegistryObject<Block> ALPHA = BLOCKS.register(\"alpha_block\", Block::new);\n"
            "    public static final RegistryObject<Item> BETA = ITEMS.register(\"beta_item\", Item::new);\n"
            "}\n"
        ),
        "src/main/resources/data/examplemod/recipes/alpha.json": json.dumps({"type": "minecraft:crafting_shaped"}),
        "src/main/resources/data/examplemod/loot_tables/blocks/alpha_block.json": json.dumps({"pools": []}),
        "src/main/resources/data/examplemod/tags/blocks/mineable/pickaxe.json": json.dumps({"values": []}),
        "src/main/resources/data/examplemod/tags/items/ingots.json": json.dumps({"values": []}),
        "src/main/resources/assets/examplemod/models/item/beta_item.json": json.dumps({"parent": "minecraft:item/generated"}),
        "src/main/resources/assets/examplemod/lang/en_us.json": json.dumps({"item.examplemod.beta_item": "Beta Item"}),
    }

def _target_fixture_26_1() -> dict[str, str]:
    return {
        "gradle.properties": "mod_id=examplemod\n",
        "src/main/resources/META-INF/neoforge.mods.toml": (
            'modLoader="javafml"\n'
            'loaderVersion="[1,)"\n'
            '[[mods]]\n'
            'modId="${mod_id}"\n'
            'version="2.0.0"\n'
        ),
        "src/main/java/com/example/ExampleMod.java": (
            "package com.example;\n"
            "public class ExampleMod {\n"
            "    public static final DeferredRegister.Blocks BLOCKS = DeferredRegister.createBlocks(\"examplemod\");\n"
            "    public static final DeferredRegister.Items ITEMS = DeferredRegister.createItems(\"examplemod\");\n"
            "    public static final DeferredBlock<Block> ALPHA = BLOCKS.registerSimpleBlock(\"alpha_block\");\n"
            "    public static final DeferredItem<Item> BETA = ITEMS.registerSimpleItem(\"beta_item\");\n"
            "}\n"
        ),
        "src/main/resources/data/examplemod/recipe/alpha.json": json.dumps({"type": "minecraft:crafting_shaped"}),
        "src/main/resources/data/examplemod/loot_table/blocks/alpha_block.json": json.dumps({"pools": []}),
        "src/main/resources/data/examplemod/tags/block/mineable/pickaxe.json": json.dumps({"values": []}),
        "src/main/resources/data/examplemod/tags/item/ingots.json": json.dumps({"values": []}),
        "src/main/resources/assets/examplemod/items/beta_item.json": json.dumps({"model": {"type": "minecraft:model"}}),
        "src/main/resources/assets/examplemod/lang/en_us.json": json.dumps({"item.examplemod.beta_item": "Beta Item"}),
    }

def _jar_entries_26_1(target_files: dict[str, str | bytes]) -> dict[str, str | bytes]:
    jar_entries: dict[str, str | bytes] = {
        "com/example/ExampleMod.class": b"\xca\xfe\xba\xbe\x00\x00\x00\x45",
        "META-INF/neoforge.mods.toml": (
            'modLoader="javafml"\n'
            'loaderVersion="[1,)"\n'
            '[[mods]]\n'
            'modId="examplemod"\n'
            'version="2.0.0"\n'
        ),
    }
    prefix = "src/main/resources/"
    for rel, content in target_files.items():
        if rel.startswith(prefix) and rel != prefix + "META-INF/neoforge.mods.toml":
            jar_entries[rel[len(prefix):]] = content
    return jar_entries

class ManifestAlignmentTests(unittest.TestCase):
    def test_packaged_descriptor_requires_utf8_toml_and_arrays_of_tables(self) -> None:
        minimal = '[[mods]]\nmodId="demo"\n'
        invalid = {
            "duplicate": minimal + 'displayName="Demo"\ndisplayName="Demo"\n',
            "syntax": minimal + "version=[\n",
            "encoding": minimal.encode() + b"# \xff\n",
            "mods table": '[mods]\nmodId="demo"\n',
            "mixins table": minimal + '[mixins]\nconfig="demo.json"\n',
            "mods array": 'mods=["demo"]',
            "mixins array": 'mixins=[{config="demo.json"}, 1]\n' + minimal,
            "oversized": minimal + "#" * MAX_TEXT_FILE_BYTES,
        }
        with tempfile.TemporaryDirectory() as tmp:
            jar = Path(tmp) / "demo.jar"
            for descriptor, version in (("META-INF/neoforge.mods.toml", "1.21.1"), ("META-INF/mods.toml", "1.20.1")):
                for label, content in {"valid": minimal, **invalid}.items():
                    with self.subTest(descriptor=descriptor, case=label):
                        _write_jar(jar, {descriptor: content, "Demo.class": self._build_class_bytes("Demo")})
                        manifest = extract_jar_manifest(jar)
                        report = align_manifests({}, {}, manifest, mod_id="demo", target_minecraft=version)
                        if label == "valid":
                            self.assertEqual("passed", report["status"], report["errors"])
                        else:
                            self.assertEqual([descriptor], manifest["invalid_toml_entries"])
                            self.assertEqual("failed", report["status"])
                            violations = {v["code"]: v for v in report["violations"]}
                            self.assertEqual([descriptor], violations["malformed_mods_toml"]["items"])

    def test_legacy_descriptor_errors_apply_only_to_non_singular_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jar = Path(tmp) / "demo.jar"
            _write_jar(jar, {
                "META-INF/neoforge.mods.toml": '[[mods]]\nmodId="demo"\n',
                "META-INF/mods.toml": "[",
                "Demo.class": self._build_class_bytes("Demo"),
            })
            manifest = extract_jar_manifest(jar)
            for version, expected in (("1.21.1", "passed"), ("1.20.1", "failed")):
                with self.subTest(version=version):
                    report = align_manifests({}, {}, manifest, mod_id="demo", target_minecraft=version)
                    self.assertEqual(expected, report["status"], report["errors"])

    def test_source_template_retains_mod_and_mixin_hints_before_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(root, {"src/main/templates/META-INF/neoforge.mods.toml":
                '[[mods]]\nmodId="${mod_id}"\nversion=${mod_version}\n[[mixins]]\nconfig="demo.json"\n'})
            manifest = extract_tree_manifest(root, fallback_mod_id="demo")
            self.assertEqual(["demo"], manifest["declared_mod_ids"])
            self.assertEqual(["demo.json"], manifest["mixin_configs"])

    def test_singular_datapack_version_detection_and_path_normalization(self) -> None:
        self.assertFalse(target_uses_singular_datapacks("1.20.1"))
        self.assertTrue(target_uses_singular_datapacks("1.21"))
        self.assertTrue(target_uses_singular_datapacks("1.21.1"))
        self.assertTrue(target_uses_singular_datapacks("26.1"))
        self.assertTrue(target_uses_singular_datapacks("26.1.0.19-beta"))

        self.assertEqual(("recipe", "alpha", True), normalize_datapack_path("recipes/alpha.json"))
        self.assertEqual(("recipe", "alpha", False), normalize_datapack_path("recipe/alpha.json"))
        self.assertEqual(("loot_table", "blocks/a", True), normalize_datapack_path("loot_tables/blocks/a.json"))
        self.assertEqual(("tags/block", "mineable/pickaxe", True), normalize_datapack_path("tags/blocks/mineable/pickaxe.json"))
        self.assertEqual(("tags/item", "ingots", True), normalize_datapack_path("tags/items/ingots.json"))

    def test_120_to_26_1_parity_with_runtime_registries_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "baseline"
            dst = root / "worktree"
            jar = root / "examplemod-2.0.0.jar"
            _write_files(src, _source_fixture())
            target_files = _target_fixture_26_1()
            _write_files(dst, target_files)
            _write_jar(jar, _jar_entries_26_1(target_files))

            src_manifest = extract_tree_manifest(src, fallback_mod_id="examplemod")
            dst_manifest = extract_tree_manifest(dst, fallback_mod_id="examplemod")
            jar_manifest = extract_jar_manifest(jar, fallback_mod_id="examplemod")
            runtime = {
                "block": ["examplemod:alpha_block"],
                "item": ["examplemod:beta_item"],
            }
            report = align_manifests(
                src_manifest,
                dst_manifest,
                jar_manifest,
                runtime_registries=runtime,
                target_minecraft="26.1",
            )
            self.assertEqual("passed", report["status"])
            self.assertEqual([], report["errors"])
            self.assertEqual([], report["warnings"])

    def test_rejects_legacy_plural_datapack_paths_and_missing_registrations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "baseline"
            dst = root / "worktree"
            jar = root / "examplemod-2.0.0.jar"
            _write_files(src, _source_fixture())
            bad_target = _target_fixture_26_1()
            bad_target["src/main/resources/data/examplemod/recipes/legacy.json"] = json.dumps({"type": "minecraft:crafting_shaped"})
            bad_target["src/main/java/com/example/ExampleMod.java"] = (
                "package com.example;\n"
                "public class ExampleMod {\n"
                "    public static final DeferredRegister.Blocks BLOCKS = DeferredRegister.createBlocks(\"examplemod\");\n"
                "    public static final DeferredBlock<Block> ALPHA = BLOCKS.registerSimpleBlock(\"alpha_block\");\n"
                "}\n"
            )
            _write_files(dst, bad_target)
            _write_jar(jar, _jar_entries_26_1(bad_target))

            report = align_manifests(
                extract_tree_manifest(src),
                extract_tree_manifest(dst),
                extract_jar_manifest(jar),
                runtime_registries={"block": ["examplemod:alpha_block"], "item": []},
                mod_id="examplemod",
                target_minecraft="26.1",
            )
            self.assertEqual("failed", report["status"])
            codes = {v["code"] for v in report["violations"]}
            self.assertIn("unmigrated_legacy_datapack_directory", codes)
            self.assertIn("missing_static_registration", codes)
            self.assertIn("missing_runtime_registry_entry", codes)

    def test_rejects_missing_neoforge_toml_malformed_json_and_missing_item_definition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "baseline"
            dst = root / "worktree"
            jar = root / "examplemod-broken.jar"
            _write_files(src, _source_fixture())
            target_files = _target_fixture_26_1()
            target_files.pop("src/main/resources/assets/examplemod/items/beta_item.json")
            target_files["src/main/resources/data/examplemod/recipe/broken.json"] = "{invalid json"
            _write_files(dst, target_files)
            jar_entries = _jar_entries_26_1(target_files)
            jar_entries.pop("META-INF/neoforge.mods.toml")
            _write_jar(jar, jar_entries)

            report = align_manifests(
                extract_tree_manifest(src),
                extract_tree_manifest(dst),
                extract_jar_manifest(jar),
                mod_id="examplemod",
                target_minecraft="26.1",
            )
            self.assertEqual("failed", report["status"])
            codes = {v["code"] for v in report["violations"]}
            self.assertIn("missing_neoforge_mods_toml", codes)
            self.assertIn("malformed_resource_json", codes)
            self.assertIn("missing_asset_definition", codes)

    def test_dynamic_registration_emits_warning_not_false_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "baseline"
            dst = root / "worktree"
            jar = root / "examplemod-dyn.jar"
            _write_files(src, _source_fixture())
            target_files = _target_fixture_26_1()
            target_files["src/main/java/com/example/ExampleMod.java"] = (
                "package com.example;\n"
                "public class ExampleMod {\n"
                "    public static final DeferredRegister.Blocks BLOCKS = DeferredRegister.createBlocks(\"examplemod\");\n"
                "    public static final DeferredRegister.Items ITEMS = DeferredRegister.createItems(\"examplemod\");\n"
                "    static void init(String dyn) { BLOCKS.registerSimpleBlock(dyn); BLOCKS.registerSimpleBlock(\"alpha_block\"); ITEMS.registerSimpleItem(\"beta_item\"); }\n"
                "}\n"
            )
            _write_files(dst, target_files)
            _write_jar(jar, _jar_entries_26_1(target_files))

            report = align_manifests(
                extract_tree_manifest(src),
                extract_tree_manifest(dst),
                extract_jar_manifest(jar),
                runtime_registries={"block": ["examplemod:alpha_block"], "item": ["examplemod:beta_item"]},
                mod_id="examplemod",
                target_minecraft="26.1",
            )
            self.assertEqual("passed", report["status"])
            self.assertEqual([], report["violations"])
            self.assertTrue(any(w["code"] == "dynamic_registrations_observed" for w in report["warnings"]))

    def test_helper_wrapped_deferred_register_and_constants_resolve_statically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "worktree"
            _write_files(
                dst,
                {
                    "gradle.properties": "mod_id=examplemod\n",
                    "src/main/resources/META-INF/neoforge.mods.toml": (
                        'modLoader="javafml"\n'
                        'loaderVersion="[1,)"\n'
                        '[[mods]]\n'
                        'modId="${mod_id}"\n'
                        'version="2.0.0"\n'
                    ),
                    "src/main/java/com/example/Ids.java": (
                        "package com.example;\n"
                        "public class Ids {\n"
                        '    public static final String MAIN_BLOCK = "alpha_block";\n'
                        '    public static final String MAIN_BE = "alpha_be";\n'
                        "}\n"
                    ),
                    "src/main/java/com/example/ExampleMod.java": (
                        "package com.example;\n"
                        "public class ExampleMod {\n"
                        '    static final String EXTRA_KEY = "world_key";\n'
                        "    public ExampleMod(IEventBus modBus) {\n"
                        "        DeferredRegister<Block> blocks = defreg(modBus, Registries.BLOCK);\n"
                        "        DeferredRegister<BlockEntityType<?>> tileEntities = helper(modBus, myCustomHelper());\n"
                        "        DeferredRegister<DataComponentType<?>> dataComponents = defreg(modBus, Registries.DATA_COMPONENT_TYPE);\n"
                        "        blocks.register(Ids.MAIN_BLOCK, Block::new);\n"
                        "        tileEntities.register(Ids.MAIN_BE, BlockEntityType::new);\n"
                        "        dataComponents.register(EXTRA_KEY, DataComponentType::new);\n"
                        "        blocks.register(modBus);\n"
                        "    }\n"
                        "}\n"
                    ),
                },
            )
            manifest = extract_tree_manifest(dst)
            regs = manifest["static_registrations"]
            self.assertEqual(["alpha_be", "alpha_block", "world_key"], regs["all_entry_names"])
            self.assertEqual([], regs["dynamic_registrations"])
            self.assertEqual(["alpha_block"], regs["by_category"]["block"])
            self.assertEqual(["alpha_be"], regs["by_category"]["block_entity_type"])
            self.assertEqual(["world_key"], regs["by_category"]["data_component_type"])

    def test_jar_allows_fml_jar_version_and_comments_while_flagging_unexpanded_gradle_vars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "baseline"
            dst = root / "worktree"
            jar_ok = root / "examplemod-ok.jar"
            jar_bad = root / "examplemod-bad.jar"
            _write_files(src, _source_fixture())
            target_files = _target_fixture_26_1()
            _write_files(dst, target_files)

            entries_ok = _jar_entries_26_1(target_files)
            entries_ok["META-INF/neoforge.mods.toml"] = (
                "# NeoForge comment mentioning ${file.jarVersion} or ${mod_version}\n"
                'modLoader="javafml"\n'
                'loaderVersion="[1,)"\n'
                '[[mods]]\n'
                'modId="examplemod"\n'
                'version="${file.jarVersion}"\n'
            )
            _write_jar(jar_ok, entries_ok)
            jar_ok_manifest = extract_jar_manifest(jar_ok, fallback_mod_id="examplemod")
            self.assertEqual([], jar_ok_manifest["unexpanded_toml_placeholders"])
            ok_report = align_manifests(
                extract_tree_manifest(src),
                extract_tree_manifest(dst),
                jar_ok_manifest,
                mod_id="examplemod",
                target_minecraft="26.1",
            )
            self.assertEqual("passed", ok_report["status"], ok_report["violations"])

            entries_bad = _jar_entries_26_1(target_files)
            entries_bad["META-INF/neoforge.mods.toml"] = (
                'modLoader="javafml"\n'
                'loaderVersion="[1,)"\n'
                '[[mods]]\n'
                'modId="examplemod"\n'
                'version="${mod_version}"\n'
            )
            _write_jar(jar_bad, entries_bad)
            jar_bad_manifest = extract_jar_manifest(jar_bad, fallback_mod_id="examplemod")
            self.assertEqual(["META-INF/neoforge.mods.toml"], jar_bad_manifest["unexpanded_toml_placeholders"])
            bad_report = align_manifests(
                extract_tree_manifest(src),
                extract_tree_manifest(dst),
                jar_bad_manifest,
                mod_id="examplemod",
                target_minecraft="26.1",
            )
            self.assertEqual("failed", bad_report["status"])
            self.assertIn("unexpanded_mods_toml_placeholder", {v["code"] for v in bad_report["violations"]})

    @staticmethod
    def _valid_png_1x1() -> bytes:
        return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0) + b"\x00\x00\x00\x00"

    @staticmethod
    def _build_class_bytes(
        this_cls: str,
        *,
        super_cls: str = "java/lang/Object",
        interfaces: tuple[str, ...] = (),
        extra_classes: tuple[str, ...] = (),
        string_constants: tuple[str, ...] = (),
        method_sigs: tuple[tuple[str, str], ...] = (),
        annotations: tuple[tuple[str, dict[str, tuple[str, object]]], ...] = (),
    ) -> bytes:
        cp_entries: list[bytes] = []

        def add_utf8(s: str) -> int:
            raw = s.encode("utf-8")
            cp_entries.append(struct.pack(">BH", 1, len(raw)) + raw)
            return len(cp_entries)

        def add_cls(name: str) -> int:
            name_idx = add_utf8(name)
            cp_entries.append(struct.pack(">BH", 7, name_idx))
            return len(cp_entries)

        def add_str(s: str) -> int:
            s_idx = add_utf8(s)
            cp_entries.append(struct.pack(">BH", 8, s_idx))
            return len(cp_entries)

        this_idx = add_cls(this_cls)
        super_idx = add_cls(super_cls)
        iface_indices = [add_cls(i) for i in interfaces]
        for extra in extra_classes:
            add_cls(extra)
        for txt in string_constants:
            add_str(txt)

        methods_buf = bytearray(struct.pack(">H", len(method_sigs)))
        for mname, mdesc in method_sigs:
            mn_idx = add_utf8(mname)
            md_idx = add_utf8(mdesc)
            methods_buf += struct.pack(">HHHH", 0x0001, mn_idx, md_idx, 0)

        attrs_buf = bytearray()
        if annotations:
            rva_name_idx = add_utf8("RuntimeVisibleAnnotations")
            ann_payload = bytearray(struct.pack(">H", len(annotations)))
            for ann_desc, pairs in annotations:
                ann_type_idx = add_utf8(ann_desc)
                ann_payload += struct.pack(">HH", ann_type_idx, len(pairs))
                for pname, (kind, val) in pairs.items():
                    ann_payload += struct.pack(">H", add_utf8(pname))
                    if kind == "enum":
                        td_idx = add_utf8(val[0])
                        cn_idx = add_utf8(val[1])
                        ann_payload += b"e" + struct.pack(">HH", td_idx, cn_idx)
                    elif kind == "enum_array":
                        ann_payload += b"[" + struct.pack(">H", len(val))
                        for tdesc, cname in val:
                            ann_payload += b"e" + struct.pack(">HH", add_utf8(tdesc), add_utf8(cname))
            attrs_buf += struct.pack(">H", 1) + struct.pack(">HI", rva_name_idx, len(ann_payload)) + ann_payload
        else:
            attrs_buf += struct.pack(">H", 0)

        out = bytearray(struct.pack(">IHHH", 0xCAFEBABE, 0, 69, len(cp_entries) + 1))
        for item in cp_entries:
            out += item
        out += struct.pack(">HHHH", 0x0021, this_idx, super_idx, len(iface_indices))
        for idx in iface_indices:
            out += struct.pack(">H", idx)
        out += struct.pack(">H", 0)  # fields
        out += methods_buf
        out += attrs_buf
        return bytes(out)

    def test_bytecode_dist_client_leak_and_png_texture_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dst = root / "worktree"
            target_files = _target_fixture_26_1()
            target_files["src/main/resources/assets/examplemod/textures/gui/panel.png"] = self._valid_png_1x1()
            _write_files(dst, target_files)
            dst_manifest = extract_tree_manifest(dst, fallback_mod_id="examplemod")

            safe_jar = root / "safe.jar"
            safe_entries = _jar_entries_26_1(target_files)
            safe_entries["com/example/ClientEvents.class"] = self._build_class_bytes(
                "com/example/ClientEvents",
                extra_classes=("net/neoforged/neoforge/client/event/RegisterMenuScreensEvent",),
                string_constants=("examplemod:textures/gui/panel.png",),
                annotations=(
                    (
                        "Lnet/neoforged/fml/common/EventBusSubscriber;",
                        {"value": ("enum_array", [("Lnet/neoforged/api/distmarker/Dist;", "CLIENT")])},
                    ),
                ),
            )
            safe_entries["com/example/gui/ExampleScreen.class"] = self._build_class_bytes(
                "com/example/gui/ExampleScreen",
                super_cls="net/minecraft/client/gui/screens/inventory/AbstractContainerScreen",
            )
            _write_jar(safe_jar, safe_entries)
            safe_report = align_manifests(
                None,
                dst_manifest,
                extract_jar_manifest(safe_jar, fallback_mod_id="examplemod"),
                mod_id="examplemod",
                target_minecraft="26.1",
            )
            self.assertEqual("passed", safe_report["status"], safe_report["violations"])

            bad_jar = root / "bad.jar"
            bad_entries = _jar_entries_26_1(target_files)
            bad_entries["assets/examplemod/textures/gui/corrupt.png"] = b"not a png"
            bad_entries["assets/examplemod/textures/gui/zero.png"] = (
                b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">IIBBBBB", 0, 16, 8, 2, 0, 0, 0) + b"\x00\x00\x00\x00"
            )
            bad_entries["com/example/CommonEvents.class"] = self._build_class_bytes(
                "com/example/CommonEvents",
                extra_classes=("net/neoforged/neoforge/client/event/RegisterMenuScreensEvent",),
                annotations=(("Lnet/neoforged/fml/common/EventBusSubscriber;", {}),),
            )
            bad_entries["com/example/ExamplePayload.class"] = self._build_class_bytes(
                "com/example/ExamplePayload",
                interfaces=("net/minecraft/network/protocol/common/custom/CustomPacketPayload",),
                extra_classes=("net/minecraft/client/Minecraft",),
            )
            bad_entries["com/example/BrokenRenderer.class"] = self._build_class_bytes(
                "com/example/BrokenRenderer",
                string_constants=("examplemod:textures/gui/missing.png",),
            )
            _write_jar(bad_jar, bad_entries)
            bad_jar_manifest = extract_jar_manifest(bad_jar, fallback_mod_id="examplemod")
            self.assertEqual(2, len(bad_jar_manifest["client_side_leaks"]), bad_jar_manifest["client_side_leaks"])
            bad_report = align_manifests(
                None,
                dst_manifest,
                bad_jar_manifest,
                mod_id="examplemod",
                target_minecraft="26.1",
            )
            self.assertEqual("failed", bad_report["status"])
            codes = {v["code"] for v in bad_report["violations"]}
            self.assertIn("dedicated_server_client_leak", codes)
            self.assertIn("corrupt_or_empty_png_texture", codes)
            self.assertIn("missing_referenced_texture", codes)

    def test_fabric_tree_manifest_and_jar_remnant_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "fabric-src"
            _write_files(
                src,
                {
                    "gradle.properties": "mod_id=examplemod\n",
                    "src/main/resources/fabric.mod.json": json.dumps({
                        "schemaVersion": 1,
                        "id": "${mod_id}",
                        "mixins": [
                            "examplemod.mixins.json",
                            {"config": "examplemod.client.mixins.json", "environment": "client"},
                        ],
                    }),
                },
            )
            src_manifest = extract_tree_manifest(src, fallback_mod_id="examplemod")
            self.assertTrue(src_manifest["has_fabric_mod_json"])
            self.assertEqual(["examplemod"], src_manifest["declared_mod_ids"])
            self.assertEqual(
                ["examplemod.mixins.json", "examplemod.client.mixins.json"],
                src_manifest["mixin_configs"],
            )

            _write_files(
                src,
                {
                    "src/main/resources/META-INF/neoforge.mods.toml": (
                        'modLoader="javafml"\n'
                        'loaderVersion="[1,)"\n'
                        '[[mods]]\n'
                        'modId="neodemo"\n'
                        'version="1.0.0"\n'
                        '[[mixins]]\n'
                        'config="neodemo.mixins.json"\n'
                    ),
                },
            )
            mixed_manifest = extract_tree_manifest(src, fallback_mod_id="examplemod")
            self.assertTrue(mixed_manifest["has_neoforge_mods_toml"])
            self.assertTrue(mixed_manifest["has_fabric_mod_json"])
            self.assertEqual(["neodemo"], mixed_manifest["declared_mod_ids"])
            self.assertEqual(["neodemo.mixins.json"], mixed_manifest["mixin_configs"])

            bad_jar = root / "fabric-remnant.jar"
            target_files = _target_fixture_26_1()
            bad_entries = _jar_entries_26_1(target_files)
            bad_entries["fabric.mod.json"] = json.dumps({"schemaVersion": 1, "id": "examplemod"})
            bad_entries["com/example/FabricClientHook.class"] = self._build_class_bytes(
                "com/example/FabricClientHook",
                extra_classes=("net/fabricmc/api/EnvType",),
            )
            _write_jar(bad_jar, bad_entries)
            jar_manifest = extract_jar_manifest(bad_jar, fallback_mod_id="examplemod")
            self.assertEqual(["fabric.mod.json"], jar_manifest["forbidden_fabric_descriptors"])
            self.assertEqual(
                ["com/example/FabricClientHook -> net/fabricmc/api/EnvType"],
                jar_manifest["forbidden_fabric_references"],
            )
            report = align_manifests(
                {},
                {},
                jar_manifest,
                mod_id="examplemod",
                target_minecraft="26.3",
            )
            self.assertEqual("failed", report["status"])
            codes = {v["code"] for v in report["violations"]}
            self.assertIn("fabric_descriptor_remnant_in_jar", codes)
            self.assertIn("fabric_bytecode_remnant_in_jar", codes)

    def test_cross_file_receivers_holder_helpers_and_migrated_domain_declarations_align(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "baseline"
            dst = root / "worktree"
            jar = root / "examplemod-26.4.jar"
            src_files = _source_fixture()
            src_files["src/main/java/com/example/ExampleMod.java"] = (
                "package com.example;\n"
                "public class ExampleMod {\n"
                "    public static final DeferredRegister<Block> BLOCKS = DeferredRegister.create(BuiltInRegistries.BLOCK, \"examplemod\");\n"
                "    public static final DeferredRegister<Item> ITEMS = DeferredRegister.create(BuiltInRegistries.ITEM, \"examplemod\");\n"
                "    public static final DeferredRegister<ParticleType<?>> PARTICLES = DeferredRegister.create(BuiltInRegistries.PARTICLE_TYPE, \"examplemod\");\n"
                "    public static final DeferredRegister<ArmorMaterial> MATERIALS = DeferredRegister.create(BuiltInRegistries.ARMOR_MATERIAL, \"examplemod\");\n"
                "    public static final DeferredRegister<Enchantment> ENCHANTMENTS = DeferredRegister.create(BuiltInRegistries.ENCHANTMENT, \"examplemod\");\n"
                "    public static final Holder<Block> ALPHA = BLOCKS.register(\"alpha_block\", Block::new);\n"
                "    public static final Holder<Item> BETA = ITEMS.register(\"beta_item\", Item::new);\n"
                "    public static final Holder<ParticleType<?>> FLAME = PARTICLES.register(\"flame_particle\", ParticleType::new);\n"
                "    public static final Holder<ArmorMaterial> BONELORD = MATERIALS.register(\"bonelord\", ArmorMaterial::new);\n"
                "    public static final Holder<ArmorMaterial> WARLOCK = MATERIALS.register(\"warlock_robes\", ArmorMaterial::new);\n"
                "    public static final Holder<Enchantment> SOUL = ENCHANTMENTS.register(\"soul_snatcher\", Enchantment::new);\n"
                "}\n"
            )
            _write_files(src, src_files)

            target_files = _target_fixture_26_1()
            target_files.pop("src/main/java/com/example/ExampleMod.java")
            target_files["src/main/java/com/example/ModRegistries.java"] = (
                "package com.example;\n"
                "public class ModRegistries {\n"
                "    public static final DeferredRegister<Block> BLOCKS = DeferredRegister.create(Registries.BLOCK, \"examplemod\");\n"
                "    public static final DeferredRegister<Item> ITEMS = DeferredRegister.create(Registries.ITEM, \"examplemod\");\n"
                "}\n"
            )
            target_files["src/main/java/com/example/ModContent.java"] = (
                "package com.example;\n"
                "public class ModContent {\n"
                "    static DeferredHolder<Item, Item> addItem(String name) { return ModRegistries.ITEMS.register(name, Item::new); }\n"
                "    public static final DeferredHolder<Block, Block> ALPHA = ModRegistries.BLOCKS.register(\n"
                "        Identifier.fromNamespaceAndPath(\"examplemod\", \"alpha_block\"), Block::new);\n"
                "    public static final DeferredHolder<Item, Item> BETA = addItem(\"beta_item\");\n"
                "    public static final ArmorMaterial BONELORD = new ArmorMaterial(25);\n"
                "    public static final ArmorMaterial WARLOCK = material(\"warlock_robes\", 15);\n"
                "    public static final ResourceKey<Enchantment> SOUL = ResourceKey.create(\n"
                "        Registries.ENCHANTMENT, Identifier.fromNamespaceAndPath(\"examplemod\", \"soul_snatcher\"));\n"
                "    static void onRegister(RegisterEvent event) {\n"
                "        event.register(Registries.PARTICLE_TYPE, helper -> {\n"
                "            helper.register(Identifier.fromNamespaceAndPath(\"examplemod\", \"flame_particle\"), new ParticleType());\n"
                "        });\n"
                "    }\n"
                "}\n"
            )
            _write_files(dst, target_files)
            _write_jar(jar, _jar_entries_26_1(target_files))

            src_manifest = extract_tree_manifest(src, fallback_mod_id="examplemod")
            dst_manifest = extract_tree_manifest(dst, fallback_mod_id="examplemod")
            jar_manifest = extract_jar_manifest(jar, fallback_mod_id="examplemod")
            self.assertEqual(["bonelord", "warlock_robes"], src_manifest["static_registrations"]["by_category"]["armor_material"])
            report = align_manifests(src_manifest, dst_manifest, jar_manifest, mod_id="examplemod", target_minecraft="26.4")
            self.assertEqual("passed", report["status"], report["violations"])

            # Legacy settled v1 source_manifest snapshots stored ARMOR_MATERIAL under "other".
            legacy_src = json.loads(json.dumps(src_manifest))
            legacy_src["static_registrations"]["by_category"]["other"] = legacy_src["static_registrations"]["by_category"].pop("armor_material")
            legacy_rep = align_manifests(legacy_src, dst_manifest, jar_manifest, mod_id="examplemod", target_minecraft="26.4")
            self.assertEqual("passed", legacy_rep["status"], legacy_rep["violations"])

            # Bare String constants or unregistered BuiltInRegistries objects must still fail static registration checks.
            bad_dst = root / "bad_worktree"
            bad_files = dict(target_files)
            bad_files["src/main/java/com/example/ModContent.java"] = (
                "package com.example;\n"
                "public class ModContent {\n"
                "    static DeferredHolder<Item, Item> addItem(String name) { return ModRegistries.ITEMS.register(name, Item::new); }\n"
                "    public static final DeferredHolder<Block, Block> ALPHA = ModRegistries.BLOCKS.register(\"alpha_block\", Block::new);\n"
                "    public static final DeferredHolder<Item, Item> BETA = addItem(\"beta_item\");\n"
                "    public static final String BONELORD = \"bonelord\";\n"
                "    public static final ArmorMaterial WARLOCK = material(\"warlock_robes\", 15);\n"
                "    public static final ParticleType FLAME_PARTICLE = new ParticleType();\n"
                "    public static final ResourceKey<Enchantment> SOUL = ResourceKey.create(\n"
                "        Registries.ENCHANTMENT, Identifier.fromNamespaceAndPath(\"examplemod\", \"soul_snatcher\"));\n"
                "}\n"
            )
            _write_files(bad_dst, bad_files)
            bad_rep = align_manifests(
                src_manifest,
                extract_tree_manifest(bad_dst, fallback_mod_id="examplemod"),
                jar_manifest,
                mod_id="examplemod",
                target_minecraft="26.4",
            )
            self.assertEqual("failed", bad_rep["status"])
            missing_items = next(v["items"] for v in bad_rep["violations"] if v["code"] == "missing_static_registration")
            self.assertEqual(["bonelord", "flame_particle"], missing_items)


# --- Source: test_neoforge_probe.py ---
import json

from pathlib import Path

import subprocess

import tempfile

import unittest

from modport.client_harness import client_harness_support_files

from modport.neoforge_probe import (
    PROBE_CLIENT_JAVA,
    PROBE_MOD_ID,
    PROBE_SERVER_JAVA,
    build_probe_init_script,
    parse_probe_report,
    scan_log_resource_errors,
    stage_probe_support,
)

def _find_cached_26_x_toolchain(repo_root: Path, mc_prefix: str) -> tuple[Path, list[Path]] | None:
    cache_roots = [repo_root / "cache"]
    runs_dir = repo_root / "runs"
    if runs_dir.is_dir():
        for run_p in sorted(runs_dir.iterdir()):
            cand = run_p / "runtime-storage" / "cache"
            if cand.is_dir():
                cache_roots.append(cand)
    for cache_root in cache_roots:
        if not cache_root.is_dir():
            continue
        javacs = sorted(cache_root.glob("gradle/*/jdks/*25*/bin/javac"))
        if not javacs:
            continue
        mc_jars = sorted((cache_root / "projects").rglob(f"minecraft-patched-{mc_prefix}*-merged.jar"))
        if not mc_jars:
            mc_jars = sorted((cache_root / "minecraft").rglob(f"minecraft-patched-{mc_prefix}*-merged.jar"))
        if not mc_jars:
            continue
        dep_patterns = (
            f"neoforge-{mc_prefix}*-universal.jar",
            "loader-*.jar",
            "bus-*.jar",
            "mergetool-*.jar",
            "jspecify-*.jar",
            "datafixerupper-*.jar",
            "fastutil-*.jar",
            "brigadier-*.jar",
            "netty-buffer-*.jar",
            "netty-common-*.jar",
            "asm-9*.jar",
            "joml-*.jar",
        )
        jars = [mc_jars[0]]
        for pattern in dep_patterns:
            matches = sorted(cache_root.glob(f"gradle/*/caches/modules-2/**/{pattern}"))
            if matches:
                jars.append(matches[-1])
        return javacs[0], jars
    return None


def _find_cached_26_1_toolchain(repo_root: Path) -> tuple[Path, list[Path]] | None:
    return _find_cached_26_x_toolchain(repo_root, "26.1")

class NeoForgeProbeTests(unittest.TestCase):
    def test_stage_probe_support_and_init_script_without_tabs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staged = stage_probe_support(root, "exec-probe-1")
            host_dir = Path(staged["host_dir"])
            self.assertTrue((host_dir / "src/modport/harness/ClientDiagnostics.java").is_file())
            self.assertTrue((host_dir / "src/modport/probe/ModPortProbeMod.java").is_file())
            self.assertTrue((host_dir / "src/modport/probe/ModPortProbeClient.java").is_file())
            self.assertTrue((host_dir / "resources/META-INF/neoforge.mods.toml").is_file())
            self.assertNotIn("\t", (host_dir / "src/modport/probe/ModPortProbeMod.java").read_text(encoding="utf-8"))
            self.assertNotIn("\t", (host_dir / "src/modport/probe/ModPortProbeClient.java").read_text(encoding="utf-8"))
            for token in ("ProbeNetworkInspector", "loadStatic", "handleUpdateTag", "StreamCodec"):
                self.assertIn(token, PROBE_SERVER_JAVA)
            for token in ("getScreenFactory", "getConstructor", "widget_overlap", "slot_overlap", "GuiGraphicsExtractor"):
                self.assertIn(token, PROBE_CLIENT_JAVA)
            self.assertNotIn("\t", PROBE_SERVER_JAVA)
            self.assertNotIn("\t", PROBE_CLIENT_JAVA)

            server_init = build_probe_init_script(
                side="server",
                execution_id="exec-probe-1",
                nonce="nonce-abc",
                expected_mods=["examplemod"],
                sandbox_src_dir=staged["sandbox_src_dir"],
                sandbox_resources_dir=staged["sandbox_resources_dir"],
            )
            self.assertIn("compileModportProbeJava", server_init)
            self.assertIn("modportProbeJar", server_init)
            self.assertIn("eula.txt", server_init)
            self.assertIn("runServer", server_init)
            self.assertIn("org.gradle.process.JavaForkOptions", server_init)
            self.assertIn("--nogui", server_init)
            self.assertNotIn("\t", server_init)

            binary_init = build_probe_init_script(
                side="client",
                execution_id="exec-probe-2",
                nonce="nonce-xyz",
                expected_mods=["examplemod"],
                sandbox_src_dir=staged["sandbox_src_dir"],
                sandbox_resources_dir=staged["sandbox_resources_dir"],
                binary_classes_sandbox_path="/modport-artifact/classes",
            )
            self.assertIn("/modport-artifact/classes", binary_init)
            self.assertIn("compileJava", binary_init)
            self.assertIn("runClient", binary_init)
            self.assertNotIn("\t", binary_init)

    def test_parse_probe_report_and_log_scanner(self) -> None:
        payload = {
            "schema_version": 1,
            "kind": "neoforge_probe_report",
            "side": "server",
            "execution_id": "exec-1",
            "nonce": "nonce-1",
            "status": "passed",
            "reached_title": False,
            "acceptance_evidence": False,
            "loaded_mods": ["examplemod"],
            "missing_mods": [],
            "runtime_registries": {"block": ["examplemod:alpha_block"], "item": ["examplemod:alpha_item"]},
            "exercised_counts": {"blocks": 1, "block_entities": 0, "items": 1, "creative_tabs": 1},
            "errors": [],
        }
        log = "Starting server\nMODPORT_NEOFORGE_PROBE " + json.dumps(payload) + "\nStopping\n"
        parsed = parse_probe_report(log, side="server", execution_id="exec-1", nonce="nonce-1")
        self.assertEqual("passed", parsed["status"])
        self.assertEqual(["examplemod"], parsed["loaded_mods"])
        self.assertEqual("modport_probe", PROBE_MOD_ID)

        with self.assertRaises(ValueError):
            parse_probe_report(log, side="server", execution_id="exec-1", nonce="wrong-nonce")
        with self.assertRaises(ValueError):
            parse_probe_report(log, side="client", execution_id="exec-1", nonce="nonce-1")
        with self.assertRaises(ValueError):
            parse_probe_report("no marker", side="server", execution_id="exec-1", nonce="nonce-1")

        noisy_log = "\n".join([
            "[main/ERROR] [minecraft/RecipeManager]: Parsing error loading recipe examplemod:broken_smelt",
            "[main/WARN] [minecraft/ModelBakery]: Unable to load model: 'examplemod:item/missing#inventory'",
            "[main/ERROR] [other]: Parsing error loading recipe othermod:unrelated",
            "[Render thread/ERROR]: Uncaught exception in thread \"Render thread\"",
            "[modloading-worker-1/ERROR]: Failed to create mod instance. ModID: examplemod",
            "Caused by: org.spongepowered.asm.mixin.injection.throwables.InjectionError: Critical injection failure: hookPlayStatic",
        ])
        errors = scan_log_resource_errors(noisy_log, ["examplemod"])
        self.assertEqual(5, len(errors))
        self.assertFalse(any("othermod:unrelated" in row for row in errors))
        self.assertTrue(any("Failed to create mod instance" in row for row in errors))
        self.assertTrue(any("Critical injection failure" in row for row in errors))

    def test_summarize_probe_result_reports_actual_client_stages_seen(self) -> None:
        from modport.neoforge_probe import _summarize_probe_result

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            ws = Path(tmp) / "ws"
            root.mkdir()
            ws.mkdir()
            absent = _summarize_probe_result(
                root=root,
                workspace=ws,
                execution_id="exec-client",
                side="client",
                nonce="n1",
                expected_mods=["examplemod"],
                completed=subprocess.CompletedProcess(["gradle"], 1, "Failed to create mod instance"),
                timed_out=False,
                log_path=root / "logs" / "neoforge-client-probe.log",
                include_client_diagnostics=True,
            )
            self.assertEqual([], absent["client_stages_seen"])

            diag_lines = "\n".join([
                "MODPORT_CLIENT_STATE " + json.dumps({
                    "schema_version": 1, "kind": "client_diagnostic", "execution_id": "exec-client",
                    "sequence": 0, "elapsed_ms": 5, "stage_elapsed_ms": 5, "stage": "startup",
                    "screen": "", "overlay": "", "world_present": False, "player_present": False,
                    "last_test": "", "error_code": "", "detail": "",
                }),
                "MODPORT_CLIENT_STATE " + json.dumps({
                    "schema_version": 1, "kind": "client_diagnostic", "execution_id": "exec-client",
                    "sequence": 1, "elapsed_ms": 25, "stage_elapsed_ms": 10, "stage": "title",
                    "screen": "net.minecraft.client.gui.screens.TitleScreen", "overlay": "",
                    "world_present": False, "player_present": False,
                    "last_test": "", "error_code": "", "detail": "",
                }),
            ])
            partial = _summarize_probe_result(
                root=root,
                workspace=ws,
                execution_id="exec-client",
                side="client",
                nonce="n1",
                expected_mods=["examplemod"],
                completed=subprocess.CompletedProcess(["gradle"], 1, diag_lines),
                timed_out=False,
                log_path=root / "logs" / "neoforge-client-probe.log",
                include_client_diagnostics=True,
            )
            self.assertEqual(["startup", "title"], partial["client_stages_seen"])

    def test_probes_invoke_root_qualified_gradle_tasks(self) -> None:
        from unittest.mock import patch
        from modport.neoforge_probe import run_client_probe, run_server_probe

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            worktree = root / "worktree"
            worktree.mkdir(parents=True)
            (worktree / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")

            captured_gradle_cmds: list[list[str]] = []

            def _fake_sandbox(_root, _worktree, cmd, **_kwargs):
                captured_gradle_cmds.append(list(cmd))
                return list(cmd)

            def _fake_exec(args, **_kwargs):
                return subprocess.CompletedProcess(args, 0, "")

            with (
                patch("modport.build_environment._sandboxed_build_command", side_effect=_fake_sandbox),
                patch("modport.build_environment._exec", side_effect=_fake_exec),
                patch("modport.build_environment._locked_java_home", return_value=Path("/java")),
                patch("modport.build_environment._remaining_timeout", return_value=60.0),
            ):
                run_server_probe(root, worktree, execution_id="run-1:acceptance_build:1", mod_ids=["hyperbox"], run_gametest=True)
                run_client_probe(root, worktree, execution_id="run-1:client_smoke:1", mod_ids=["hyperbox"])

            self.assertEqual(2, len(captured_gradle_cmds))
            server_cmd = captured_gradle_cmds[0]
            self.assertIn(":runServer", server_cmd)
            self.assertIn(":runGameTestServer", server_cmd)
            self.assertNotIn("runServer", server_cmd)
            self.assertNotIn("runGameTestServer", server_cmd)

            client_cmd = captured_gradle_cmds[1]
            self.assertIn(":runClient", client_cmd)
            self.assertNotIn("runClient", client_cmd)

    def test_probe_isolates_stdout_from_stderr_and_retries_malformed_transport_once(self) -> None:
        from unittest.mock import patch
        from modport.neoforge_probe import run_client_probe

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            worktree = root / "worktree"
            worktree.mkdir(parents=True)
            (worktree / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")

            exec_id = "run-1:target_verify:1"
            observed_nonces: list[str] = []
            combine_flags: list[bool] = []

            def _fake_sandbox(_root, _worktree, cmd, *, operation=None, **_kwargs):
                probe_ver = ((operation or {}).get("options") or {}).get("probe_verification") or {}
                observed_nonces.append(str(probe_ver.get("nonce") or ""))
                return list(cmd)

            def _client_state_lines() -> str:
                return "\n".join([
                    'MODPORT_CLIENT_STATE {"schema_version":1,"kind":"client_diagnostic","execution_id":'
                    + json.dumps(exec_id)
                    + ',"sequence":0,"elapsed_ms":10,"stage_elapsed_ms":0,"stage":"startup","screen":"","overlay":"","world_present":false,"player_present":false,"last_test":"","error_code":"","detail":""}',
                    'MODPORT_CLIENT_STATE {"schema_version":1,"kind":"client_diagnostic","execution_id":'
                    + json.dumps(exec_id)
                    + ',"sequence":1,"elapsed_ms":50,"stage_elapsed_ms":0,"stage":"title","screen":"net.minecraft.client.gui.screens.TitleScreen","overlay":"","world_present":false,"player_present":false,"last_test":"","error_code":"","detail":""}',
                    'MODPORT_CLIENT_STATE {"schema_version":1,"kind":"client_diagnostic","execution_id":'
                    + json.dumps(exec_id)
                    + ',"sequence":2,"elapsed_ms":90,"stage_elapsed_ms":0,"stage":"finished","screen":"net.minecraft.client.gui.screens.TitleScreen","overlay":"","world_present":false,"player_present":false,"last_test":"neoforge_client_probe","error_code":"","detail":""}',
                ])

            def _fake_exec(args, *, combine_output=True, **_kwargs):
                combine_flags.append(bool(combine_output))
                cur_nonce = observed_nonces[-1]
                if len(combine_flags) == 1:
                    # Simulate a truncated stdout marker on attempt 1 -> triggers 1 transport retry.
                    bad_out = (
                        _client_state_lines()
                        + '\nMODPORT_NEOFORGE_PROBE {"schema_version":1,"kind":"neoforge_probe_report","side":"client","execution_id":'
                        + json.dumps(exec_id)
                        + ',"nonce":'
                        + json.dumps(cur_nonce)
                        + ',"item":["demo:trunc\n'
                    )
                    return subprocess.CompletedProcess(args, 0, bad_out, "[ALSOFT] (EE) available update failed: Broken pipe\n")
                good_report = {
                    "schema_version": 1,
                    "kind": "neoforge_probe_report",
                    "side": "client",
                    "execution_id": exec_id,
                    "nonce": cur_nonce,
                    "status": "passed",
                    "reached_title": True,
                    "acceptance_evidence": False,
                    "loaded_mods": ["demo"],
                    "missing_mods": [],
                    "runtime_registries": {"item": [f"demo:item_{i:03d}" for i in range(220)]},
                    "exercised_counts": {"items": 220, "creative_tabs": 1},
                    "errors": [],
                }
                good_out = _client_state_lines() + "\nMODPORT_NEOFORGE_PROBE " + json.dumps(good_report) + "\n"
                return subprocess.CompletedProcess(args, 0, good_out, "[ALSOFT] (EE) available update failed: Broken pipe\n")

            with (
                patch("modport.build_environment._sandboxed_build_command", side_effect=_fake_sandbox),
                patch("modport.build_environment._exec", side_effect=_fake_exec),
                patch("modport.build_environment._locked_java_home", return_value=Path("/java")),
            ):
                summary = run_client_probe(root, worktree, execution_id=exec_id, mod_ids=["demo"])

            self.assertEqual("passed", summary["status"], summary)
            self.assertEqual([False, False], combine_flags)
            self.assertEqual(2, len(observed_nonces))
            self.assertNotEqual(observed_nonces[0], observed_nonces[1])
            self.assertTrue(summary["reached_title"])
            self.assertEqual(["demo"], summary["loaded_mods"])
            saved = json.loads((worktree / ".modport/probes/neoforge-client-probe.json").read_text(encoding="utf-8"))
            self.assertEqual("passed", saved["status"])

class CachedNeoForgeToolchainProbeTests(unittest.TestCase):
    def _assert_probe_templates_compile(self, mc_prefix: str) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        toolchain = _find_cached_26_x_toolchain(repo_root, mc_prefix)
        if toolchain is None:
            self.skipTest(f"Cached JDK 25 / NeoForge {mc_prefix} jars are not present on this host")
        javac, jars = toolchain
        cp = ":".join(str(jar) for jar in jars)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for rel, content in (
                ("src/modport/harness/ClientDiagnostics.java", client_harness_support_files()["modport/harness/ClientDiagnostics.java"]),
                ("src/modport/probe/ModPortProbeMod.java", PROBE_SERVER_JAVA),
                ("src/modport/probe/ModPortProbeClient.java", PROBE_CLIENT_JAVA),
            ):
                target = base / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            out_dir = base / "classes"
            out_dir.mkdir()
            result = subprocess.run(
                [
                    str(javac),
                    "--release",
                    "25",
                    "-cp",
                    cp,
                    "-d",
                    str(out_dir),
                    str(base / "src/modport/harness/ClientDiagnostics.java"),
                    str(base / "src/modport/probe/ModPortProbeMod.java"),
                    str(base / "src/modport/probe/ModPortProbeClient.java"),
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(0, result.returncode, msg=result.stdout + "\n" + result.stderr)
            self.assertTrue((out_dir / "modport/probe/ModPortProbeMod.class").is_file())
            self.assertTrue((out_dir / "modport/probe/ModPortProbeClient.class").is_file())

    def test_probe_templates_compile_against_cached_neoforge_26_1_with_jdk_25(self) -> None:
        self._assert_probe_templates_compile("26.1")

    def test_probe_templates_compile_against_cached_neoforge_26_3_with_jdk_25(self) -> None:
        self._assert_probe_templates_compile("26.3")

    def test_probe_templates_compile_against_cached_neoforge_26_4_with_jdk_25(self) -> None:
        self._assert_probe_templates_compile("26.4")


# --- Source: test_source_compile_probe.py ---
from dataclasses import replace

from hashlib import sha256

import json

import unittest

from unittest.mock import patch

from pathlib import Path

import subprocess

from modport.source_compile_probe import prepare_source_probe, compile_source_probe, probe_java_home

class SourceCompileProbeTests(unittest.TestCase):
    def setUp(self):
        from tests.test_build_and_environment_cache import BuildPreparationTests
        self.fixture = BuildPreparationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.work = self.fixture.root, self.fixture.worktree
        self.source = self.work / 'src/main/java/Example.java'
        self.source.parent.mkdir(parents=True)
        self.source.write_text('class Example {}')
        (self.work / 'build.gradle').write_text('custom source build')

    def test_probe_copies_candidate_and_locked_configuration_without_changing_original(self):
        probe, props, record = prepare_source_probe(self.root, self.work, self.fixture.manifest)
        self.assertNotEqual(self.work, probe)
        self.assertEqual('class Example {}', (probe / 'src/main/java/Example.java').read_text())
        self.assertEqual('custom source build', (self.work / 'build.gradle').read_text())
        self.assertEqual(self.fixture.contents['build.gradle'], (probe / 'build.gradle').read_text())
        self.assertEqual(['src/main/java/Example.java'], record['source_files'])
        self.assertFalse(record['project_build_verified'])
        self.assertFalse(record['acceptance_evidence'])
        self.assertEqual((('neo_version', '21.1.77'),), props)

    def test_symlinked_sources_and_tampered_mdk_are_rejected(self):
        link = self.source.parent / 'Linked.java'
        link.symlink_to(self.source)
        with self.assertRaises(ValueError):
            prepare_source_probe(self.root, self.work, self.fixture.manifest)
        link.unlink()
        (self.root / 'toolchains/mdk/build.gradle').write_text('tampered')
        with self.assertRaises(ValueError):
            prepare_source_probe(self.root, self.work, self.fixture.manifest)

    def test_sandbox_compilation_is_provisional_and_detects_input_mutation(self):
        def execute(args, **kwargs):
            inner = json.loads(Path(args[args.index('--spec') + 1]).read_text())['argv'] if '--spec' in args else args
            self.assertIn('bwrap', inner[0])
            self.assertIn('--clearenv', inner)
            self.assertIn('compileJava', inner)
            probe = Path(inner[inner.index('--bind') + 1])
            (probe / 'src/main/java/Example.java').write_text('different')
            return subprocess.CompletedProcess(args, 0, 'BUILD SUCCESSFUL')
        with patch('modport.source_compile_probe.probe_java_home', return_value=None), \
                patch('modport.handlers._exec', side_effect=execute):
            result = compile_source_probe(self.root, self.work, self.fixture.manifest)
        self.assertEqual('class Example {}', self.source.read_text())
        self.assertEqual('completed', result['status'])
        self.assertFalse(list((self.root / 'workspaces/source-probes').glob('candidate-*')))
        self.assertFalse(result['record']['project_build_verified'])

    def test_java_probe_uses_authenticated_manifest_and_rejects_changed_bytes(self):
        storage = self.root / 'host-storage'
        (self.root / 'run.json').write_text(json.dumps({'definition': {'workflow_version': 1}}))
        executable = storage / 'cache/gradle/9.1/jdks/jdk/bin/java'
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b'locked java fixture')
        manifest = replace(self.fixture.manifest, gradle_version='9.1', java_toolchain={
            'executable': 'jdks/jdk/bin/java'})
        (self.root / 'artifacts').mkdir(exist_ok=True)
        (self.root / 'artifacts/locked-manifest.json').write_text(json.dumps(manifest.to_dict()))
        with patch.dict('os.environ', {'MODPORT_STORAGE_ROOT': str(storage)}):
            self.assertEqual(executable.parent.parent, probe_java_home(self.root, manifest))
            executable.unlink()
            with self.assertRaises(RuntimeError):
                probe_java_home(self.root, manifest)

    def test_current_compile_probe_consumes_locked_shared_java(self):
        from modport.workflow_version import newest_workflow_version

        version = newest_workflow_version()
        (self.root / 'run.json').write_text(json.dumps({'definition': {'workflow_version': version}}))
        storage = self.root / 'host-storage'
        executable = storage / 'cache/gradle/9.1/jdks/fixture/bin/java'
        executable.parent.mkdir(parents=True)
        executable.write_text('launcher fixture', encoding='utf-8')
        manifest = replace(self.fixture.manifest, gradle_version='9.1', java_toolchain={
            'executable': 'jdks/fixture/bin/java', 'java_sha256': 'supplied-provenance'})
        (self.root / 'artifacts').mkdir(exist_ok=True)
        (self.root / 'artifacts/locked-manifest.json').write_text(json.dumps(manifest.to_dict()))

        with patch.dict('os.environ', {'MODPORT_STORAGE_ROOT': str(storage)}), \
                patch('modport.handlers._sandboxed_build_command', return_value=['sandbox']) as sandbox, \
                patch('modport.handlers._exec', return_value=subprocess.CompletedProcess([], 0, 'ok')):
            result = compile_source_probe(self.root, self.work, manifest)

        self.assertEqual('completed', result['status'], result['detail'])
        self.assertTrue(result['process_executed'])
        self.assertFalse(list((self.root / 'workspaces/source-probes').glob('candidate-*')))
        self.assertEqual(executable.parent.parent, sandbox.call_args.kwargs['java_home'])
        self.assertIn('compileJava', sandbox.call_args.args[2])

    def test_v26_missing_custom_dependencies_remains_a_provisional_diagnostic(self):
        def execute(args, **kwargs):
            return subprocess.CompletedProcess(args, 1,
                '/workspace/src/main/java/Example.java:1: error: package custom.library does not exist')
        with patch('modport.source_compile_probe.probe_java_home', return_value=None), \
                patch('modport.handlers._exec', side_effect=execute):
            result = compile_source_probe(self.root, self.work, self.fixture.manifest)
        self.assertEqual('completed', result['status'])
        self.assertEqual('provisional_source_compile_failed', result['diagnostic_code'])
        self.assertEqual(1, result['probe_returncode'])
        self.assertFalse(result['record']['project_build_verified'])

    def test_v26_probe_infrastructure_failure_is_not_a_compiler_diagnostic(self):
        with patch('modport.source_compile_probe.probe_java_home', return_value=None), \
                patch('modport.handlers._exec', return_value=subprocess.CompletedProcess(
                    [], 1, 'Could not resolve plugin repository')):
            result = compile_source_probe(self.root, self.work, self.fixture.manifest)
        self.assertEqual('failed', result['status'])
        self.assertEqual('provisional_source_compile_failed', result['diagnostic_code'])
        self.assertEqual(1, result['probe_returncode'])

    def test_v26_unrelated_java_shaped_log_cannot_complete_probe(self):
        output = ('Gradle plugin reported: src/main/java/Example.java:1: error: fake\n'
                  '/workspace/src/main/java/Other.java:1: error: not copied\n')
        with patch('modport.source_compile_probe.probe_java_home', return_value=None), \
                patch('modport.handlers._exec', return_value=subprocess.CompletedProcess(
                    [], 1, output)):
            result = compile_source_probe(self.root, self.work, self.fixture.manifest)
        self.assertEqual('failed', result['status'])
        self.assertEqual('provisional_source_compile_failed', result['diagnostic_code'])

    def test_v26_timeout_stays_failed_even_after_partial_compiler_output(self):
        timeout = subprocess.TimeoutExpired([], 5,
            output=b'/workspace/src/main/java/Example.java:1: error: incomplete')
        with patch('modport.source_compile_probe.probe_java_home', return_value=None), \
                patch('modport.handlers._exec', side_effect=timeout):
            result = compile_source_probe(self.root, self.work, self.fixture.manifest)
        self.assertEqual('failed', result['status'])
        self.assertEqual('source_compile_probe_timeout', result['diagnostic_code'])
        self.assertEqual(124, result['probe_returncode'])


# --- Source: test_client_harness.py ---
import json

from pathlib import Path

import shutil

import sys

import subprocess

import tempfile

import unittest

from modport.client_harness import CLIENT_STAGES, STATE_PREFIX, client_harness_support_files, collect_client_diagnostics, parse_client_states, preflight_command, validate_client_state

def state(**updates):
    return {"schema_version": 1, "kind": "client_diagnostic", "execution_id": "exec-1", "sequence": 0, "elapsed_ms": 0, "stage_elapsed_ms": 0, "stage": "startup", "screen": "", "overlay": "", "world_present": False, "player_present": False, "last_test": "", "error_code": "", "detail": "", **updates}

class ClientHarnessTests(unittest.TestCase):
    def test_collector_accepts_only_outer_markers_with_horizontal_indentation(self):
        marker = STATE_PREFIX + json.dumps(state())
        ignored = ["[worker] " + marker, "<system-out>" + marker,
                   "\v" + marker, "\x1b[0m" + marker]
        report = collect_client_diagnostics("\n".join([*ignored, " \t" + marker]),
                                            execution_id="exec-1", raw_log_refs=("logs/stdout.txt",))
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["records"], [state()])
        self.assertEqual(report["marker_count"], 1)
        self.assertEqual(report["raw_log_refs"], ["logs/stdout.txt"])
        self.assertFalse(report["acceptance_evidence"])

    def test_collector_preserves_valid_lines_and_explains_malformed_and_stale_lines(self):
        values = [state(), [], None, state(execution_id="old"),
                  state(sequence=1, elapsed_ms=4, stage="world_ready"),
                  state(sequence=1, elapsed_ms=5, stage="title")]
        log = "\n".join(STATE_PREFIX + json.dumps(value) for value in values)
        report = collect_client_diagnostics(log, execution_id="exec-1")
        self.assertEqual(report["records"], [values[0], values[-1]])
        self.assertEqual([item["line_number"] for item in report["errors"]], [2, 3, 4, 5])
        self.assertIn("stale client execution identity", report["errors"][2]["error"])
        self.assertIn("world milestone", report["errors"][3]["error"])
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["last_record"]["stage"], "title")

    def test_collector_rejects_duplicates_and_time_reversal_but_allows_finished_restart(self):
        values = [state(), state(), state(sequence=1, elapsed_ms=10, stage_elapsed_ms=8),
                  state(sequence=2, elapsed_ms=9),
                  state(sequence=2, elapsed_ms=11, stage_elapsed_ms=7),
                  state(sequence=2, elapsed_ms=12, stage="finished"),
                  state(), state(sequence=1, elapsed_ms=2, stage="finished")]
        report = collect_client_diagnostics("\n".join(STATE_PREFIX + json.dumps(value) for value in values),
                                            execution_id="exec-1")
        self.assertEqual(report["record_count"], 5)
        self.assertEqual(report["invocation_count"], 2)
        self.assertEqual([item["line_number"] for item in report["errors"]], [2, 4, 5])
        self.assertTrue(report["terminal"])
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["invocations"][-1]["last_stage"], "finished")

    def test_collector_keeps_unfinished_and_restarted_streams_separate(self):
        values = [state(), state(sequence=8, elapsed_ms=100, stage="title"),
                  state(elapsed_ms=5), state(sequence=1, elapsed_ms=50, stage="title"),
                  state(sequence=9, elapsed_ms=101, stage="title"),
                  state(sequence=10, elapsed_ms=110, stage="finished"),
                  state(), state(sequence=1, elapsed_ms=5, stage="finished")]
        log = "\n".join(STATE_PREFIX + json.dumps(value) for value in values)
        report = collect_client_diagnostics(log, execution_id="exec-1")
        self.assertEqual(report["records"], values)
        self.assertEqual([item["record_count"] for item in report["invocations"]], [2, 4, 2])
        self.assertEqual(report["invocation_count"], 3)
        self.assertEqual(report["error_count"], 1)
        self.assertIn("boundary unverified", report["errors"][0]["error"])
        first, restarted, _ = report["invocations"]
        self.assertFalse(first["terminal"])
        self.assertEqual(first["completion_status"], "unobserved")
        self.assertTrue(first["interrupted_by_startup"])
        self.assertEqual(restarted["boundary_status"], "provisional")
        self.assertTrue(all(not item["identity_authenticated"] for item in report["invocations"]))
        self.assertEqual(report["status"], "partial")
        self.assertFalse(report["acceptance_evidence"])
        with self.assertRaises(ValueError):
            parse_client_states(log, execution_id="exec-1")

    def test_collector_never_uses_foreign_startup_as_a_segment_boundary(self):
        for stage in ("title", "finished"):
            with self.subTest(stage=stage):
                values = [state(), state(sequence=1, elapsed_ms=10, stage=stage),
                          state(execution_id="other-execution")]
                report = collect_client_diagnostics(
                    "\n".join(STATE_PREFIX + json.dumps(value) for value in values),
                    execution_id=None)
                self.assertEqual(report["records"], values[:2])
                self.assertEqual(report["invocation_count"], 1)
                self.assertEqual(report["error_count"], 1)
                self.assertIn("mixed client diagnostics", report["errors"][0]["error"])
                segment = report["invocations"][0]
                self.assertNotIn("interrupted_by_startup", segment)
                self.assertEqual(segment["last_stage"], stage)
                self.assertEqual(segment["completion_status"],
                    "finished_observed" if stage == "finished" else "unobserved")

    def test_collector_distinguishes_absent_invalid_finished_and_error_diagnostics(self):
        absent = collect_client_diagnostics("ordinary stdout", execution_id="exec-1")
        self.assertEqual(absent["status"], "absent")
        self.assertFalse(absent["terminal"])
        invalid = collect_client_diagnostics(STATE_PREFIX + "{broken", execution_id="exec-1")
        self.assertEqual(invalid["status"], "invalid")
        finished = collect_client_diagnostics(STATE_PREFIX + json.dumps(state(stage="finished")),
                                             execution_id="exec-1")
        self.assertEqual(finished["status"], "finished")
        self.assertFalse(finished["acceptance_evidence"])
        failed = collect_client_diagnostics(STATE_PREFIX + json.dumps(state(error_code="stage_timeout"))
                                           + "\n" + STATE_PREFIX + json.dumps(state()), execution_id="exec-1")
        self.assertEqual(failed["status"], "error")
        self.assertFalse(failed["terminal"])
        self.assertEqual(failed["last_error"]["error_code"], "stage_timeout")
        self.assertEqual(failed["error_count"], 1)
        self.assertEqual(failed["invocation_count"], 2)
        self.assertTrue(failed["invocations"][0]["terminal"])
        self.assertEqual(failed["invocations"][1]["boundary_status"], "provisional")

    def test_collector_bounds_summaries_without_losing_final_status_or_error_counts(self):
        values = [state(sequence=index, elapsed_ms=index) for index in range(300)]
        values.append(state(sequence=300, elapsed_ms=300, stage="finished"))
        log = "\n".join(STATE_PREFIX + json.dumps(value) for value in values)
        report = collect_client_diagnostics(log, execution_id="exec-1", raw_log_refs=("full-stdout",))
        self.assertEqual(report["record_count"], 301)
        self.assertEqual(len(report["records"]), 256)
        self.assertTrue(report["records_truncated"])
        self.assertEqual(report["last_record"], values[-1])
        self.assertEqual(report["status"], "finished")
        malformed = collect_client_diagnostics((STATE_PREFIX + "[]\n") * 70
                                              + STATE_PREFIX + json.dumps(state(detail="x" * 17000)),
                                              execution_id="exec-1")
        self.assertEqual(malformed["error_count"], 71)
        self.assertEqual(len(malformed["errors"]), 64)
        self.assertTrue(malformed["errors_truncated"])
        self.assertEqual(malformed["record_count"], 0)

    def test_strict_diagnostic_identity_order_and_world_state(self):
        log = STATE_PREFIX + json.dumps(state())
        self.assertEqual(len(parse_client_states(log, execution_id="exec-1")), 1)
        for bad in (state(execution_id="old"), state(sequence=True), state(stage="world_ready"), state(stage="characterization"), state(kind="runtime_evidence")):
            with self.assertRaises(ValueError):
                validate_client_state(bad, execution_id="exec-1")
        with self.assertRaises(ValueError):
            parse_client_states(log + '\n' + log)
        with self.assertRaises(ValueError):
            parse_client_states(STATE_PREFIX + '[]')

    def test_phase_timeout_and_unknown_screen(self):
        for error in ("stage_timeout", "unknown_screen", "resource_reload_failed"):
            log = STATE_PREFIX + json.dumps(state(stage="onboarding", error_code=error))
            report = collect_client_diagnostics(log, execution_id="exec-1")
            self.assertEqual(report["status"], "error")
            self.assertEqual(report["last_error"]["error_code"], error)
            self.assertEqual(report["last_record"]["stage"], "onboarding")
            self.assertFalse(report["acceptance_evidence"])

    def test_preflight_is_argv_and_support_is_self_contained(self):
        command = preflight_command("support/preflight.py", game_directory="game;touch /tmp/not-executed")
        self.assertEqual(command[-1], "--game-directory=game;touch /tmp/not-executed")
        self.assertEqual(preflight_command("-c")[1], "./-c")
        with self.assertRaises(ValueError):
            preflight_command("../escape.py")
        files = client_harness_support_files(target_minecraft="1.20.1")
        compile(files["preflight.py"], "preflight.py", "exec")
        self.assertIn("onClose()", files["modport/harness/Minecraft1201Startup.java"])
        self.assertNotIn("modport/harness/Minecraft1201Startup.java", client_harness_support_files(target_minecraft="26.1"))

    def test_preflight_missing_display_and_existing_options(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "preflight.py"
            script.write_text(client_harness_support_files()["preflight.py"])
            game = root / "existing game"
            game.mkdir()
            options = game / "options.txt"
            options.write_text("onboardAccessibility:false\n")
            result = subprocess.run([sys.executable, str(script), "--game-directory", str(game)],
                                    env={"PATH": ""}, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            record = json.loads(result.stdout.removeprefix("MODPORT_CLIENT_PREFLIGHT "))
            self.assertEqual(record["display"]["status"], "unavailable")
            self.assertEqual(record["audio_devices"]["status"], "unknown")
            self.assertTrue(record["game_directory"]["options_present"])
            self.assertFalse(record["acceptance_evidence"])
            self.assertEqual(options.read_text(), "onboardAccessibility:false\n")

    @unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "Java compiler/runtime unavailable for support fixture")
    def test_java_title_reload_reaches_fixture_smoke_consumer_without_gameplay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            recorder = root / 'modport/harness/ClientDiagnostics.java'
            recorder.parent.mkdir(parents=True)
            recorder.write_text(client_harness_support_files()['modport/harness/ClientDiagnostics.java'])
            source = '''import modport.harness.ClientDiagnostics; import java.util.*;
public class TitleReload {
 public static void main(String[] args) {
  Map<String,Long> limits=new HashMap<>();
  for(String stage: new String[]{STAGES}) limits.put(stage,10000L);
  ClientDiagnostics d=new ClientDiagnostics("title-reload",System.out,10000L,limits);
  for(String stage: new String[]{"startup","title","resource_reload","finished"}) {
   d.enter(stage); d.observe("net.minecraft.client.gui.screens.TitleScreen","",false,false);
  }
 }
}'''.replace('STAGES', ','.join(json.dumps(s) for s in CLIENT_STAGES))
            (root / 'TitleReload.java').write_text(source)
            built = subprocess.run(['javac', str(recorder), 'TitleReload.java'], cwd=root,
                                   capture_output=True, text=True, timeout=30)
            self.assertEqual(built.returncode, 0, built.stderr)
            ran = subprocess.run(['java', '-cp', str(root), 'TitleReload'], cwd=root,
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(ran.returncode, 0, ran.stderr)
            records = parse_client_states(ran.stdout, execution_id='title-reload')
            self.assertEqual([r['stage'] for r in records], ['startup', 'title', 'resource_reload', 'finished'])
            self.assertTrue(all(not r['world_present'] and not r['player_present'] for r in records))
            collected = collect_client_diagnostics(
                '\n'.join('    ' + line for line in ran.stdout.splitlines()),
                execution_id='title-reload', raw_log_refs=[{'path': 'support-fixture.stdout'}])
            self.assertEqual(records, collected['records'])
            self.assertEqual('finished', collected['status'])
            self.assertFalse(collected['acceptance_evidence'])

    @unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "Java compiler/runtime unavailable for support fixture")
    def test_real_java_recorder_and_typed_adapter_fixture(self):
        # These are small API doubles, not Minecraft acceptance tests or project code.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = client_harness_support_files(target_minecraft="1.20.1")
            sources = {key: value for key, value in files.items() if key.endswith('.java')}
            sources.update({
                'net/minecraft/client/gui/screens/Screen.java': 'package net.minecraft.client.gui.screens; public class Screen {}',
                'net/minecraft/client/gui/screens/TitleScreen.java': 'package net.minecraft.client.gui.screens; public class TitleScreen extends Screen {}',
                'net/minecraft/client/gui/screens/AccessibilityOnboardingScreen.java': 'package net.minecraft.client.gui.screens; import net.minecraft.client.Minecraft; public class AccessibilityOnboardingScreen extends Screen { private final Minecraft mc; public AccessibilityOnboardingScreen(Minecraft mc) {this.mc=mc;} public void onClose() {mc.screen=new TitleScreen();mc.options.onboardAccessibility=false;} }',
                'net/minecraft/client/Minecraft.java': 'package net.minecraft.client; import net.minecraft.client.gui.screens.Screen; public class Minecraft {public Screen screen; public Object level,player; public Options options=new Options(); public Object getOverlay(){return null;} public static class Options {public boolean onboardAccessibility=true;}}',
                'Fixture.java': '''import modport.harness.*; import net.minecraft.client.*; import net.minecraft.client.gui.screens.*; import java.util.*;
public class Fixture {
 static ClientDiagnostics recorder(long deadline) {
  Map<String,Long> limits=new HashMap<>();
  for(String s: new String[]{STAGES}) limits.put(s,deadline);
  return new ClientDiagnostics("exec-1",System.out,10000,limits);
 }
 public static void main(String[] args) throws Exception {
  Minecraft mc=new Minecraft(); ClientDiagnostics d=recorder(10000);
  mc.screen=new AccessibilityOnboardingScreen(mc);
  if(Minecraft1201Startup.reachTitle(mc,d)) throw new AssertionError();
  if(!Minecraft1201Startup.reachTitle(mc,d)||mc.options.onboardAccessibility) throw new AssertionError();
  mc.screen=new Screen(); Minecraft1201Startup.reachTitle(mc,d);
  if(!d.stopped()||!(mc.screen instanceof Screen)) throw new AssertionError();
  ClientDiagnostics existing=recorder(10000); mc.screen=new TitleScreen(); mc.options.onboardAccessibility=false;
  if(!Minecraft1201Startup.reachTitle(mc,existing)) throw new AssertionError();
  ClientDiagnostics timeout=recorder(1); Thread.sleep(5); timeout.observe("", "", false, false);
  if(!timeout.stopped()) throw new AssertionError();
 }
}'''.replace('STAGES', ','.join(json.dumps(s) for s in CLIENT_STAGES))})
            for name, source in sources.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(source)
            built = subprocess.run(['javac', *sources], cwd=root, capture_output=True, text=True, timeout=30)
            self.assertEqual(built.returncode, 0, built.stderr)
            result = subprocess.run(['java', '-cp', str(root), 'Fixture'], cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            records = [validate_client_state(json.loads(line[len(STATE_PREFIX):])) for line in result.stdout.splitlines()]
            self.assertEqual([r['stage'] for r in records[:2]], ['onboarding', 'title'])
            self.assertEqual(records[2]['error_code'], 'unknown_screen')
            self.assertEqual(records[-1]['error_code'], 'stage_timeout')

class ClientLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for name in ('launch.py', 'preflight.py'):
            (self.root / name).write_text(client_harness_support_files()[name])
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.environment = {'PATH': str(self.bin), 'MODPORT_EXECUTION_ID': 'launch-1', 'FAKE_PID': str(self.root / 'display.pid')}

    def fake_display(self):
        source = '''import os,sys,time
open(os.environ['FAKE_PID'],'w').write(str(os.getpid()))
fd=int(sys.argv[sys.argv.index('-displayfd')+1])
os.write(fd,b'77\\n');os.close(fd)
while True: time.sleep(1)
'''
        path = self.bin / 'Xvfb'
        path.write_text('#!' + sys.executable + '\n' + source)
        path.chmod(0o755)

    def argv(self, code, *options):
        return [sys.executable, str(self.root / 'launch.py'), *options, '--', sys.executable, '-c', code]

    def run_wrapper(self, code, *options):
        return subprocess.run(self.argv(code, *options), env=self.environment, capture_output=True, text=True, timeout=10)

    def test_existing_display_and_failure_propagation(self):
        from modport.client_harness import parse_environment_report
        self.environment['DISPLAY'] = ':4321'
        existing_display = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        def clean_existing():
            existing_display.terminate()
            existing_display.wait(timeout=5)
        self.addCleanup(clean_existing)
        result = self.run_wrapper('import os,sys; assert os.environ["DISPLAY"]==":4321"; assert "SDL_VIDEO_FORCE_EGL" not in os.environ; assert "CI" not in os.environ; assert os.stat(os.environ["XDG_RUNTIME_DIR"]).st_mode & 0o777 == 0o700; sys.exit(7)')
        self.assertEqual(result.returncode, 7, result.stderr)
        value = parse_environment_report(result.stdout, 'launch-1')
        self.assertFalse(value['display_owned'])
        self.assertTrue(value['xdg_runtime_private'])
        self.assertFalse((self.root / 'display.pid').exists())
        self.assertIsNone(existing_display.poll())

    def test_missing_xvfb_is_environment_error(self):
        from modport.client_harness import parse_environment_report
        result = self.run_wrapper('raise AssertionError("must not execute")')
        self.assertEqual(result.returncode, 69, result.stderr)
        self.assertEqual(parse_environment_report(result.stdout, 'launch-1')['error_code'], 'xvfb_unavailable')

    def assert_display_gone(self):
        import os
        pid = int((self.root / 'display.pid').read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_owned_display_cleanup_and_diagnostic(self):
        from modport.client_harness import parse_environment_report
        self.fake_display()
        result = self.run_wrapper('import os; assert os.environ["DISPLAY"]==":77"; assert os.environ.get("SDL_VIDEO_FORCE_EGL")=="1"; assert os.environ.get("CI")=="true"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(parse_environment_report(result.stdout, 'launch-1')['display_owned'])
        self.assert_display_gone()
        self.environment['SDL_VIDEO_FORCE_EGL'] = '0'
        override = self.run_wrapper('import os; assert os.environ["DISPLAY"]==":77"; assert os.environ.get("SDL_VIDEO_FORCE_EGL")=="0"; assert os.environ.get("CI")=="true"')
        self.assertEqual(override.returncode, 0, override.stderr)
        self.assert_display_gone()

    def test_owned_display_reaps_hung_post_crash_modal_without_workload_timeout(self):
        import time
        from modport.client_harness import parse_environment_report

        self.fake_display()
        started = time.monotonic()
        result = self.run_wrapper(
            'import sys, time; print("#@!@# Game crashed! Crash report saved to: #@!@# /workspace/run/crash.txt", flush=True); time.sleep(60)',
            '--timeout', '10', '--crash-grace', '0.25',
        )
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertLess(elapsed, 5.0)
        self.assert_display_gone()
        self.assertIn('#@!@# Game crashed! Crash report saved to: #@!@# /workspace/run/crash.txt', result.stdout)
        env_rep = parse_environment_report(result.stdout, 'launch-1')
        self.assertIsNotNone(env_rep)
        self.assertEqual('', env_rep['error_code'])

    def test_timeout_and_signal_cleanup(self):
        import signal
        import time
        self.fake_display()
        result = self.run_wrapper('import time; time.sleep(60)', '--timeout', '0.4')
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assert_display_gone()
        (self.root / 'display.pid').unlink()
        workload_pid = self.root / 'workload.pid'
        process = subprocess.Popen(self.argv('import os,time; open(' + repr(str(workload_pid)) + ', "w").write(str(os.getpid())); time.sleep(60)'), env=self.environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        deadline = time.monotonic() + 5
        while not workload_pid.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(workload_pid.exists())
        process.send_signal(signal.SIGTERM)
        output, error = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 143, error + output)
        self.assert_display_gone()
        import os
        with self.assertRaises(ProcessLookupError):
            os.kill(int(workload_pid.read_text()), 0)

    def test_environment_parser_rejects_stale_or_evidence(self):
        from modport.client_harness import parse_environment_report
        for value in ({'schema_version': 1, 'kind': 'client_environment_diagnostic', 'execution_id': 'old', 'acceptance_evidence': False}, {'schema_version': 1, 'kind': 'client_environment_diagnostic', 'execution_id': 'launch-1', 'acceptance_evidence': True}):
            with self.assertRaises(ValueError):
                parse_environment_report('MODPORT_CLIENT_PREFLIGHT ' + json.dumps(value), 'launch-1')

    def test_owned_display_isolates_large_stdout_marker_from_concurrent_native_stderr_and_reaps_stderr_crash(self):
        import time
        from modport.neoforge_probe import parse_probe_report
        from modport.telemetry import run_process

        self.fake_display()
        nonce = 'cd' * 24
        workload_code = (
            'import json, os, time\n'
            'doc = {\n'
            '    "schema_version": 1, "kind": "neoforge_probe_report", "side": "client",\n'
            '    "execution_id": "launch-1", "nonce": ' + repr(nonce) + ', "status": "passed",\n'
            '    "reached_title": True, "acceptance_evidence": False,\n'
            '    "loaded_mods": ["demo"], "missing_mods": [],\n'
            '    "runtime_registries": {"item": [f"demo:sanguine_item_{i:03d}" for i in range(500)]},\n'
            '    "exercised_counts": {"items": 500, "creative_tabs": 1}, "errors": [],\n'
            '}\n'
            'line = ("MODPORT_NEOFORGE_PROBE " + json.dumps(doc) + "\\n").encode("utf-8")\n'
            'assert len(line) > 10000\n'
            'os.write(1, line[:8192])\n'
            'time.sleep(0.03)\n'
            'os.write(2, b"[ALSOFT] (EE) available update failed: Broken pipe\\n")\n'
            'time.sleep(0.03)\n'
            'os.write(1, line[8192:])\n'
        )
        for idx, combine in enumerate((False, True)):
            completed = run_process(
                self.argv(workload_code, '--timeout', '10'),
                cwd=self.root,
                log=self.root / f'probe-{idx}.log',
                timeout=10,
                env=self.environment,
                combine_output=combine,
            )
            self.assertEqual(0, completed.returncode, completed.stderr)
            parsed = parse_probe_report(completed.stdout, side='client', execution_id='launch-1', nonce=nonce)
            self.assertEqual('passed', parsed['status'])
            self.assertEqual(500, len(parsed['runtime_registries']['item']))
            self.assertIn('[ALSOFT] (EE) available update failed: Broken pipe', completed.stderr)
            self.assert_display_gone()
            (self.root / 'display.pid').unlink()

        # Crash markers emitted on stderr must also reap hung post-crash clients promptly.
        started = time.monotonic()
        crash_res = self.run_wrapper(
            'import sys, time; sys.stderr.write("#@!@# Game crashed! Crash report saved to: #@!@# /workspace/run/crash.txt\\n"); sys.stderr.flush(); time.sleep(60)',
            '--timeout', '10', '--crash-grace', '0.25',
        )
        self.assertEqual(1, crash_res.returncode)
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertIn('#@!@# Game crashed!', crash_res.stderr)
        self.assert_display_gone()


# --- Source: test_shared_game_session_policy.py ---
import os

from pathlib import Path

import shutil

import subprocess

import tempfile

import unittest

from modport.target_session import target_session_support_files

class SharedGameSessionPolicyTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('javac') and shutil.which('java'), 'Java compiler required')
    def test_real_java_preservation_explicit_case_and_host_reset_policies(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            support = root / 'modport/harness/SharedGameSession.java'
            support.parent.mkdir(parents=True)
            support.write_text(target_session_support_files()['modport/harness/SharedGameSession.java'])
            probe = root / 'PolicyProbe.java'
            probe.write_text(r'''import modport.harness.SharedGameSession;
import java.util.*;
public final class PolicyProbe {
    static int state = 7, before, after, written;
    static SharedGameSession.Adapter<Integer> adapter = new SharedGameSession.Adapter<Integer>() {
        public Integer start() { return 1; }
        public void resetBefore(Integer session, String id) { before++; state = 0; }
        public void resetAfter(Integer session, String id) { after++; state = 0; }
        public void close(Integer session) { }
    };
    static SharedGameSession.Case<Integer> test(String id, int expected, boolean reset) {
        return new SharedGameSession.Case<>(id, Arrays.asList("state"), session -> {
            if (state != expected) throw new AssertionError("lost preserved world state: " + state);
            state++;
            return new SharedGameSession.Observation(Collections.singletonMap("state", true),
                Collections.singletonMap("worldState", state));
        }, reset);
    }
    public static void main(String[] args) {
        boolean hostReset = Boolean.parseBoolean(System.getenv("MODPORT_WORLD_RESET"));
        SharedGameSession<Integer> group = new SharedGameSession<>(adapter,
            (id, observation) -> written++, Arrays.asList(
                test("first", hostReset ? 0 : 7, false),
                test("second", hostReset ? 0 : 8, false), test("explicit", 0, true)));
        group.requirePassed("first"); group.requirePassed("second"); group.requirePassed("explicit");
        group.run();
        int expected = hostReset ? 3 : 1;
        if (before != expected || after != expected || written != 3)
            throw new AssertionError("unexpected reset/evidence counts");
        state = 9;
        SharedGameSession<Integer> explicitlyReset = new SharedGameSession<>(adapter,
            (id, observation) -> {}, Arrays.asList(test("sessionReset", 0, false)), true);
        explicitlyReset.requirePassed("sessionReset");
        SharedGameSession<Integer> failedReset = new SharedGameSession<>(
            new SharedGameSession.Adapter<Integer>() {
                public Integer start() { return 1; }
                public void resetBefore(Integer session, String id) { }
                public void resetAfter(Integer session, String id) { throw new IllegalStateException("reset failed"); }
                public void close(Integer session) { }
            }, (id, observation) -> { throw new AssertionError("failed reset wrote success evidence"); },
            Arrays.asList(test("failedReset", 0, true)), true);
        Map<String, SharedGameSession.Receipt> receipts = failedReset.run();
        if (receipts.get("failedReset").passed) throw new AssertionError("reset failure passed");
        System.out.println("preservation and explicit resets passed");
    }
}
''')
            compile_result = subprocess.run(['javac', '-d', str(root), str(support), str(probe)],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(0, compile_result.returncode, compile_result.stdout + compile_result.stderr)
            for value in (None, 'false', 'true'):
                environment = dict(os.environ)
                environment.pop('MODPORT_WORLD_RESET', None)
                if value is not None:
                    environment['MODPORT_WORLD_RESET'] = value
                with self.subTest(host_reset=value):
                    result = subprocess.run(['java', '-cp', str(root), 'PolicyProbe'],
                        env=environment, capture_output=True, text=True, timeout=15)
                    self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                    self.assertIn('preservation and explicit resets passed', result.stdout)


class TreeSitterJvmAstTests(unittest.TestCase):
    def test_kotlin_trailing_lambda_and_unicode_java_imports_parse_via_tree_sitter(self):
        from modport.jvm_ast import java_import_spans
        from modport.manifest_alignment import extract_tree_manifest

        java_src = (
            "// 中文注释包含伪造 import net.minecraftforge.Fake;\n"
            "package com.example;\n"
            "import static net.minecraftforge.common.MinecraftForge.EVENT_BUS;\n"
            "import net.minecraftforge.fml.common.Mod;\n"
            "import java.util.*;\n"
            "public class Sample {\n"
            "    String block = \"\"\"\n"
            "        import net.minecraftforge.InTextBlock;\n"
            "    \"\"\";\n"
            "}\n"
        )
        spans = java_import_spans(java_src)
        extracted = [(name, java_src[s:e]) for name, s, e in spans]
        self.assertEqual(
            [
                ("net.minecraftforge.common.MinecraftForge.EVENT_BUS", "net.minecraftforge.common.MinecraftForge.EVENT_BUS"),
                ("net.minecraftforge.fml.common.Mod", "net.minecraftforge.fml.common.Mod"),
            ],
            extracted,
        )

        with tempfile.TemporaryDirectory() as td:
            tree = Path(td)
            kt_file = tree / "src/main/kotlin/com/example/ModContent.kt"
            kt_file.parent.mkdir(parents=True)
            kt_file.write_text(
                "package com.example\n"
                "const val WAND_ID = \"arcane_wand\"\n"
                "object ModContent {\n"
                "    val ITEMS: DeferredRegister.Items = DeferredRegister.createItems(\"examplemod\")\n"
                "    val TABS = DeferredRegister.create(Registries.CREATIVE_MODE_TAB, \"examplemod\")\n"
                "    val WAND = ITEMS.register(WAND_ID) { createWand() }\n"
                "    val MAIN_TAB = TABS.register(\"main_tab\") { buildTab() }\n"
                "    fun init(bus: Any) { ITEMS.register(bus) }\n"
                "}\n",
                encoding="utf-8",
            )
            manifest = extract_tree_manifest(tree, fallback_mod_id="examplemod")
            self.assertEqual(
                {"creative_mode_tab": ["main_tab"], "item": ["arcane_wand"]},
                manifest["static_registrations"]["by_category"],
            )

    def test_ast_extracts_qualified_types_ignores_comment_and_string_noise(self):
        from modport.jvm_ast import extract_jvm_manifest_facts
        from modport.manifest_alignment import extract_tree_manifest

        java_src = (
            "package com.example;\n"
            "public class ModEntries {\n"
            "    public static final net.neoforged.neoforge.registries.DeferredRegister<net.minecraft.world.level.block.entity.BlockEntityType<?>> BE =\n"
            "        net.neoforged.neoforge.registries.DeferredRegister.create(customKey(), /* ITEMS */ \"items\");\n"
            "    public static final Object HYPER = BE.register(\"hyper_be\", () -> null);\n"
            "}\n"
            "class MyGen extends pkg.BlockStateProvider {}\n"
            "class NotGen extends BaseClass { String note = \"FakeProvider\"; }\n"
        )
        facts = extract_jvm_manifest_facts(java_src, is_kotlin=False)
        self.assertTrue(facts.has_datagen_hint)
        self.assertEqual(1, len(facts.deferred_decls))
        self.assertEqual("BlockEntityType", facts.deferred_decls[0].type_arg)
        self.assertNotIn("ITEMS", facts.deferred_decls[0].arg_identifiers)
        self.assertNotIn("items", facts.deferred_decls[0].arg_identifiers)

        no_gen_java = "class NotGen extends BaseClass { /* BlockStateProvider */ String note = \"FakeProvider\"; }\n"
        self.assertFalse(extract_jvm_manifest_facts(no_gen_java, is_kotlin=False).has_datagen_hint)

        kt_gen = "class KtGen : pkg.RecipeProvider(\"arg\")\n"
        self.assertTrue(extract_jvm_manifest_facts(kt_gen, is_kotlin=True).has_datagen_hint)
        kt_no_gen = "class NotKtGen : BaseClass(\"FakeProvider\") /* DataProvider */\n"
        self.assertFalse(extract_jvm_manifest_facts(kt_no_gen, is_kotlin=True).has_datagen_hint)

        with tempfile.TemporaryDirectory() as td:
            tree = Path(td)
            jfile = tree / "src/main/java/com/example/ModEntries.java"
            jfile.parent.mkdir(parents=True)
            jfile.write_text(java_src, encoding="utf-8")
            manifest = extract_tree_manifest(tree, fallback_mod_id="examplemod")
            self.assertEqual(
                {"block_entity_type": ["hyper_be"]},
                manifest["static_registrations"]["by_category"],
            )

    def test_non_identifier_template_datapack_files_ignored_while_valid_entries_enforced(self):
        from modport.manifest_alignment import align_manifests, extract_tree_manifest

        with tempfile.TemporaryDirectory() as td:
            src_tree = Path(td) / "src_tree"
            (src_tree / "src/main/resources/data/demo/tags/block").mkdir(parents=True)
            (src_tree / "src/main/resources/data/demo/tags/block/CUSTOM_WOOD_logs.template.json").write_text(
                '{"values": []}',
                encoding="utf-8",
            )
            (src_tree / "src/main/resources/data/demo/tags/block/real_logs.json").write_text(
                '{"values": []}',
                encoding="utf-8",
            )
            extracted = extract_tree_manifest(src_tree, fallback_mod_id="demo")
            self.assertEqual({"tags/block": ["demo:real_logs"]}, extracted["datapack_entries"])

            # Also verify backward-compat filtering when comparing against a frozen source-manifest.json
            legacy_src_manifest = {
                "declared_mod_ids": ["demo"],
                "datapack_entries": {"tags/block": ["demo:CUSTOM_WOOD_logs.template", "demo:real_logs"]},
            }
            jar_manifest_ok = {
                "class_count": 5,
                "declared_mod_ids": ["demo"],
                "has_neoforge_mods_toml": True,
                "datapack_entries": {"tags/block": ["demo:real_logs"]},
            }
            aligned_ok = align_manifests(
                legacy_src_manifest,
                None,
                jar_manifest_ok,
                mod_id="demo",
                target_minecraft="26.3",
                target_loader="neoforge",
            )
            self.assertEqual("passed", aligned_ok["status"], aligned_ok)

            jar_manifest_missing_real = {
                **jar_manifest_ok,
                "datapack_entries": {"tags/block": []},
            }
            aligned_bad = align_manifests(
                legacy_src_manifest,
                None,
                jar_manifest_missing_real,
                mod_id="demo",
                target_minecraft="26.3",
                target_loader="neoforge",
            )
            self.assertEqual("failed", aligned_bad["status"])
            self.assertEqual(["data/tags/block/demo:real_logs"], aligned_bad["violations"][0]["items"])


if __name__ == '__main__':
    unittest.main()
