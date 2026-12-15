"""SDK 0.9.0 native workflows, SDK compat, and kernel runtime tests."""
from __future__ import annotations

# --- Source: test_sdk09_workflows.py ---
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import json

from pathlib import Path

from tempfile import TemporaryDirectory

import threading

import time

from typing import Any

import unittest

from unittest.mock import patch

from dispatcher_sdk import Decision, StepContext, testrun_workflow

from modport.agent_runtime import build_agent_app
from modport.continuation import continue_from_planner
from modport.desktop_state import read_sdk_token_budget_readonly
from modport.model_policy import load_model_config, update_model_config
from modport.models import Budget, MigrationRequest
from modport.operations import MigrationOperations
from modport.sdk_workflows import (
    modport_migration_workflow,
    open_modport_workflow_engine,
    role_coder,
)
from tests.support.stage_fakes import registry, write_fixture_declared_artifacts

class SDK09WorkflowIntegrationTests(unittest.TestCase):
    def test_testrun_workflow_covers_migration_compile_package_and_artifact_verification(self):
        seeds = {
            "plan_lock": {
                "development_base": "a" * 40,
                "tasks": [
                    {"id": "blocks", "dependencies": [], "owned_paths": ["src/blocks/**"]},
                    {"id": "items", "dependencies": ["blocks"], "owned_paths": ["src/items/**"]},
                ],
                "unit_ids": ["blocks", "items"],
            },
        }
        full_res = testrun_workflow(
            modport_migration_workflow,
            {"mod_id": "demo", "validation_scope": "full"},
            seed_fixtures=seeds,
            mock_steps=True,
            exercise_rework=True,
        )
        self.assertTrue(full_res.ok, full_res.errors)
        self.assertEqual("succeeded", full_res.to_dict()["status"])
        self.assertGreaterEqual(full_res.rework_count, 1)
        full_roles = {node.role for node in full_res.nodes}
        for expected_role in ("architect", "coder", "target_integrate_build", "target_verify", "code_review", "delivery"):
            self.assertIn(expected_role, full_roles)

        cp_res = testrun_workflow(
            modport_migration_workflow,
            {"mod_id": "demo", "validation_scope": "compile_package"},
            seed_fixtures={"plan_lock": {"development_base": "a" * 40, "tasks": [{"id": "blocks", "dependencies": [], "owned_paths": ["src/**"]}], "unit_ids": ["blocks"]}},
            mock_steps=True,
            exercise_rework=True,
        )
        self.assertTrue(cp_res.ok, cp_res.errors)
        cp_roles = {node.role for node in cp_res.nodes}
        self.assertIn("target_verify", cp_roles)
        self.assertIn("delivery", cp_roles)
        self.assertNotIn("final_cleanup", cp_roles)

        art_direct = testrun_workflow(
            modport_migration_workflow,
            {"mod_id": "demo", "workflow_mode": "artifact_verification"},
            mock_steps=True,
            exercise_rework=True,
        )
        self.assertTrue(art_direct.ok, art_direct.errors)
        art_roles = {node.role for node in art_direct.nodes}
        self.assertIn("target_verify", art_roles)
        self.assertIn("artifact_test_report", art_roles)

        skill_direct = testrun_workflow(
            modport_migration_workflow,
            {"mod_id": "demo", "workflow_mode": "skill_generation"},
            mock_steps=True,
            exercise_rework=True,
        )
        self.assertTrue(skill_direct.ok, skill_direct.errors)
        skill_roles = {node.role for node in skill_direct.nodes}
        self.assertIn("skill_diff", skill_roles)
        self.assertIn("skill_publish", skill_roles)

    def test_live_workflow_engine_converge_selective_rework(self):
        coder_counts: dict[str, int] = {"blocks": 0, "items": 0}
        feedback_seen: list[Any] = []
        review_round = {"count": 0}

        def handle_impl(ctx: StepContext, **_kw):
            tasks = [
                {"id": "blocks", "dependencies": [], "owned_paths": ["src/blocks/**"]},
                {"id": "items", "dependencies": [], "owned_paths": ["src/items/**"]},
            ]
            write_fixture_declared_artifacts(ctx)
            out_p = ctx.workspace / ".modport/out/implementation-manifest.json"
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
            return {"development_base": ctx.base_sha or ("a" * 40), "tasks": tasks, "unit_ids": ["blocks", "items"]}

        def handle_coder(ctx: StepContext, *, unit: str, **_kw):
            coder_counts[unit] = coder_counts.get(unit, 0) + 1
            feedback_seen.append((unit, ctx.rework_feedback))
            write_fixture_declared_artifacts(ctx)
            rel = f"src/{unit}/Unit.java"
            p = ctx.workspace / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"class Unit {{ int v = {coder_counts[unit]}; }}\n", encoding="utf-8")
            ctx.bind_session(ctx.session_id or f"sess:{unit}")
            return {"unit": unit, "status": "completed", "touched_files": [rel]}

        def handle_review(ctx: StepContext, **_kwargs):
            ctx.bind_session(ctx.session_id or "sess:review")
            review_round["count"] += 1
            if review_round["count"] == 1:
                return Decision.rework(
                    role_coder["blocks"],
                    instructions="Fix block registry entry",
                    reason="missing_block_id",
                )
            return Decision.ok("all units approved")

        with TemporaryDirectory() as tmp:
            run_dir = (Path(tmp) / "run").resolve()
            handlers = registry(overrides={"plan_lock": handle_impl, "coder": handle_coder, "code_review": handle_review})
            ops = MigrationOperations(handlers=handlers, isolation_mode="thread")
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.21", "26.1",
                source_revision="a" * 40, validation_scope="compile_package",
                budget=Budget(max_seconds=600),
            )
            done = ops.run(req, run_dir=run_dir, run_id="sdk09-dev-converge")
            self.assertEqual("succeeded", done.status)
            self.assertGreaterEqual(review_round["count"], 2)
            self.assertEqual(2, coder_counts["blocks"])
            self.assertEqual(1, coder_counts["items"])
            self.assertIn("Fix block registry entry", str(feedback_seen[-1][1]))

    def test_production_migration_operations_end_to_end_parallel_dag_rework_and_supervision(self):
        coder_attempts: dict[str, int] = {"core": 0, "blocks": 0}
        review_calls = {"count": 0}
        build_calls = {"count": 0}

        def handle_impl(ctx: StepContext, **_kw):
            tasks = [
                {"id": "core", "objective": "Port core", "dependencies": [], "owned_paths": ["src/core/**"]},
                {"id": "blocks", "objective": "Port blocks", "dependencies": ["core"], "owned_paths": ["src/blocks/**"]},
            ]
            write_fixture_declared_artifacts(ctx)
            out_p = ctx.workspace / ".modport/out/implementation-manifest.json"
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
            return {"development_base": ctx.base_sha or ("a" * 40), "tasks": tasks, "unit_ids": ["core", "blocks"]}

        def handle_coder(ctx: StepContext, *, unit: str, **_kw):
            coder_attempts[unit] = coder_attempts.get(unit, 0) + 1
            write_fixture_declared_artifacts(ctx)
            rel = f"src/{unit}/Ported.java"
            target = ctx.workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"class Ported {{ int rev = {coder_attempts[unit]}; }}\n", encoding="utf-8")
            ctx.bind_session(ctx.session_id or f"sess:{unit}")
            return {"unit": unit, "status": "completed", "touched_files": [rel]}

        def handle_build(ctx: StepContext, **_kw):
            build_calls["count"] += 1
            if build_calls["count"] == 1:
                raise RuntimeError("transient compile failure")
            write_fixture_declared_artifacts(ctx)
            return {
                "status": "passed",
                "needs_integration_fix": False,
                "merged_head_sha": ctx.base_sha or ("a" * 40),
                "jar_count": 1,
                "primary_jar_rel": "build/libs/demo.jar",
                "alignment_status": "passed",
            }

        def handle_sup(incident_ctx: Any, *_a: Any, **_kw: Any):
            if isinstance(incident_ctx, dict) and incident_ctx.get("kind") == "periodic":
                return Decision.ok("periodic ok")
            return Decision.retry("retry transient build")

        def handle_review(ctx: StepContext, **_kw):
            ctx.bind_session(ctx.session_id or "sess:code_review")
            review_calls["count"] += 1
            if review_calls["count"] == 1:
                return Decision.rework(role_coder["blocks"], instructions="fix block")
            return Decision.ok("verified")

        handlers = registry(
            overrides={
                "plan_lock": handle_impl,
                "coder": handle_coder,
                "target_integrate_build": handle_build,
                "supervisor": handle_sup,
                "code_review": handle_review,
            }
        )

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "e2e-run").resolve()
            ops = MigrationOperations(handlers=handlers, isolation_mode="thread")
            req = MigrationRequest(
                "demo",
                "https://example.invalid/demo.git",
                "1.21",
                "26.1",
                source_loader="neoforge",
                source_loader_version="21.0.113-beta",
                source_java="21",
                source_revision="a" * 40,
                validation_scope="compile_package",
                budget=Budget(max_seconds=600),
            )
            finished = ops.run(req, run_dir=root, run_id="e2e-native-1")
            self.assertEqual("succeeded", finished.status)
            self.assertEqual("unverified", finished.snapshot["application_state"]["acceptance_status"])
            self.assertEqual(1, coder_attempts["core"])
            self.assertEqual(2, coder_attempts["blocks"])
            self.assertGreaterEqual(build_calls["count"], 2)
            st = ops.status(root, "e2e-native-1", detail=True)
            self.assertEqual("succeeded", st.status)
            self.assertIn("coder.core", st.snapshot["tasks"])
            self.assertIn("coder.blocks", st.snapshot["tasks"])

            # Verify reopen + continue_from_planner lifecycle on a second Run
            root2 = (Path(tmp) / "reopen-run").resolve()
            sub2 = ops.submit(req, run_dir=root2, run_id="e2e-reopen-2")
            engine = open_modport_workflow_engine(root2, enable_dbos=False)
            try:
                engine.store.update_run_status("e2e-reopen-2", "failed", error={"message": "simulated failure"})
            finally:
                engine.close()
            reopened = ops.reopen(root2, "e2e-reopen-2", reason="operator retry")
            self.assertEqual("running", reopened.status)
            self.assertEqual(2, reopened.snapshot["generation"])
            engine = open_modport_workflow_engine(root2, enable_dbos=False)
            try:
                engine.store.update_run_status("e2e-reopen-2", "failed", error={"message": "simulated failure 2"})
            finally:
                engine.close()
            new_models = update_model_config(load_model_config(), "coder", "bailian/mock-next", "medium")
            cont = continue_from_planner(
                ops, root2, "e2e-reopen-2", next_run_id="e2e-reopen-2", reason="swap model", model_policy=new_models
            )
            self.assertEqual(sub2.snapshot["input"]["deadline_epoch"], cont.snapshot["input"]["deadline_epoch"])
            done2 = ops.resume(root2, "e2e-reopen-2")
            self.assertEqual("succeeded", done2.status)

    def test_live_agent_app_bash_harness_modport_model_client_and_custom_tools_over_sse(self):
        requests_seen: list[dict[str, object]] = []

        class _MockToolSSEHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length else b"{}"
                body = json.loads(raw.decode("utf-8"))
                requests_seen.append(body)
                msgs = body.get("messages") or []
                has_tool_reply = any(m.get("role") == "tool" for m in msgs if isinstance(m, dict))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                if not has_tool_reply:
                    chunks = [
                        {
                            "id": "chatcmpl-t1",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": "mock-model",
                            "choices": [{
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_write_1",
                                            "type": "function",
                                            "function": {
                                                "name": "write",
                                                "arguments": json.dumps({
                                                    "path": "PortedBlock.java",
                                                    "content": "public class PortedBlock {}\n",
                                                }),
                                            },
                                        },
                                        {
                                            "index": 1,
                                            "id": "call_read_2",
                                            "type": "function",
                                            "function": {
                                                "name": "read",
                                                "arguments": json.dumps({"path": ".modport/in/spec.txt"}),
                                            },
                                        },
                                    ],
                                },
                                "finish_reason": None,
                            }],
                        },
                        {
                            "id": "chatcmpl-t1",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": "mock-model",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                        },
                    ]
                else:
                    chunks = [
                        {
                            "id": "chatcmpl-t2",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": "mock-model",
                            "choices": [{
                                "index": 0,
                                "delta": {"role": "assistant", "content": "PORT_DONE"},
                                "finish_reason": None,
                            }],
                        },
                        {
                            "id": "chatcmpl-t2",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": "mock-model",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 30, "completion_tokens": 8, "total_tokens": 38},
                        },
                    ]
                for chunk in chunks:
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        server = ThreadingHTTPServer(("127.0.0.1", 0), _MockToolSSEHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run").resolve()
            ops = MigrationOperations(handlers=registry(), isolation_mode="thread")
            ops.submit(
                MigrationRequest(
                    "demo", "https://example.invalid/demo.git", "1.20.1", "26.1",
                    source_revision="a" * 40, budget=Budget(max_seconds=600, max_tokens=10_000),
                ),
                run_dir=root,
                run_id="sdk09-sse-run",
            )
            ws = root / "workspaces/sse-1"
            (ws / ".modport/in").mkdir(parents=True, exist_ok=True)
            (ws / ".modport/in/spec.txt").write_text("MODPORT_SPEC_V1\n", encoding="utf-8")
            (ws / ".modport/goal-reports").mkdir(parents=True, exist_ok=True)
            (ws / ".modport/goal-reports/report.json").write_text(
                json.dumps({"unit": "core", "status": "completed", "touched_files": ["PortedBlock.java"]}),
                encoding="utf-8",
            )

            providers = {
                "bailian": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "MockBailian",
                    "options": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "mock-key"},
                    "models": {"mock-model": {"name": "mock-model", "limit": {"context": 272000, "output": 32000}}},
                }
            }
            policy = {"default": {"model": "bailian/mock-model", "reasoning_effort": "none"}, "roles": {}, "stages": {}}
            with patch("modport.opencode_provider.managed_provider_config", return_value=providers):
                app = build_agent_app(root, model_policy=policy)
                try:
                    call = app.invoke(
                        "coder",
                        {"instruction": "Write PortedBlock.java and read .modport/in/spec.txt", "unit": "core"},
                        request_id="req-sse-tools-1",
                        session_key="coder-sse-1",
                        workspace=ws,
                        root_run_id="sdk09-sse-run",
                        timeout=25.0,
                    )
                    res_val = call.wait(timeout=25.0)
                finally:
                    app.close()
            self.assertEqual("completed", res_val["status"])
            self.assertEqual("public class PortedBlock {}\n", (ws / "PortedBlock.java").read_text(encoding="utf-8"))
            self.assertEqual(2, len(requests_seen))
            turn1_tool_names = [t["function"]["name"] for t in requests_seen[0].get("tools") or []]
            self.assertIn("write", turn1_tool_names)
            self.assertIn("edit", turn1_tool_names)
            self.assertIn("grep", turn1_tool_names)
            self.assertIn("glob", turn1_tool_names)
            self.assertIn("build", turn1_tool_names)
            self.assertNotIn("read_run_artifact", turn1_tool_names)
            self.assertNotIn("agent_call", turn1_tool_names)
            turn2_tools = [m["content"] for m in requests_seen[1].get("messages") or [] if m.get("role") == "tool"]
            self.assertTrue(any("MODPORT_SPEC_V1" in msg for msg in turn2_tools))
            budget = read_sdk_token_budget_readonly(root, "sdk09-sse-run")
            self.assertEqual(68, budget["used_tokens"])
            self.assertTrue(budget["usage_complete"])

    def test_openai_sse_cache_and_reasoning_breakdown_projected_to_budget_and_web(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from modport.desktop_state import read_sdk_token_breakdown_by_role_readonly
        from modport.web_data import ProgressStore

        class _DetailedUsageSSEHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunks = [
                    {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "All set."}, "finish_reason": "stop"}]},
                    {
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 1000,
                            "completion_tokens": 200,
                            "total_tokens": 1200,
                            "prompt_tokens_details": {
                                "cached_tokens": 750,
                                "cache_write_tokens": 50,
                                "cached_creation_tokens": 0,
                            },
                            "completion_tokens_details": {"reasoning_tokens": 150},
                        },
                    },
                ]
                for ch in chunks:
                    self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        server = ThreadingHTTPServer(("127.0.0.1", 0), _DetailedUsageSSEHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        with tempfile.TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run").resolve()
            ops = MigrationOperations(handlers=registry(), isolation_mode="thread")
            ops.submit(
                MigrationRequest(
                    "demo", "https://example.invalid/demo.git", "1.20.1", "26.1",
                    source_revision="a" * 40, budget=Budget(max_seconds=600, max_tokens=10_000),
                ),
                run_dir=root,
                run_id="sdk09-usage-breakdown",
            )
            ws = root / "workspaces/usage-1"
            (ws / ".modport/goal-reports").mkdir(parents=True, exist_ok=True)
            (ws / ".modport/goal-reports/report.json").write_text(
                json.dumps({"unit": "core", "status": "completed", "touched_files": []}),
                encoding="utf-8",
            )
            providers = {
                "openai": {
                    "name": "MockOpenAI",
                    "options": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "mock-key"},
                    "models": {"mock-model": {"name": "mock-model", "limit": {"context": 272000, "output": 32000}}},
                }
            }
            policy = {"default": {"model": "openai/mock-model", "reasoning_effort": "high"}, "roles": {}, "stages": {}}
            with patch("modport.opencode_provider.managed_provider_config", return_value=providers):
                app = build_agent_app(root, model_policy=policy)
                try:
                    call = app.invoke(
                        "coder",
                        {"instruction": "Verify usage breakdown", "unit": "core"},
                        request_id="wf:sdk09-usage-breakdown:root/coder[core]:e0:v1:a1",
                        session_key="coder-usage-1",
                        workspace=ws,
                        root_run_id="sdk09-usage-breakdown",
                        timeout=25.0,
                    )
                    call.wait(timeout=25.0)
                finally:
                    app.close()

            budget = read_sdk_token_budget_readonly(root, "sdk09-usage-breakdown")
            self.assertEqual(1200, budget["used_tokens"])
            self.assertTrue(budget["usage_complete"])
            bd = budget["token_breakdown"]
            self.assertTrue(bd["breakdown_complete"])
            self.assertEqual(200, bd["input_tokens"])
            self.assertEqual(50, bd["cache_creation_input_tokens"])
            self.assertEqual(750, bd["cache_read_input_tokens"])
            self.assertEqual(1000, bd["total_input_tokens"])
            self.assertEqual(200, bd["output_tokens"])
            self.assertEqual(150, bd["reasoning_tokens"])
            self.assertEqual(50, bd["visible_output_tokens"])
            self.assertAlmostEqual(0.75, bd["cache_hit_ratio"], places=6)
            self.assertAlmostEqual(0.75, bd["reasoning_ratio"], places=6)

            by_role = read_sdk_token_breakdown_by_role_readonly(root, "sdk09-usage-breakdown")
            self.assertEqual(1, len(by_role))
            self.assertEqual("coder[core]", by_role[0]["role"])
            self.assertEqual(750, by_role[0]["cache_read_input_tokens"])
            self.assertEqual(150, by_role[0]["reasoning_tokens"])

            store = ProgressStore(Path(tmp))
            runs = store.list_runs()
            self.assertEqual(1, len(runs))
            tu = runs[0]["token_usage"]
            self.assertEqual(1200, tu["used_tokens"])
            self.assertEqual(750, tu["token_breakdown"]["cache_read_input_tokens"])
            self.assertEqual(150, tu["token_breakdown"]["reasoning_tokens"])
            self.assertEqual("coder[core]", tu["by_role"][0]["role"])

    def test_prefixed_modport_sandbox_tool_and_code_review_over_sse(self):
        requests_seen: list[dict[str, object]] = []

        class _MockPrefixedSSEHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length else b"{}"
                body = json.loads(raw.decode("utf-8"))
                requests_seen.append(body)
                msgs = body.get("messages") or []
                has_tool_reply = any(m.get("role") == "tool" for m in msgs if isinstance(m, dict))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                if not has_tool_reply:
                    chunks = [
                        {
                            "id": "chatcmpl-p1",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": "mock-model",
                            "choices": [{
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_pref_read",
                                            "type": "function",
                                            "function": {
                                                "name": "read",
                                                "arguments": json.dumps({"path": ".modport/in/spec.txt"}),
                                            },
                                        },
                                    ],
                                },
                                "finish_reason": None,
                            }],
                        },
                        {
                            "id": "chatcmpl-p1",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": "mock-model",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                            "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                        },
                    ]
                else:
                    chunks = [
                        {
                            "id": "chatcmpl-p2",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": "mock-model",
                            "choices": [{
                                "index": 0,
                                "delta": {"role": "assistant", "content": '{"action": "ok", "reason": "PREFIXED_OK"}'},
                                "finish_reason": None,
                            }],
                        },
                        {
                            "id": "chatcmpl-p2",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": "mock-model",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 16, "completion_tokens": 4, "total_tokens": 20},
                        },
                    ]
                for chunk in chunks:
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        server = ThreadingHTTPServer(("127.0.0.1", 0), _MockPrefixedSSEHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run").resolve()
            ops = MigrationOperations(handlers=registry(), isolation_mode="thread")
            ops.submit(
                MigrationRequest(
                    "demo", "https://example.invalid/demo.git", "1.20.1", "26.1",
                    source_revision="a" * 40, budget=Budget(max_seconds=600, max_tokens=10_000),
                ),
                run_dir=root,
                run_id="sdk09-prefixed-run",
            )
            ws = root / "workspaces/sse-2"
            (ws / ".modport/in").mkdir(parents=True, exist_ok=True)
            (ws / ".modport/in/spec.txt").write_text("PREFIXED_SPEC_CONTENT\n", encoding="utf-8")

            providers = {
                "bailian": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "MockBailian",
                    "options": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "mock-key"},
                    "models": {"mock-model": {"name": "mock-model", "limit": {"context": 272000, "output": 32000}}},
                }
            }
            policy = {"default": {"model": "bailian/mock-model", "reasoning_effort": "none"}, "roles": {}, "stages": {}}
            with patch("modport.opencode_provider.managed_provider_config", return_value=providers):
                app = build_agent_app(root, model_policy=policy)
                try:
                    self.assertIn("archive", app._custom_tools)
                    self.assertIn("graph", app._custom_tools)
                    self.assertNotIn("read_run_artifact", app._custom_tools)
                    call = app.invoke(
                        "code_review",
                        {"instruction": "Read .modport/in/spec.txt via read"},
                        request_id="req-prefixed-1",
                        session_key="cr-prefixed-1",
                        workspace=ws,
                        root_run_id="sdk09-prefixed-run",
                        timeout=25.0,
                    )
                    res_val = call.wait(timeout=25.0)
                finally:
                    app.close()
            dec = Decision.coerce(res_val)
            self.assertEqual("ok", dec.action)
            turn2_tools = [m["content"] for m in requests_seen[1].get("messages") or [] if m.get("role") == "tool"]
            self.assertTrue(any("PREFIXED_SPEC_CONTENT" in msg for msg in turn2_tools))


