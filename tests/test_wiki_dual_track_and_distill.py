"""Dual-track Wiki schema v2, range GraphRAG, build-pack merger, target-JAR codemod guard, and live distillation tests."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from dispatcher_sdk.agents.ports import RuntimeRequest

from modport.agent_runtime import StructuredRoleAdapter
from modport.deterministic_stages import run_deterministic_codemod
from modport.graph_rag import (
    ingest_wiki_pages,
    match_wiki_pitfalls_for_unit,
    query_context_graph,
    run_graph_path,
)
from modport.knowledge_library import (
    compare_versions,
    infer_applies_to_from_observations,
    matches_version_pair,
    version_spec_matches,
)
from modport.wiki_contributions import ContributionStore
from modport.wiki_distill import WikiDistillManager
from modport.wiki_knowledge import build_pack, harvest_worker_inbox, import_pack, prepare_references


class DualTrackWikiAndMergerTests(unittest.TestCase):
    def test_version_range_matching_handles_numeric_versions_and_loader_lines(self) -> None:
        self.assertGreater(compare_versions("21.1.215", "21.1.20"), 0)
        self.assertTrue(version_spec_matches(">=1.20.1 <=1.20.4", "1.20.2"))
        self.assertFalse(version_spec_matches(">=1.20.1 <=1.20.4", "1.21.1"))
        self.assertTrue(version_spec_matches("21.1.*", "21.1.215"))
        self.assertFalse(version_spec_matches("21.1.*", "21.0.140"))

        inferred = infer_applies_to_from_observations(
            "platform",
            [
                {
                    "source": {"minecraft": "1.20.1", "loader": "forge", "loader_version": "47.3.0"},
                    "target": {"minecraft": "1.21.1", "loader": "neoforge", "loader_version": "21.1.209"},
                }
            ],
        )
        self.assertEqual("47.*", inferred["source"]["loader_version"])
        self.assertEqual("21.1.*", inferred["target"]["loader_version"])
        self.assertTrue(
            matches_version_pair(
                "platform",
                {"applies_to": inferred},
                {"minecraft": "1.20.1", "loader": "forge", "loader_version": "47.4.0"},
                {"minecraft": "1.21.1", "loader": "neoforge", "loader_version": "21.1.215"},
            )
        )

    def test_build_pack_merges_submissions_demotes_conflicting_codemods_and_renders_overview(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            lib = base / "wiki-lib"
            inbox = lib / "inbox" / "platform"
            inbox.mkdir(parents=True, exist_ok=True)

            sub1 = {
                "schema_version": 2,
                "id": "sub-1",
                "kind": "platform",
                "source": {"minecraft": "1.20.1", "loader": "forge", "loader_version": "47.3.0"},
                "target": {"minecraft": "1.21.1", "loader": "neoforge", "loader_version": "21.1.209"},
                "codemod_rules": [
                    {
                        "id": "entity-renderers-event",
                        "kind": "java_import",
                        "source_value": "net.minecraftforge.client.event.EntityRenderersEvent",
                        "target_value": "net.neoforged.neoforge.client.event.EntityRenderersEvent",
                    },
                    {
                        "id": "bad-mechanical-simplechannel",
                        "kind": "java_import",
                        "source_value": "net.minecraftforge.network.simple.SimpleChannel",
                        "target_value": "net.neoforged.neoforge.network.PacketDistributor",
                    },
                    {
                        "id": "ambiguous-event",
                        "kind": "java_import",
                        "source_value": "net.minecraftforge.client.event.RenderGuiOverlayEvent",
                        "target_value": "net.neoforged.neoforge.client.event.RenderGuiEvent",
                    },
                ],
                "entries": [
                    {
                        "id": "simplechannel-to-payload",
                        "category": "networking",
                        "summary": "SimpleChannel is removed in favor of CustomPacketPayload and StreamCodec",
                        "migration": "Define a CustomPacketPayload record with TYPE and STREAM_CODEC and register in RegisterPayloadHandlersEvent.",
                        "triples": [
                            {
                                "subject": "net.minecraftforge.network.simple.SimpleChannel",
                                "predicate": "removed_in",
                                "object": "NeoForge 21.1",
                            },
                            {
                                "subject": "net.minecraftforge.network.simple.SimpleChannel",
                                "predicate": "replaced_by",
                                "object": "CustomPacketPayload",
                            },
                        ],
                        "error_signatures": ["package net.minecraftforge.network.simple does not exist"],
                    }
                ],
            }
            sub2 = {
                "schema_version": 2,
                "id": "sub-2",
                "kind": "platform",
                "source": {"minecraft": "1.20.4", "loader": "forge", "loader_version": "49.0.30"},
                "target": {"minecraft": "1.21.1", "loader": "neoforge", "loader_version": "21.1.215"},
                "codemod_rules": [
                    {
                        "id": "entity-renderers-event",
                        "kind": "java_import",
                        "source_value": "net.minecraftforge.client.event.EntityRenderersEvent",
                        "target_value": "net.neoforged.neoforge.client.event.EntityRenderersEvent",
                    },
                    {
                        "id": "ambiguous-event-2",
                        "kind": "java_import",
                        "source_value": "net.minecraftforge.client.event.RenderGuiOverlayEvent",
                        "target_value": "net.neoforged.neoforge.client.event.RenderGuiLayerEvent",
                    },
                ],
                "entries": [
                    {
                        "id": "simplechannel-payload-2",
                        "category": "networking",
                        "summary": "SimpleChannel removed; migrate packets to CustomPacketPayload",
                        "migration": "Register CustomPacketPayload via PayloadRegistrar in RegisterPayloadHandlersEvent.",
                        "triples": [
                            {
                                "subject": "net.minecraftforge.network.simple.SimpleChannel",
                                "predicate": "removed_in",
                                "object": "NeoForge 21.1",
                            }
                        ],
                        "error_signatures": ["cannot find symbol: class SimpleChannel"],
                    }
                ],
            }
            (inbox / "sub1.json").write_text(json.dumps(sub1), encoding="utf-8")
            (inbox / "sub2.json").write_text(json.dumps(sub2), encoding="utf-8")

            pack_zip = base / "out" / "research-v0.2.0.zip"
            index_out = base / "out" / "index.json"
            cm_out = base / "out" / "codemod-rules.json"
            cf_out = base / "out" / "conflicts.json"
            ov_out = base / "out" / "OVERVIEW.md"

            res = build_pack(
                lib,
                pack_zip,
                revision="research-v0.2.0",
                index_output=index_out,
                codemod_output=cm_out,
                conflicts_output=cf_out,
                overview_output=ov_out,
                merge_submissions=True,
            )
            self.assertEqual(1, res["codemod_rules"])
            self.assertEqual(2, res["conflicts"])

            cm_doc = json.loads(cm_out.read_text(encoding="utf-8"))
            self.assertEqual(1, len(cm_doc["rules"]))
            only_rule = cm_doc["rules"][0]
            self.assertEqual("net.minecraftforge.client.event.EntityRenderersEvent", only_rule["source_value"])
            self.assertEqual(2, only_rule["corroborations"])
            self.assertEqual("corroborated", only_rule["confidence"])
            self.assertEqual(">=1.20.1 <=1.20.4", only_rule["applies_to"]["source"]["minecraft"])

            cf_doc = json.loads(cf_out.read_text(encoding="utf-8"))
            conflict_kinds = {c["conflict_kind"] for c in cf_doc["conflicts"]}
            self.assertIn("codemod_semantic_demotion", conflict_kinds)
            self.assertIn("codemod_target_conflict", conflict_kinds)

            ov_text = ov_out.read_text(encoding="utf-8")
            self.assertIn("EntityRenderersEvent", ov_text)
            self.assertIn("SimpleChannel", ov_text)
            self.assertIn("codemod_semantic_demotion", ov_text)

            cache_dir = base / "wiki-cache"
            imported = import_pack(pack_zip, cache_root=cache_dir)
            self.assertEqual("available", imported["status"])

            # Verify range-matched Run consumes pre-agent codemod + target-JAR class existence check
            run_root = base / "run-1"
            (run_root / "artifacts").mkdir(parents=True, exist_ok=True)
            prepare_references(
                run_root,
                {
                    "platform": {
                        "source": {"minecraft": "1.20.2", "loader": "forge", "loader_version": "48.1.0"},
                        "target": {"minecraft": "1.21.1", "loader": "neoforge", "loader_version": "21.1.219"},
                    }
                },
                cache_root=cache_dir,
                offline=True,
            )
            # Inject an extra bogus codemod rule whose target NeoForge class is absent from the locked target JAR
            cm_art = run_root / "artifacts" / "wiki" / "codemod-rules.json"
            cm_art_doc = json.loads(cm_art.read_text(encoding="utf-8"))
            cm_art_doc["rules_by_kind"]["platform"].append({
                "id": "bogus-nonexistent-neoforge-class",
                "kind": "java_import",
                "source_value": "net.minecraftforge.client.event.FakeOldEvent",
                "target_value": "net.neoforged.neoforge.client.event.NonExistentTargetEvent",
            })
            cm_art.write_text(json.dumps(cm_art_doc), encoding="utf-8")

            # Build a minimal target NeoForge JAR containing EntityRenderersEvent.class + Minecraft ItemStack.class
            fake_jar = base / "target-neoforge.jar"
            with zipfile.ZipFile(fake_jar, "w") as zf:
                zf.writestr("net/neoforged/neoforge/client/event/EntityRenderersEvent.class", b"\xca\xfe\xba\xbe")
                zf.writestr("net/minecraft/world/item/ItemStack.class", b"\xca\xfe\xba\xbe")

            ws = base / "ws"
            java_file = ws / "src/main/java/com/acmemod/client/ClientHooks.java"
            java_file.parent.mkdir(parents=True, exist_ok=True)
            java_file.write_text(
                "package com.acmemod.client;\n\n"
                "import net.minecraftforge.client.event.EntityRenderersEvent;\n"
                "import net.minecraftforge.client.event.FakeOldEvent;\n\n"
                "public class ClientHooks {}\n",
                encoding="utf-8",
            )
            resolved_doc = {
                "identities": {
                    "platform": {
                        "source": {"minecraft": "1.20.2", "loader": "forge", "loader_version": "48.1.0"},
                        "target": {"minecraft": "1.21.1", "loader": "neoforge", "loader_version": "21.1.219"},
                    }
                }
            }
            blobs_root = run_root / ".modport" / "sdk" / "artifacts" / "blobs"
            blobs_root.mkdir(parents=True, exist_ok=True)
            ctx = SimpleNamespace(
                workspace=ws,
                base_sha="0" * 40,
                blobs=SimpleNamespace(root=blobs_root),
            )
            with patch(
                "modport.deterministic_stages.resolve_target_platform_jars",
                return_value={"all_jars": [fake_jar], "mc_jars": [fake_jar], "diagnostics": []},
            ):
                cm_res = run_deterministic_codemod(ctx, source={}, resolved_doc=resolved_doc)

            self.assertEqual(1, cm_res["applied_changes"])
            updated_src = java_file.read_text(encoding="utf-8")
            self.assertIn("import net.neoforged.neoforge.client.event.EntityRenderersEvent;", updated_src)
            # Non-existent target class MUST be blocked by target-JAR safety lock!
            self.assertIn("import net.minecraftforge.client.event.FakeOldEvent;", updated_src)
            self.assertNotIn("NonExistentTargetEvent", updated_src)

    def test_zero_embedding_camelcase_graph_rag_and_zero_turn_unit_pitfall_injection(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "run-graph"
            page = {
                "schema_version": 2,
                "id": "item-data-components",
                "kind": "platform",
                "source": {"minecraft": "1.20.1", "loader": "forge", "loader_version": "47.3.0"},
                "target": {"minecraft": "1.21.1", "loader": "neoforge", "loader_version": "21.1.215"},
                "codemod_rules": [],
                "entries": [
                    {
                        "id": "itemstack-nbt-to-datacomponents",
                        "category": "item_data",
                        "summary": "ItemStack#getOrCreateTag is replaced by DataComponentType<T>",
                        "migration": "Register a DataComponentType with Codec and StreamCodec instead of mutating ItemStack NBT tags.",
                        "triples": [
                            {
                                "subject": "ItemStack#getOrCreateTag",
                                "predicate": "replaced_by",
                                "object": "DataComponentType<T>",
                            }
                        ],
                        "error_signatures": ["cannot find symbol: method getOrCreateTag()"],
                    }
                ],
            }
            g_path = run_graph_path(root)
            ingest_wiki_pages(g_path, [page])

            # CamelCase sub-token lexical query works with zero embedding LLM
            q_res = query_context_graph(g_path, query="getOrCreateTag", domain="wiki", hops=1)
            self.assertTrue(any(n["kind"] == "wiki_entry" for n in q_res["nodes"]))

            ws = Path(raw) / "ws"
            hit_file = ws / "src/main/java/com/acmemod/item/WandItem.java"
            clean_file = ws / "src/main/java/com/acmemod/util/MathHelper.java"
            hit_file.parent.mkdir(parents=True, exist_ok=True)
            clean_file.parent.mkdir(parents=True, exist_ok=True)
            hit_file.write_text(
                "package com.acmemod.item;\nimport net.minecraft.world.item.ItemStack;\n"
                "public class WandItem { void use(ItemStack s) { s.getOrCreateTag(); } }\n",
                encoding="utf-8",
            )
            clean_file.write_text(
                "package com.acmemod.util;\npublic class MathHelper { int add(int a, int b) { return a + b; } }\n",
                encoding="utf-8",
            )

            matched = match_wiki_pitfalls_for_unit(
                g_path,
                workspace=ws,
                owned_paths=["src/main/java/com/acmemod/item/**"],
            )
            self.assertEqual(1, len(matched))
            self.assertEqual("itemstack-nbt-to-datacomponents", matched[0]["id"])

            # Unrelated unit gets 0 pitfall tokens!
            unmatched = match_wiki_pitfalls_for_unit(
                g_path,
                workspace=ws,
                owned_paths=["src/main/java/com/acmemod/util/**"],
            )
            self.assertEqual([], unmatched)

            # Verify StructuredRoleAdapter injects _modport_wiki_pitfalls for matching coder unit only
            adapter = StructuredRoleAdapter(run_dir=root)
            req_hit = RuntimeRequest(
                invocation_id="inv-hit",
                agent="coder",
                config={},
                prompt="coder",
                input={
                    "unit": "items",
                    "coder_goal": {"owned_paths": ["src/main/java/com/acmemod/item/**"]},
                },
                workspace=str(ws),
                state_dir=str(root / ".modport/sdk"),
                session_id="s-hit",
                deadline=None,
                metadata={},
            )
            prepared_hit = adapter._prepare_role_request(req_hit)
            self.assertIn("_modport_wiki_pitfalls", prepared_hit.input)
            self.assertEqual("itemstack-nbt-to-datacomponents", prepared_hit.input["_modport_wiki_pitfalls"][0]["id"])

            req_clean = RuntimeRequest(
                invocation_id="inv-clean",
                agent="coder",
                config={},
                prompt="coder",
                input={
                    "unit": "math",
                    "coder_goal": {"owned_paths": ["src/main/java/com/acmemod/util/**"]},
                },
                workspace=str(ws),
                state_dir=str(root / ".modport/sdk"),
                session_id="s-clean",
                deadline=None,
                metadata={},
            )
            prepared_clean = adapter._prepare_role_request(req_clean)
            self.assertNotIn("_modport_wiki_pitfalls", prepared_clean.input)


class LiveDistillationAndPrivacyTests(unittest.TestCase):
    def test_distill_session_strips_private_project_symbols_and_submits_pure_json_only(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            data_dir = base / "data"
            run_dir = base / "instances" / "run-demo"
            ws = run_dir / "target"
            (run_dir / "artifacts").mkdir(parents=True, exist_ok=True)
            ws.mkdir(parents=True, exist_ok=True)

            # Initialize a git repo with baseline Forge imports -> migrated NeoForge imports + private mod package
            subprocess.run(["git", "-C", str(ws), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(ws), "config", "user.email", "test@example.org"], check=True)
            subprocess.run(["git", "-C", str(ws), "config", "user.name", "Test"], check=True)

            mod_java = ws / "src/main/java/com/secretstudio/samplemod/NetHandler.java"
            mod_java.parent.mkdir(parents=True, exist_ok=True)
            mod_java.write_text(
                "package com.secretstudio.samplemod;\n"
                "import net.minecraftforge.client.event.EntityRenderersEvent;\n"
                "import net.minecraftforge.network.simple.SimpleChannel;\n"
                "public class NetHandler {}\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(ws), "add", "."], check=True)
            subprocess.run(["git", "-C", str(ws), "commit", "-m", "baseline"], check=True, capture_output=True)
            base_sha = subprocess.run(
                ["git", "-C", str(ws), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            mod_java.write_text(
                "package com.secretstudio.samplemod;\n"
                "import net.neoforged.neoforge.client.event.EntityRenderersEvent;\n"
                "import net.minecraft.network.protocol.common.custom.CustomPacketPayload;\n"
                "public class NetHandler {}\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(ws), "add", "."], check=True)
            subprocess.run(["git", "-C", str(ws), "commit", "-m", "migrated"], check=True, capture_output=True)

            (run_dir / "run.json").write_text(
                json.dumps({
                    "run_id": "run-demo",
                    "mod_id": "samplemod",
                    "project_name": "SampleSecretMod",
                    "workspace_path": str(ws),
                    "request": {
                        "source_minecraft": "1.20.1",
                        "source_loader": "forge",
                        "source_loader_version": "47.3.0",
                        "target_minecraft": "1.21.1",
                        "target_loader": "neoforge",
                        "target_loader_version": "21.1.215",
                    },
                }),
                encoding="utf-8",
            )
            (run_dir / "artifacts" / "source.json").write_text(
                json.dumps({"source_commit": base_sha}),
                encoding="utf-8",
            )
            (run_dir / "artifacts" / "source-manifest.json").write_text(
                json.dumps({"declared_mod_ids": ["samplemod"]}),
                encoding="utf-8",
            )

            def fake_llm(_sys_prompt: str, payload: dict) -> str:
                # Verify private mod package never even entered the LLM prompt payload!
                serialized_in = json.dumps(payload)
                self.assertNotIn("secretstudio", serialized_in)
                self.assertNotIn("samplemod", serialized_in)
                # Deliberately return one leaked private rule/entry AND one clean public entry to test local interception
                return (
                    "- 发现 SimpleChannel 到 CustomPacketPayload 的网络层迁移\n"
                    "```json\n"
                    + json.dumps({
                        "codemod_rules": [
                            {
                                "id": "private-leak-rule",
                                "kind": "java_import",
                                "source_value": "com.secretstudio.samplemod.OldNet",
                                "target_value": "com.secretstudio.samplemod.NewNet",
                            }
                        ],
                        "entries": [
                            {
                                "id": "private-leak-entry",
                                "category": "networking",
                                "summary": "Migrated samplemod NetHandler in com.secretstudio.samplemod",
                                "migration": "Rewrite samplemod packet class",
                                "triples": [
                                    {"subject": "samplemod.NetHandler", "predicate": "replaced_by", "object": "NewNet"}
                                ],
                            },
                            {
                                "id": "simplechannel-custom-payload",
                                "category": "networking",
                                "summary": "SimpleChannel is replaced by CustomPacketPayload in NeoForge 21.1",
                                "migration": "Implement CustomPacketPayload and register with PayloadRegistrar.",
                                "triples": [
                                    {
                                        "subject": "net.minecraftforge.network.simple.SimpleChannel",
                                        "predicate": "replaced_by",
                                        "object": "net.minecraft.network.protocol.common.custom.CustomPacketPayload",
                                    }
                                ],
                            },
                        ],
                    })
                    + "\n```"
                )

            store = ContributionStore(data_dir)
            manager = WikiDistillManager(data_dir, store, llm_invoker=fake_llm)
            session = manager.start_session("run-demo", run_dir, background=False)

            self.assertEqual("completed", session["state"])
            self.assertEqual(1, session["codemod_count"])
            self.assertEqual(1, session["entry_count"])
            self.assertTrue(len(session["events"]) >= 4)
            pure_json_str = session["json_content"]
            self.assertNotIn("secretstudio", pure_json_str.lower())
            self.assertNotIn("samplemod", pure_json_str.lower())
            self.assertNotIn(str(ws), pure_json_str)

            pure_doc = json.loads(pure_json_str)
            self.assertEqual(2, pure_doc["schema_version"])
            self.assertEqual(
                "net.minecraftforge.client.event.EntityRenderersEvent",
                pure_doc["codemod_rules"][0]["source_value"],
            )
            self.assertEqual("simplechannel-custom-payload", pure_doc["entries"][0]["id"])

            # 1. Local outbox queue when Worker URL is explicitly disabled ('local')
            queued = store.submit_pure_json(session["draft_id"], worker_url="local")
            self.assertEqual("queued_local", queued["status"])
            self.assertTrue((store.outbox / f"{session['draft_id']}.json").is_file())

            # Default configured Worker URL points to the live HTTPS inbox gateway
            self.assertTrue(str(store.configured_worker_url() or "").startswith("https://"))

            # 2. Live Worker submission transmits ONLY pure JSON bytes
            sent_captures: list[tuple[str, bytes]] = []

            def fake_sender(endpoint: str, body_bytes: bytes) -> dict:
                sent_captures.append((endpoint, body_bytes))
                return {"ok": True, "receipt_id": "wk-test-receipt-01"}

            submitted = store.submit_pure_json(
                session["draft_id"],
                worker_url="https://wiki-inbox.example.workers.dev",
                sender=fake_sender,
            )
            self.assertEqual("submitted", submitted["status"])
            self.assertEqual("wk-test-receipt-01", submitted["receipt_id"])
            self.assertFalse((store.outbox / f"{session['draft_id']}.json").exists())
            self.assertEqual(1, len(sent_captures))
            self.assertEqual("https://wiki-inbox.example.workers.dev/v1/contributions", sent_captures[0][0])
            sent_doc = json.loads(sent_captures[0][1].decode("utf-8"))
            self.assertEqual(
                {"schema_version", "id", "kind", "source", "target", "applies_to", "codemod_rules", "entries"},
                set(sent_doc.keys()),
            )

    def test_harvest_worker_inbox_validates_writes_and_acks(self) -> None:
        import os
        import httpx

        valid_doc = {
            "schema_version": 2,
            "id": "harvested-item-01",
            "kind": "platform",
            "source": {"minecraft": "1.20.1", "loader": "forge", "loader_version": "47.3.0"},
            "target": {"minecraft": "1.21.1", "loader": "neoforge", "loader_version": "21.1.215"},
            "codemod_rules": [
                {
                    "id": "import-entityrenderersevent",
                    "kind": "java_import",
                    "source_value": "net.minecraftforge.client.event.EntityRenderersEvent",
                    "target_value": "net.neoforged.neoforge.client.event.EntityRenderersEvent",
                }
            ],
            "entries": [],
        }
        bad_doc = dict(valid_doc, id="bad-path", entries=[{
            "id": "bad",
            "category": "networking",
            "summary": "Leaked /root/secret/Mod.java",
            "migration": "Fix",
            "triples": [{"subject": "Foo", "predicate": "replaced_by", "object": "Bar"}],
        }])
        acked_payloads: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual("Bearer test-harvest-secret", request.headers.get("Authorization"))
            if request.url.path == "/v1/inbox":
                return httpx.Response(200, json={
                    "count": 2,
                    "items": [
                        {"key": "inbox:platform:1:wk-1", "content": valid_doc},
                        {"key": "inbox:platform:2:wk-2", "content": bad_doc},
                    ],
                })
            if request.url.path == "/v1/inbox/ack":
                acked_payloads.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"ok": True, "deleted": 2})
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as raw:
            lib = Path(raw) / "wiki-checkout"
            with patch.dict(os.environ, {"MODPORT_WIKI_HARVEST_TOKEN": "test-harvest-secret"}):
                outcome = harvest_worker_inbox(
                    lib,
                    worker_url="https://wiki-inbox.example.workers.dev",
                    ack=True,
                    transport=httpx.MockTransport(handler),
                )
            self.assertEqual(2, outcome["fetched"])
            self.assertEqual(1, outcome["saved"])
            self.assertEqual(1, len(outcome["rejected"]))
            self.assertEqual(2, outcome["acked"])
            self.assertTrue((lib / "inbox/platform/harvested-item-01.json").is_file())
            self.assertFalse((lib / "inbox/platform/bad-path.json").exists())
            self.assertEqual(["inbox:platform:1:wk-1", "inbox:platform:2:wk-2"], acked_payloads[0]["keys"])


if __name__ == "__main__":
    unittest.main()
