"""Declarative AgentApp runtime, session continuity, model policy CLI, and context compaction tests."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dispatcher_sdk import Decision, StepContext
from dispatcher_sdk.agents import RuntimeCapabilities, RuntimeResult
from dispatcher_sdk.agents._context import estimate_messages_tokens
from dispatcher_sdk.agents._runtime_support import AgentExecutionError
from dispatcher_sdk.agents.model_client import ModelTurnResponse, ToolCallRequest
from dispatcher_sdk.core.errors import AdapterError
import modport
from modport import Budget, MigrationOperations, MigrationRequest
from modport.agent_runtime import (
    MODPORT_AGENT_SPEC,
    StructuredRoleAdapter,
    build_agent_app,
    build_custom_tools,
    build_spec_with_model_policy,
)
from modport.build_environment import _sandboxed_build_command
from modport.cli import main
from modport.desktop_model_settings import ModelSettingsStore
from modport.desktop_state import read_sdk_token_budget_readonly
from modport.model_policy import ROLE_STAGES, load_model_config, resolve_context_policy, resolve_model
from modport.opencode_provider import (
    DEFAULT_BAILIAN_BASE_URL,
    ModPortModelClient,
    is_non_transient_provider_failure,
    managed_provider_config,
    provider_failure_kind,
    resolve_model_id,
)
from modport.prompts import READONLY_ROLES
from modport.sdk_compat import inspect_storage
from modport.sdk_workflows import open_modport_workflow_engine, role_coder
from modport.working_goal import PUBLIC_TOOL_NAME
from tests.support.stage_fakes import registry, write_fixture_declared_artifacts


class _FakeSessionAdapter:
    """Deterministic local adapter supporting session binding and stopped-session resume."""

    host_tools_revision = "fake-tools-v2"

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            runtime_name="bash",
            supports_sessions=True,
            needs_process_guard=False,
            supports_shell=False,
            supports_tools=False,
        )

    def allows_workspace_mcp(self, _names) -> bool:
        return True

    def execute(self, request, host_port) -> RuntimeResult:
        resumed = getattr(request, "session_id", None)
        session_id = resumed or f"ses:{request.agent}:{request.invocation_id}"
        host_port.bind_session(session_id)
        host_port.charge_turn()
        ws = Path(request.workspace)
        self.calls.append({
            "role": request.agent,
            "invocation_id": request.invocation_id,
            "resumed_session_id": resumed,
            "workspace": ws,
            "input": dict(request.input or {}) if isinstance(request.input, dict) else request.input,
        })
        if request.agent == "code_review":
            return RuntimeResult(Decision.ok("approved").to_dict(), session_id)
        if request.agent == "architect":
            (ws / ".modport/out").mkdir(parents=True, exist_ok=True)
            (ws / ".modport/background.md").write_text("# Background\n", encoding="utf-8")
            (ws / ".modport/env-prepare.md").write_text("# Env Prepare\n", encoding="utf-8")
            (ws / ".modport/out/build-preparation-result.json").write_text(
                '{"product_state": "empty_valid", "preparation_status": "verified_existing", "changed_paths": []}\n',
                encoding="utf-8",
            )
            return RuntimeResult(
                {"product_state": "empty_valid", "preparation_status": "verified_existing", "changed_paths": []},
                session_id,
            )
        (ws / ".modport/goal-reports").mkdir(parents=True, exist_ok=True)
        (ws / ".modport/goal-reports/report.json").write_text(
            json.dumps({"unit": "core", "status": "completed", "touched_files": []}),
            encoding="utf-8",
        )
        return RuntimeResult({"unit": "core", "status": "completed", "touched_files": []}, session_id)


class MountedAgentControlTests(unittest.TestCase):
    def test_goal_validator_same_session_resume_and_cross_role_rejection(self) -> None:
        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run").resolve()
            dev_ws = root / "workspaces/dev-a"
            other_ws = root / "workspaces/dev-b"
            dev_ws.mkdir(parents=True)
            other_ws.mkdir(parents=True)
            adapter = _FakeSessionAdapter()

            app = build_agent_app(root, adapter=adapter)
            try:
                storage = inspect_storage(root)
                self.assertTrue(storage["compatible"])
                self.assertFalse((root / "token-budget.sqlite3").exists())
                self.assertFalse((root / ".modport" / "agents" / "token-budget.sqlite3").exists())

                # 1. Initial coder invocation binds a new session.
                first_inv = app.invoke(
                    "coder",
                    {"instruction": "Port feature A", "unit": "core"},
                    request_id="coder-g1-a-1",
                    session_key="coder:a",
                    session_mode="new",
                    workspace=dev_ws,
                    timeout=30.0,
                )
                first_out = first_inv.wait(timeout=30.0)
                self.assertEqual("completed", first_out["status"])
                first_rec = app.get_invocation(first_inv.invocation_id)
                self.assertIsNotNone(first_rec)
                first_sid = first_rec["session_id"]
                self.assertTrue(first_sid)

                # 2. Rework in the same role + session_key resumes the exact bound session_id.
                second_inv = app.invoke(
                    "coder",
                    {"instruction": "Address review finding", "unit": "core"},
                    request_id="coder-g1-a-2",
                    session_key="coder:a",
                    session_mode="resume",
                    resume_from=first_inv.invocation_id,
                    workspace=dev_ws,
                    timeout=30.0,
                )
                second_inv.wait(timeout=30.0)
                second_rec = app.get_invocation(second_inv.invocation_id)
                self.assertEqual(first_sid, second_rec["session_id"])
                self.assertEqual(first_sid, adapter.calls[-1]["resumed_session_id"])

                # 3. Cross-role and cross-workspace resume_from are rejected by SDK AgentApp.
                with self.assertRaisesRegex(ValueError, "agent mismatch"):
                    app.invoke(
                        "code_review",
                        {"instruction": "Review patch"},
                        request_id="review-g1-cross",
                        session_key="code_review:cross",
                        resume_from=first_inv.invocation_id,
                        workspace=dev_ws,
                        timeout=30.0,
                    )
                with self.assertRaisesRegex(ValueError, "workspace"):
                    app.invoke(
                        "coder",
                        {"instruction": "Other workspace"},
                        request_id="coder-g1-cross-ws",
                        session_key="coder:other",
                        resume_from=first_inv.invocation_id,
                        workspace=other_ws,
                        timeout=30.0,
                    )

                budget = read_sdk_token_budget_readonly(root)
                self.assertIn("limit_tokens", budget)
                self.assertEqual(0, budget["used_tokens"])
            finally:
                app.close()

    def test_single_mounted_engine_covers_parallel_coders_tests_and_cleanup_without_scoped_split(self) -> None:
        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run").resolve()
            ops = MigrationOperations(handlers=registry(), isolation_mode="thread")
            ops.submit(
                MigrationRequest(
                    "mod", "https://example.invalid/mod.git", "1.21", "26.1",
                    source_revision="a" * 40, budget=Budget(max_seconds=3600),
                ),
                run_dir=root,
                run_id="r-unified-1",
            )
            adapter = _FakeSessionAdapter()
            app = build_agent_app(root, adapter=adapter)
            try:
                coder0_ws = root / "workspaces/u1"
                coder1_ws = root / "workspaces/u2"
                cleanup_ws = root / "workspaces/cleanup"
                for p in (coder0_ws, coder1_ws, cleanup_ws):
                    p.mkdir(parents=True, exist_ok=True)

                c0 = app.invoke("coder", {"unit": "u1"}, request_id="c-u1", session_key="coder:u1", workspace=coder0_ws, timeout=20.0)
                c1 = app.invoke("coder", {"unit": "u2"}, request_id="c-u2", session_key="coder:u2", workspace=coder1_ws, timeout=20.0)
                cc = app.invoke("architect", {}, request_id="c-arch", session_key="architect", workspace=cleanup_ws, timeout=20.0)
                self.assertEqual("completed", c0.wait(timeout=20.0)["status"])
                self.assertEqual("completed", c1.wait(timeout=20.0)["status"])
                self.assertEqual("empty_valid", cc.wait(timeout=20.0)["product_state"])

                # No scoped/ split directories or coder__slot_N synthetic roles exist in ModPort 2.0.0
                self.assertFalse((root / ".modport" / "agents" / "scoped").exists())
                agents = MODPORT_AGENT_SPEC["agents"]
                self.assertIn("coder", agents)
                self.assertIn("architect", agents)
                self.assertNotIn("coder__slot_0", agents)
                self.assertFalse(agents["code_review"]["tools"].get("shell", False))
                self.assertFalse(agents["supervisor"]["tools"].get("shell", False))
                self.assertTrue(MODPORT_AGENT_SPEC["defaults"]["tools"]["shell"])

                custom_tools = set(app._custom_tools)
                self.assertTrue({"update_working_goal", "run_project_command", "read_run_artifact"}.issubset(custom_tools))
            finally:
                app.close()

    def test_live_opencode_1_19_6_loopback_and_supervisor_readonly_cache_mounts(self) -> None:
        class _MockLLMHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return None

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length) if length else b"{}"
                parsed = json.loads(body or b"{}")
                content_str = '{"action": "ok", "reason": "SMOKE_OK"}'
                if parsed.get("stream", False):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    chunks = [
                        {
                            "id": "chatcmpl-1",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": "mock-model",
                            "choices": [{"index": 0, "delta": {"role": "assistant", "content": content_str}, "finish_reason": None}],
                        },
                        {
                            "id": "chatcmpl-1",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": "mock-model",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
                        },
                    ]
                    for chunk in chunks:
                        self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                else:
                    resp = json.dumps({
                        "id": "chatcmpl-1",
                        "object": "chat.completion",
                        "created": int(time.time()),
                        "model": "mock-model",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": content_str}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(resp)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _MockLLMHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            with TemporaryDirectory() as tmp:
                root = (Path(tmp) / "run").resolve()
                sup_ws = root / "workspaces/sup-1"
                sup_ws.mkdir(parents=True)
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
                        inv = app.invoke(
                            "supervisor",
                            {"desktop_chat": True, "instruction": "Say SMOKE_OK"},
                            request_id="req-smoke-1",
                            session_key="smoke-1",
                            workspace=sup_ws,
                            timeout=25.0,
                        )
                        out = inv.wait(timeout=25.0)
                        rec = app.get_invocation(inv.invocation_id)
                    finally:
                        app.close()
                self.assertIn("SMOKE_OK", json.dumps(out))
                self.assertIsNotNone(rec)
                self.assertEqual("succeeded", rec["state"])

                # Verify supervisor readonly diagnostic sandbox mounts shared caches --ro-bind / --tmpfs.
                if os.name != "nt" and shutil.which("bwrap"):
                    (root / "artifacts").mkdir(exist_ok=True)
                    (root / "artifacts" / "locked-manifest.json").write_text(
                        json.dumps({
                            "minecraft_version": "26.1",
                            "neoforge_version": "26.1.0.19-beta",
                            "gradle_version": "9.2.1",
                        }),
                        encoding="utf-8",
                    )
                    op = {
                        "run_id": "r-sup-ro",
                        "task_id": "sup",
                        "stage_id": "supervisor",
                        "command_id": "c-sup-1",
                        "run_dir": str(root),
                        "payload": {"request": {"source_repository": "https://example.invalid/mod.git"}},
                        "options": {"workflow_version": 1, "deadline_epoch": time.time() + 120},
                    }
                    with patch.dict(os.environ, {"MODPORT_STORAGE_ROOT": str((Path(tmp) / "host-storage").resolve())}):
                        cmd = _sandboxed_build_command(
                            root, sup_ws, ["true"], readonly_workspace=True, operation=op, _defer_shared_lease=True,
                        )
                    pairs = [(cmd[i], cmd[i + 1], cmd[i + 2] if i + 2 < len(cmd) else None) for i in range(len(cmd) - 1)]
                    ro_dests = {p[2] for p in pairs if p[0] == "--ro-bind"}
                    tmpfs_dests = {cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "--tmpfs"}
                    env_map = {cmd[i + 1]: cmd[i + 2] for i in range(len(cmd) - 2) if cmd[i] == "--setenv"}
                    self.assertIn("/modport-build-cache", ro_dests)
                    self.assertIn("/modport-minecraft-artifacts", ro_dests)
                    self.assertIn("/modport-build", tmpfs_dests)
                    self.assertIn("/modport-project-cache", tmpfs_dests)
                    self.assertEqual("true", env_map.get("MODPORT_READONLY_DIAGNOSTIC"))
        finally:
            server.shutdown()
            server.server_close()

    def test_opencode_context_policy_overlay_written_and_stripped(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            root.mkdir()
            seen_calls: list[dict[str, object]] = []
            providers = {
                "bailian": {
                    "npm": "@ai-sdk/openai-compatible",
                    "options": {"baseURL": "https://api.example.invalid/v1", "apiKey": "test-key"},
                    "models": {"deepseek-v4-flash-0731": {"limit": {"context": 272000, "output": 32000}}},
                }
            }
            ctx_policy = resolve_context_policy({
                "default": {"model": "bailian/deepseek-v4-flash-0731", "reasoning_effort": "none"},
                "context": {
                    "max_tokens": 200000,
                    "max_output_tokens": 25000,
                    "compaction": {"mode": "native", "reserved_tokens": 18000},
                },
            })

            def _fake_complete_turn(_self, _messages, _tools, **kwargs):
                seen_calls.append(dict(kwargs))
                return {"role": "assistant", "content": "OK"}

            client = ModPortModelClient(model_policy={"context": ctx_policy})
            with patch("modport.opencode_provider.managed_provider_config", return_value=providers), \
                    patch("dispatcher_sdk.agents.model_client.StdlibSSEClient.complete_turn", new=_fake_complete_turn):
                client.complete_turn([], [], model="bailian/deepseek-v4-flash-0731")
                client.complete_turn(
                    [], [], model="bailian/deepseek-v4-flash-0731", max_output_tokens=ctx_policy["max_output_tokens"]
                )

            self.assertEqual(32000, seen_calls[0]["max_output_tokens"])
            self.assertEqual(25000, seen_calls[1]["max_output_tokens"])
            self.assertFalse((root / "config" / "opencode" / "opencode.json").exists())

    def test_provider_failure_kind_classifies_agent_execution_error_429_variants(self) -> None:
        burst = AgentExecutionError(
            'LLM HTTP 429: {"code":"Throttling.BurstRate","message":"Request rate increased too quickly."}',
            completion_state="failed",
        )
        quota = AgentExecutionError(
            'LLM HTTP 429: {"error":{"code":"insufficient_quota","message":"Allocated quota exceeded"}}',
            completion_state="failed",
        )
        self.assertEqual("provider_rate_limit", provider_failure_kind(burst))
        self.assertEqual("provider_quota", provider_failure_kind(quota))
        self.assertTrue(is_non_transient_provider_failure("provider_quota", str(quota)))
        self.assertFalse(is_non_transient_provider_failure("provider_rate_limit", str(burst)))

    def test_modport_model_client_enforces_input_context_budget_and_recovers_http_400(self) -> None:
        providers = {
            "bailian": {
                "npm": "@ai-sdk/openai-compatible",
                "options": {"baseURL": "https://api.example.invalid/v1", "apiKey": "test-key"},
                "models": {"deepseek-v4-flash-0731": {"limit": {"context": 1_000_000, "input": 1_000_000, "output": 393_216}}},
            }
        }
        messages: list[dict[str, object]] = [
            {"role": "system", "content": "Review code carefully."},
            {"role": "user", "content": "Inspect workspace."},
        ]
        for idx in range(10):
            cid = f"tc_{idx}"
            messages.append({
                "role": "assistant",
                "content": "",
                "reasoning_content": "T" * 4000,
                "tool_calls": [{"id": cid, "type": "function", "function": {"name": "file_read", "arguments": '{"path":"big.log"}'}}],
            })
            messages.append({
                "role": "tool",
                "tool_call_id": cid,
                "name": "file_read",
                "content": f"LOG_{idx}_HEAD " + ("A" * 40_000) + f" LOG_{idx}_TAIL",
            })

        seen_token_counts: list[int] = []
        calls = {"n": 0}

        def _fake_complete_turn(_self, msgs, _tools, **_kwargs):
            calls["n"] += 1
            seen_token_counts.append(estimate_messages_tokens(msgs))
            if calls["n"] == 1:
                raise AdapterError(
                    'LLM HTTP 400: {"error":{"code":"invalid_parameter_error","message":"Range of input length should be [1, 1000000]"}}',
                    code="llm_http_error",
                )
            return ModelTurnResponse(text="COMPACTED_OK", input_tokens=500, output_tokens=10)

        client = ModPortModelClient(
            model_policy={
                "context": {
                    "max_tokens": 30_000,
                    "max_output_tokens": 4_000,
                    "compaction": {"mode": "native", "reserved_tokens": 2_000},
                }
            }
        )
        with patch("modport.opencode_provider.managed_provider_config", return_value=providers), \
                patch("dispatcher_sdk.agents.model_client.StdlibSSEClient.complete_turn", new=_fake_complete_turn):
            resp = client.complete_turn(messages, [], model="bailian/deepseek-v4-flash-0731")

        self.assertEqual("COMPACTED_OK", resp.text)
        self.assertEqual(2, calls["n"])
        self.assertLessEqual(seen_token_counts[0], 26_000)
        self.assertLess(seen_token_counts[1], seen_token_counts[0])

    def test_structured_role_adapter_routes_fallback_model_on_503_but_never_on_hard_quota(self) -> None:
        class ProbeModelClient:
            def __init__(self, fail_with_quota: bool = False):
                self.called: list[str] = []
                self.fail_with_quota = fail_with_quota

            def complete_turn(self, messages, tools, *, model, reasoning=None, **kwargs):
                del messages, tools, reasoning, kwargs
                self.called.append(model)
                if "primary-dead" in model:
                    if self.fail_with_quota:
                        raise AdapterError(
                            'LLM HTTP 429: {"error":{"code":"insufficient_quota","message":"Your 1-month quota is exhausted"}}',
                            code="llm_http_error",
                        )
                    raise AdapterError('LLM HTTP 503: {"error":{"code":"service_unavailable"}}', code="llm_http_error")
                return ModelTurnResponse(
                    text='{"unit": "core", "status": "completed", "touched_files": []}',
                    tool_calls=[],
                    input_tokens=10,
                    output_tokens=5,
                )

        policy = load_model_config()
        policy["roles"]["coder"] = {
            "model": "openai/primary-dead",
            "reasoning_effort": "high",
            "fallback": {"model": "openai/fallback-healthy", "reasoning_effort": "medium"},
        }
        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run").resolve()
            ws = root / "workspaces/u1"
            (ws / ".modport/goal-reports").mkdir(parents=True)
            (ws / ".modport/goal-reports/report.json").write_text(
                json.dumps({"unit": "core", "status": "completed", "touched_files": []}),
                encoding="utf-8",
            )
            client_ok = ProbeModelClient(fail_with_quota=False)
            app = build_agent_app(root, model_policy=policy, model_client=client_ok)
            try:
                out = app.invoke("coder", {"unit": "core"}, workspace=ws, timeout=20.0).wait(timeout=20.0)
                self.assertEqual("completed", out["status"])
                self.assertIn("openai/fallback-healthy", client_ok.called)
                self.assertEqual("openai/primary-dead", client_ok.called[0])
            finally:
                app.close()

            root2 = (Path(tmp) / "run-quota").resolve()
            ws2 = root2 / "workspaces/u1"
            (ws2 / ".modport/goal-reports").mkdir(parents=True)
            (ws2 / ".modport/goal-reports/report.json").write_text(
                json.dumps({"unit": "core", "status": "completed", "touched_files": []}),
                encoding="utf-8",
            )
            client_quota = ProbeModelClient(fail_with_quota=True)
            app2 = build_agent_app(root2, model_policy=policy, model_client=client_quota)
            try:
                with self.assertRaises(Exception):
                    app2.invoke("coder", {"unit": "core"}, workspace=ws2, timeout=20.0).wait(timeout=20.0)
                self.assertNotIn("openai/fallback-healthy", client_quota.called)
            finally:
                app2.close()

    def test_working_goal_public_tool_name_is_registered_and_updates_revision(self) -> None:
        class WorkingGoalCallerClient:
            def __init__(self):
                self.turn = 0
                self.tool_specs_seen: list[str] = []
                self.tool_reply_seen: str | None = None

            def complete_turn(self, messages, tools, *, model, **kwargs):
                del model, kwargs
                self.turn += 1
                if self.turn == 1:
                    self.tool_specs_seen = [
                        str(t.get("name") or (t.get("function") or {}).get("name") or "")
                        for t in tools
                    ]
                    return ModelTurnResponse(
                        text="",
                        tool_calls=[
                            ToolCallRequest(
                                id="tc_1",
                                name=PUBLIC_TOOL_NAME,
                                arguments={"goal": "Port blocks", "completed_steps": ["Step 1"], "remaining_steps": ["Step 2"]},
                            )
                        ],
                        stop_reason="tool_use",
                        input_tokens=8,
                        output_tokens=4,
                    )
                for m in messages:
                    if m.get("role") == "tool":
                        self.tool_reply_seen = str(m.get("content") or "")
                return ModelTurnResponse(
                    text='{"unit": "u1", "status": "completed", "touched_files": []}',
                    tool_calls=[],
                    stop_reason="end_turn",
                    input_tokens=10,
                    output_tokens=4,
                )

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run").resolve()
            ws = root / "workspaces/u1"
            (ws / ".modport/goal-reports").mkdir(parents=True)
            (ws / ".modport/goal-reports/report.json").write_text(
                json.dumps({"unit": "u1", "status": "completed", "touched_files": []}),
                encoding="utf-8",
            )
            client = WorkingGoalCallerClient()
            app = build_agent_app(root, model_client=client)
            try:
                out = app.invoke("coder", {"unit": "u1"}, workspace=ws, timeout=20.0).wait(timeout=20.0)
            finally:
                app.close()
            self.assertEqual("completed", out["status"])
            self.assertNotIn(PUBLIC_TOOL_NAME, client.tool_specs_seen)
            self.assertIsNotNone(client.tool_reply_seen)
            self.assertNotIn("unknown tool", client.tool_reply_seen or "")
            goal_doc = json.loads((ws / ".modport/working-goal.json").read_text(encoding="utf-8"))
            self.assertEqual("Port blocks", goal_doc["current"]["objective"])
            self.assertEqual(1, goal_doc["current"]["revision"])

            from modport.agent_runtime import StructuredRoleAdapter

            opt_in_client = WorkingGoalCallerClient()
            opt_in_app = build_agent_app(
                root,
                model_client=opt_in_client,
                adapter=StructuredRoleAdapter(model_client=opt_in_client, run_dir=root, expose_working_goal=True),
            )
            try:
                opt_in_app.invoke("coder", {"unit": "u1"}, workspace=ws, timeout=20.0).wait(timeout=20.0)
            finally:
                opt_in_app.close()
            self.assertIn(PUBLIC_TOOL_NAME, opt_in_client.tool_specs_seen)


class ModelConfigCliTests(unittest.TestCase):
    def run_args(self, root, *extra):
        return [
            "run", "--mod-id", "example", "--source-repository", "https://example.invalid/mod.git",
            "--source-revision", "fixed-source", "--source-minecraft", "1.20.1",
            "--target-minecraft", "26.1.2", "--output-root", str(root), *extra,
        ]

    def continuation_args(self, root, *extra):
        return [
            "continue", "--run-dir", str(root), "--run-id", "original",
            "--next-run-id", "next", "--reason", "approved model settings", *extra,
        ]

    def test_set_and_show_use_current_directory_file_and_keep_other_roles(self) -> None:
        with TemporaryDirectory() as root:
            previous = Path.cwd()
            try:
                os.chdir(root)
                with redirect_stdout(StringIO()):
                    self.assertEqual(
                        0,
                        main(["models", "set", "--role", "planner", "--model", "gpt-6.1-sol", "--reasoning-effort", "high"]),
                    )
                stored = json.loads(Path("modport-models.json").read_text(encoding="utf-8"))
                self.assertEqual({"model": "gpt-6.1-sol", "reasoning_effort": "high"}, stored["roles"]["planner"])
                self.assertEqual("bailian/deepseek-v4-flash-0731", stored["roles"]["coder"]["model"])
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(0, main(["models", "show"]))
                self.assertEqual(stored, json.loads(output.getvalue()))
            finally:
                os.chdir(previous)

    def test_explicit_file_updates_default(self) -> None:
        with TemporaryDirectory() as root:
            path = Path(root) / "models.json"
            with redirect_stdout(StringIO()):
                self.assertEqual(
                    0,
                    main(["models", "set", "--config", str(path), "--role", "default", "--model", "gpt-6.1-sol", "--reasoning-effort", "high"]),
                )
            self.assertEqual({"model": "gpt-6.1-sol", "reasoning_effort": "high"}, load_model_config(path)["default"])

    def test_subagent_override_is_saved_without_changing_coder(self) -> None:
        with TemporaryDirectory() as root:
            path = Path(root) / "models.json"
            with redirect_stdout(StringIO()):
                self.assertEqual(
                    0,
                    main(["models", "set", "--config", str(path), "--role", "subagent", "--model", "gpt-6-luna", "--reasoning-effort", "max"]),
                )
            config = load_model_config(path)
            self.assertEqual("gpt-6-luna", config["roles"]["subagent"]["model"])
            self.assertEqual("bailian/deepseek-v4-flash-0731", config["roles"]["coder"]["model"])

    def test_run_passes_explicit_configuration_to_run_and_handoff_submit(self) -> None:
        with TemporaryDirectory() as root:
            path = Path(root) / "models.json"
            config = load_model_config()
            config["roles"]["planner"] = {"model": "gpt-6.1-sol", "reasoning_effort": "high"}
            path.write_text(json.dumps(config), encoding="utf-8")
            run = SimpleNamespace(run_id="next", run_dir=Path(root), status="succeeded", snapshot={})
            for extra, method in (([], "run"), (["--handoff", "/handoff"], "submit")):
                with self.subTest(method=method), patch("modport.cli.MigrationOperations") as factory, redirect_stdout(StringIO()):
                    factory.return_value.execute.return_value = run
                    factory.return_value.run.return_value = run
                    self.assertEqual(0, main(self.run_args(root, "--model-config", str(path), *extra)))
                self.assertEqual(load_model_config(path), getattr(factory.return_value, method).call_args.kwargs["model_policy"])

    def test_continue_model_change_does_not_require_workflow_upgrade(self) -> None:
        with TemporaryDirectory() as root:
            path = Path(root) / "models.json"
            config = load_model_config()
            config["roles"]["planner"] = {"model": "gpt-6-astra", "reasoning_effort": "high"}
            path.write_text(json.dumps(config), encoding="utf-8")
            run = SimpleNamespace(run_id="next", run_dir=Path(root), status="succeeded", snapshot={})
            with patch("modport.cli.MigrationOperations") as factory, \
                    patch("modport.continuation.continue_from_planner", return_value=run) as continuation, \
                    redirect_stdout(StringIO()):
                factory.return_value.execute.return_value = run
                self.assertEqual(
                    0,
                    main(self.continuation_args(root, "--model-config", str(path), "--additional-agent-assignments", "20")),
                )
            self.assertEqual(load_model_config(path), continuation.call_args.kwargs["model_policy"])
            self.assertFalse(continuation.call_args.kwargs["upgrade_workflow"])
            self.assertEqual(20, continuation.call_args.kwargs["additional_agent_assignments"])
            self.assertNotIn("additional_seconds", continuation.call_args.kwargs)

    def test_continue_without_config_keeps_frozen_models_even_when_upgrading(self) -> None:
        with TemporaryDirectory() as root:
            run = SimpleNamespace(run_id="next", run_dir=Path(root), status="succeeded", snapshot={})
            with patch("modport.cli.MigrationOperations") as factory, \
                    patch("modport.continuation.continue_from_planner", return_value=run) as continuation, \
                    redirect_stdout(StringIO()):
                factory.return_value.execute.return_value = run
                self.assertEqual(0, main(self.continuation_args(root, "--upgrade-workflow")))
            self.assertNotIn("model_policy", continuation.call_args.kwargs)

    def test_invalid_configuration_reaches_no_run_writer(self) -> None:
        with TemporaryDirectory() as root:
            path = Path(root) / "models.json"
            path.write_text("{invalid-json", encoding="utf-8")
            for args in (
                self.run_args(root, "--model-config", str(path)),
                self.continuation_args(root, "--model-config", str(path)),
            ):
                with self.subTest(command=args[0]), patch("modport.cli.MigrationOperations") as factory, \
                        patch("modport.continuation.continue_from_planner") as continuation, \
                        redirect_stderr(StringIO()):
                    self.assertNotEqual(0, main(args))
                factory.return_value.submit.assert_not_called()
                factory.return_value.run.assert_not_called()
                factory.return_value.execute.assert_not_called()
                continuation.assert_not_called()

    def test_default_model_and_provider_settings_use_bailian_deepseek_v4_flash_xhigh(self) -> None:
        packaged = Path(modport.__file__).parent / "rules" / "models.json"
        config = load_model_config(packaged)
        expected = ("bailian/deepseek-v4-flash-0731", "xhigh")
        self.assertEqual(expected, resolve_model(config))
        for role in ROLE_STAGES:
            self.assertEqual(expected, resolve_model(config, role))
            for stage in ROLE_STAGES[role]:
                self.assertEqual(expected, resolve_model(config, stage))

        self.assertEqual("bailian/deepseek-v4-flash-0731", resolve_model_id("deepseek-v4-flash-0731"))
        with patch.dict(os.environ, {}, clear=True):
            providers = managed_provider_config()
            self.assertIn("bailian", providers)
            self.assertEqual(DEFAULT_BAILIAN_BASE_URL, providers["bailian"]["options"]["baseURL"])
            self.assertNotIn("apiKey", providers["bailian"]["options"])
            self.assertIn("xhigh", providers["bailian"]["models"]["deepseek-v4-flash-0731"]["variants"])
            _, resolved_key, _, _ = ModPortModelClient()._resolve_model_target("bailian/deepseek-v4-flash-0731")
            self.assertIsNone(resolved_key)

            spec = build_spec_with_model_policy(config)
            for role_cfg in spec["agents"].values():
                self.assertEqual(
                    {"model": "bailian/deepseek-v4-flash-0731", "reasoning": "xhigh"},
                    {k: role_cfg["runtime"][k] for k in ("model", "reasoning")},
                )

            with TemporaryDirectory() as root:
                store = ModelSettingsStore(Path(root) / "desktop-data")
                public = store.read()
                bailian = next(item for item in public["providers"] if item["id"] == "bailian")
                self.assertEqual(DEFAULT_BAILIAN_BASE_URL, bailian["base_url"])
                self.assertFalse(bailian["api_key_configured"])
                self.assertNotIn("api_key", bailian)

                clean_providers = [{k: v for k, v in item.items() if k != "api_key_configured"} for item in public["providers"]]
                saved = store.save({"providers": clean_providers, "model_config": public["model_config"]})
                self.assertFalse(next(item for item in saved["providers"] if item["id"] == "bailian")["api_key_configured"])
                overlay = store.runtime_environment()
                self.assertNotIn("BAILIAN_API_KEY", overlay)

        with patch.dict(os.environ, {"BAILIAN_API_KEY": "test-env-key"}, clear=True):
            providers_env = managed_provider_config()
            self.assertEqual("{env:BAILIAN_API_KEY}", providers_env["bailian"]["options"]["apiKey"])
            _, resolved_env_key, _, _ = ModPortModelClient()._resolve_model_target("bailian/deepseek-v4-flash-0731")
            self.assertEqual("test-env-key", resolved_env_key)

    def test_unlimited_budget_configures_agent_spec_adapter_and_client(self):
        from modport.execution_budget import (
            UNLIMITED_ADAPTER_MAX_TURNS,
            UNLIMITED_AGENT_SPEC_SECONDS,
            UNLIMITED_MODEL_HTTP_TIMEOUT,
        )

        spec = build_spec_with_model_policy(unlimited_budget=True)
        self.assertEqual(
            {
                "seconds": UNLIMITED_AGENT_SPEC_SECONDS,
                "agent_calls": None,
                "model_turns": None,
                "tokens": None,
                "call_depth": 8,
            },
            spec["defaults"]["budget"],
        )
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            root.mkdir()
            app = build_agent_app(root, unlimited_budget=True, start_triggers=False)
            self.addCleanup(app.close)
            adapter = app._adapters["bash"]
            self.assertEqual(adapter._max_turns, UNLIMITED_ADAPTER_MAX_TURNS)
            self.assertEqual(adapter._client._default_timeout, UNLIMITED_MODEL_HTTP_TIMEOUT)


if __name__ == "__main__":
    unittest.main()