# --- Source: test_sdk_compat.py ---
from copy import deepcopy

from pathlib import Path

import sqlite3

import tempfile

import unittest

from unittest.mock import patch

import dispatcher_sdk

from dispatcher_sdk.core.db import DatabaseManager

from modport.sdk_compat import (
    SDK_VERSION,
    SINGLE_DB_SCHEMA_VERSION,
    SDKCompatibilityError,
    inspect_runtime,
    inspect_storage,
    open_sdk_state_readonly,
    require_compatible_storage,
    sdk_release,
    sdk_state_db_path,
)

class SDKCompatibilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "run"

    def test_real_source_release(self):
        self.assertEqual(sdk_release(), SDK_VERSION)
        self.assertEqual(SDK_VERSION, "0.9.0.dev2")

    def test_wrong_versions_are_rejected(self):
        for bad_ver in ("0.5.1", "0.8.2", None):
            with self.subTest(version=bad_ver):
                with patch.object(dispatcher_sdk, "__version__", bad_ver):
                    with self.assertRaises(SDKCompatibilityError) as failure:
                        sdk_release()
                    self.assertIn(f"requires dispatcher-sdk {SDK_VERSION}", str(failure.exception))

    def test_missing_store_is_reported_and_not_created(self):
        report = require_compatible_storage(self.root)
        self.assertFalse(self.root.exists())
        self.assertEqual([item["name"] for item in report["storages"]], ["state"])
        self.assertEqual([item["status"] for item in report["storages"]], ["missing"])

    def _create_store(self):
        state_dir = self.root / ".modport" / "sdk"
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        state_dir.chmod(0o700)
        db = DatabaseManager(state_dir, enable_dbos=False)
        db.close()

    def test_current_store_passes_and_bytes_are_preserved(self):
        self._create_store()
        db_path = sdk_state_db_path(self.root)
        before = db_path.read_bytes()
        report = require_compatible_storage(self.root, {})
        self.assertEqual("recognized", report["storages"][0]["status"])
        self.assertEqual(SINGLE_DB_SCHEMA_VERSION, report["storages"][0]["schema_version"])
        self.assertTrue(inspect_storage(self.root)["compatible"])
        self.assertEqual(before, db_path.read_bytes())

    def test_open_sdk_state_readonly_rejects_writes(self):
        self._create_store()
        conn = open_sdk_state_readonly(sdk_state_db_path(self.root))
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("CREATE TABLE bad (x TEXT)")
        finally:
            conn.close()

    def test_damaged_storage_rejected_without_changes(self):
        db_path = sdk_state_db_path(self.root)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db_path.write_bytes(b"not sqlite")
        with self.assertRaisesRegex(SDKCompatibilityError, "single-DB storage"):
            require_compatible_storage(self.root)
        self.assertEqual(db_path.read_bytes(), b"not sqlite")

    def test_legacy_split_store_is_rejected(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "kernel.sqlite3").write_bytes(b"")
        with self.assertRaisesRegex(SDKCompatibilityError, "legacy split-store"):
            require_compatible_storage(self.root)

    def test_unknown_inspection_status_is_rejected(self):
        self._create_store()
        report = inspect_runtime(self.root, {})
        bad = deepcopy(report)
        bad["storages"][0].update({"status": "unsupported", "reason": "schema_mismatch"})
        with patch("modport.sdk_compat.inspect_runtime", return_value=bad):
            with self.assertRaises(SDKCompatibilityError):
                require_compatible_storage(self.root, {})


# --- Source: test_kernel_runtime.py ---
from pathlib import Path
import tempfile
import time
import unittest

from modport.evidence import WorkspaceLockTimeout, workspace_lock
from modport.workspace import is_project_workspace, project_path, project_relative

class OperationLockTests(unittest.TestCase):
    def test_workspace_lock_wait_is_bounded_and_reports_occupancy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            observations = []
            with workspace_lock(root):
                started = time.monotonic()
                with self.assertRaisesRegex(WorkspaceLockTimeout, "workspace_wait_timeout"):
                    with workspace_lock(root, timeout_seconds=0.08, poll_seconds=0.01,
                                        on_wait=observations.append):
                        self.fail("occupied lock must not admit the worker")
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertTrue(observations)
            self.assertEqual("workspace_lock_busy", observations[0]["reason"])

    def test_ephemeral_sdk_workspaces_are_contained_and_escape_paths_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "run"
            root.mkdir()
            ws1 = root / ".modport/sdk/.sdk/workspaces/coder-a/workspace"
            ws2 = root / "workspaces/source-probes/candidate-1"
            ws1.mkdir(parents=True)
            ws2.mkdir(parents=True)
            self.assertTrue(is_project_workspace(root, ws1))
            self.assertTrue(is_project_workspace(root, ws2))
            self.assertFalse(is_project_workspace(root, root))
            self.assertFalse(is_project_workspace(root, Path(temporary) / "outside"))
            self.assertEqual(Path("workspaces/source-probes/candidate-1"), project_relative(root, ws2))
            for bad in ("../outside", "/tmp/outside"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    project_path(root, bad)

if __name__ == '__main__':
    unittest.main()
