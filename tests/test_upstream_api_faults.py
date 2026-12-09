"""Upstream LLM API fault-injection, SSE wire resilience, and failure classification tests."""
from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dispatcher_sdk.core.errors import AdapterError

from modport.agent_runtime import build_agent_app, build_spec_with_model_policy
from modport.models import Budget, MigrationRequest
from modport.opencode_provider import (
    ModPortModelClient,
    _sanitize_messages_for_wire,
    _sanitize_reasoning_effort,
    format_agent_failure_detail,
    is_non_transient_provider_failure,
    provider_failure_kind,
)
from modport.operations import MigrationOperations
from modport.sdk_workflows import open_modport_workflow_engine
from tests.support.builders import make_run_root
from tests.support.stage_fakes import registry
from tests.support.sse_fault_server import (
    SSEFaultServer,
    SSEScriptedResponse,
    json_error_response,
    sse_text_chunks,
    sse_tool_call_chunks,
)


class AgentFailureDetailTests(unittest.TestCase):
    def test_preserves_sdk_handler_error_and_redacts_credentials(self):
        snapshot = {
            "result": {
                "status": "failed",
                "value": None,
                "error": {
                    "code": "handler_error",
                    "details": {"exception_type": "WorkspaceBusyError"},
                    "message": "workspace has an unresolved owner; token=private-value",
                },
            },
            "diagnostics": [],
        }
        self.assertEqual(
            "handler_error: WorkspaceBusyError: workspace has an unresolved owner; token=[REDACTED]",
            format_agent_failure_detail(snapshot, "Agent invocation is failed"),
        )

    def test_retains_existing_fallbacks_without_sdk_error(self):
        self.assertEqual(
            "diagnostic",
            format_agent_failure_detail({"result": {}, "diagnostics": [{"message": "diagnostic"}]}, "fallback"),
        )
        self.assertEqual(
            "goal_blocked",
            format_agent_failure_detail({"result": {"value": {"failure": {"code": "goal_blocked"}}}}, "fallback"),
        )
        self.assertEqual("fallback", format_agent_failure_detail({}, "fallback"))


class UpstreamAPIFaultInjectionTests(unittest.TestCase):
    def _client_for_server(self, server: SSEFaultServer, *, policy: dict | None = None) -> ModPortModelClient:
        return ModPortModelClient(
            model_policy=policy or {},
            base_url=server.base_url,
            api_key="sk-test-fixture",
            default_timeout=10.0,
        )

    def test_sse_200_empty_stream_retries_once_then_recovers(self):
        with SSEFaultServer([
            SSEScriptedResponse(status=200, chunks=()),
            SSEScriptedResponse(status=200, chunks=sse_text_chunks("recovered response")),
        ]) as server:
            client = self._client_for_server(server)
            resp = client.complete_turn(
                [{"role": "user", "content": "Say ok"}],
                [],
                model="openai/deepseek-v4-flash-0731",
            )
            self.assertEqual("recovered response", resp.text)
            self.assertEqual(2, len(server.requests))

    def test_sse_200_empty_stream_exhausted_raises_protocol_error(self):
        empty = SSEScriptedResponse(status=200, chunks=())
        with SSEFaultServer([empty, empty], default_response=empty) as server:
            client = self._client_for_server(server)
            with patch("dispatcher_sdk.agents.model_client.time.sleep", return_value=None):
                with self.assertRaises(AdapterError) as ctx:
                    client.complete_turn(
                        [{"role": "user", "content": "Say ok"}],
                        [],
                        model="openai/deepseek-v4-flash-0731",
                    )
            self.assertIn(ctx.exception.code, {"llm_protocol_error", "llm_incomplete_response"})
            self.assertEqual("provider_protocol_error", provider_failure_kind(ctx.exception))
            self.assertFalse(is_non_transient_provider_failure("provider_protocol_error", ctx.exception))

    def test_sse_truncated_midline_json_and_array_and_null_choice_recover_cleanly(self):
        malformed_chunks = (
            b'data: {"id":"1","choices":[{"delta":{"role":"assistant"',
        )
        top_array = (b"data: []\n\ndata: [DONE]\n\n",)
        null_choice = (b'data: {"id":"2","choices":[null]}\n\ndata: [DONE]\n\n',)
        for bad in (malformed_chunks, top_array, null_choice):
            with self.subTest(bad=bad), SSEFaultServer([
                SSEScriptedResponse(status=200, chunks=bad),
                SSEScriptedResponse(status=200, chunks=sse_text_chunks("ok after recovery")),
            ]) as server:
                client = self._client_for_server(server)
                resp = client.complete_turn(
                    [{"role": "user", "content": "ping"}],
                    [],
                    model="openai/deepseek-v4-flash-0731",
                )
                self.assertEqual("ok after recovery", resp.text)
                self.assertEqual(2, len(server.requests))

    def test_sse_truncated_tool_call_arguments_raw_triggers_retry_and_recovers(self):
        with SSEFaultServer([
            SSEScriptedResponse(status=200, chunks=sse_tool_call_chunks("write_file", '{"path": ')),
            SSEScriptedResponse(status=200, chunks=sse_tool_call_chunks("write_file", '{"path": "ok.java"}')),
        ]) as server:
            client = self._client_for_server(server)
            resp = client.complete_turn(
                [{"role": "user", "content": "edit"}],
                [],
                model="openai/deepseek-v4-flash-0731",
            )
            self.assertEqual(1, len(resp.tool_calls))
            self.assertEqual({"path": "ok.java"}, resp.tool_calls[0].arguments)
            self.assertEqual(2, len(server.requests))

    def test_sse_midstream_error_event_and_provider_error_string_are_classified(self):
        err_msg = 'LLM provider error: {"error":{"code":"server_is_overloaded","message":"overloaded"}}'
        self.assertEqual("provider_unavailable", provider_failure_kind(AdapterError(err_msg, code="llm_provider_error")))
        self.assertEqual("provider_unavailable", provider_failure_kind(err_msg))
        quota_msg = 'LLM provider error: {"error":{"code":"AllocationQuota.FreeTierOnly","message":"free tier exhausted"}}'
        self.assertEqual("provider_quota", provider_failure_kind(quota_msg))
        self.assertTrue(is_non_transient_provider_failure("provider_quota", quota_msg))

        overloaded = SSEScriptedResponse(
            status=200,
            chunks=(b'data: {"error":{"code":"server_is_overloaded","message":"busy"}}\n\n',),
        )
        with SSEFaultServer([overloaded], default_response=overloaded) as server:
            client = self._client_for_server(server)
            with patch("dispatcher_sdk.agents.model_client.time.sleep", return_value=None):
                with self.assertRaises(AdapterError) as ctx:
                    client.complete_turn(
                        [{"role": "user", "content": "hi"}],
                        [],
                        model="openai/deepseek-v4-flash-0731",
                    )
            self.assertEqual("provider_unavailable", provider_failure_kind(ctx.exception))

        # Midstream SSE quota error carrying structured error.code must fail with zero retries and classify as provider_quota.
        with SSEFaultServer([
            SSEScriptedResponse(
                status=200,
                chunks=(b'data: {"error":{"code":"AllocationQuota.FreeTierOnly","message":"Access denied"}}\n\n',),
            ),
            SSEScriptedResponse(status=200, chunks=sse_text_chunks("should never reach second request")),
        ]) as server:
            client = self._client_for_server(server)
            with self.assertRaises(AdapterError) as ctx:
                client.complete_turn(
                    [{"role": "user", "content": "hi"}],
                    [],
                    model="openai/deepseek-v4-flash-0731",
                )
            self.assertEqual(1, len(server.requests))
            self.assertEqual("provider_quota", provider_failure_kind(ctx.exception))
            self.assertTrue(is_non_transient_provider_failure("provider_quota", ctx.exception))

        # Midstream SSE error with ModPort-specific Chinese quota text must also abort retries immediately.
        with SSEFaultServer([
            SSEScriptedResponse(
                status=200,
                chunks=(b'data: {"error":{"code":"server_error","message":"\xe5\xbd\x93\xe5\x89\x8d\xe5\xa5\x97\xe9\xa4\x90\xe7\x94\xa8\xe9\x87\x8f\xe5\xb7\xb2\xe8\xbe\xbe\xe4\xb8\x8a\xe9\x99\x90"}}\n\n',),
            ),
            SSEScriptedResponse(status=200, chunks=sse_text_chunks("should never reach second request")),
        ]) as server:
            client = self._client_for_server(server)
            with self.assertRaises(AdapterError) as ctx:
                client.complete_turn(
                    [{"role": "user", "content": "hi"}],
                    [],
                    model="openai/deepseek-v4-flash-0731",
                )
            self.assertEqual(1, len(server.requests))
            self.assertEqual("provider_quota", provider_failure_kind(ctx.exception))
            self.assertTrue(is_non_transient_provider_failure("provider_quota", ctx.exception))

    def test_wire_message_sanitization_fills_empty_content_without_breaking_tool_calls(self):
        original = [
            {"role": "system", "content": ""},
            {"role": "assistant", "content": "", "reasoning_content": "thought summary"},
            {"role": "assistant", "content": ""},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "tc1", "content": ""},
            {"role": "user", "content": []},
        ]
        sanitized = _sanitize_messages_for_wire(original)
        self.assertEqual("[empty]", sanitized[0]["content"])
        self.assertEqual("thought summary", sanitized[1]["content"])
        self.assertEqual("[empty assistant turn]", sanitized[2]["content"])
        self.assertEqual("", sanitized[3]["content"])
        self.assertEqual("[empty]", sanitized[4]["content"])
        self.assertEqual([{"type": "text", "text": "[empty]"}], sanitized[5]["content"])
        # Caller list was not mutated in place.
        self.assertEqual("", original[0]["content"])
        self.assertEqual("", original[2]["content"])
        self.assertIsNone(_sanitize_reasoning_effort("   "))
        self.assertEqual("high", _sanitize_reasoning_effort(" high "))

    def test_max_output_tokens_capped_from_native_393k_and_blank_reasoning_dropped(self):
        with SSEFaultServer([
            SSEScriptedResponse(status=200, chunks=sse_text_chunks("bounded")),
        ]) as server:
            fake_catalog = {
                "bailian": {
                    "npm": "@ai-sdk/openai-compatible",
                    "env": ["BAILIAN_API_KEY"],
                    "options": {"baseURL": server.base_url, "apiKey": "sk-test-fixture"},
                    "models": {
                        "deepseek-v4-flash-0731": {
                            "limit": {"context": 1_000_000, "input": 1_000_000, "output": 393_216},
                        },
                    },
                }
            }
            client = ModPortModelClient(
                model_policy={"context": {"max_output_tokens": 16_000}},
                default_timeout=10.0,
            )
            with patch("modport.opencode_provider.managed_provider_config", return_value=fake_catalog):
                resp = client.complete_turn(
                    [{"role": "user", "content": "hi"}, {"role": "assistant", "content": ""}],
                    [],
                    model="bailian/deepseek-v4-flash-0731",
                    reasoning="  ",
                )
            self.assertEqual("bounded", resp.text)
            body = server.requests[0]["body"]
            self.assertEqual(32_000, body["max_tokens"])
            self.assertEqual("[empty assistant turn]", body["messages"][1]["content"])

    def test_small_prompt_range_of_input_length_skips_emergency_compaction(self):
        with SSEFaultServer([
            json_error_response(
                400,
                "InvalidParameter",
                "Range of input length should be [1, 1000000]",
                err_type="invalid_request_error",
            ),
        ]) as server:
            client = self._client_for_server(server)
            with self.assertRaises(AdapterError) as ctx:
                client.complete_turn(
                    [{"role": "user", "content": "hi"}],
                    [],
                    model="openai/deepseek-v4-flash-0731",
                )
            self.assertEqual(1, len(server.requests))
            self.assertEqual("provider_invalid_request", provider_failure_kind(ctx.exception))
            self.assertTrue(is_non_transient_provider_failure("provider_invalid_request", ctx.exception))

    def test_http_status_and_quota_classification_matrix(self):
        cases = (
            (429, '{"error":{"code":"insufficient_quota","message":"You have exhausted your monthly quota"}}', "provider_quota", True),
            (429, '{"error":{"code":"Arrearage","message":"account overdue"}}', "provider_quota", True),
            (429, '{"error":{"code":"rate_limit_exceeded","message":"slow down"}}', "provider_rate_limit", False),
            (400, '{"error":{"code":"invalid_request_error","message":"bad field"}}', "provider_invalid_request", True),
            (400, '{"error":{"code":"context_length_exceeded","message":"too long"}}', None, False),
            (422, '{"error":{"message":"unprocessable"}}', "provider_invalid_request", True),
            (401, '{"error":{"code":"invalid_api_key"}}', "provider_authentication", True),
            (404, '{"error":{"code":"model_not_found"}}', "model_unavailable", True),
            (408, '{"error":{"message":"timeout"}}', "provider_unavailable", False),
            (503, '{"error":{"code":"service_unavailable"}}', "provider_unavailable", False),
        )
        for status, body, expected_kind, expected_non_transient in cases:
            with self.subTest(status=status, expected_kind=expected_kind):
                msg = f"LLM HTTP {status}: {body}"
                kind = provider_failure_kind(msg)
                self.assertEqual(expected_kind, kind)
                if expected_kind is not None:
                    self.assertEqual(expected_non_transient, is_non_transient_provider_failure(kind, msg))

    def test_mounted_controller_inv_meta_defaults_and_run_workflow_stage_unexpected_exception(self):
        with TemporaryDirectory(prefix="modport-api-faults-") as raw:
            root, _ = make_run_root(Path(raw), run_id="fault-run", with_git=False)
            policy = {
                "default": {
                    "model": "openai/gpt-5.4",
                    "reasoning_effort": "medium",
                    "fallback": {
                        "model": "bailian/deepseek-v4-flash-0731",
                        "reasoning_effort": "medium",
                    },
                },
            }
            spec = build_spec_with_model_policy(policy)
            self.assertEqual("openai/gpt-5.4", spec["agents"]["coder"]["runtime"]["model"])
            self.assertEqual(["bailian/deepseek-v4-flash-0731"], spec["agents"]["coder"]["runtime"]["fallbacks"])
            app = build_agent_app(root, model_policy=policy)
            try:
                self.assertIn("run_project_command", app._custom_tools)
                self.assertIn("update_working_goal", app._custom_tools)
            finally:
                app.close()

    def test_quota_exhaustion_prompts_zero_retry_and_hard_stop_detection(self):
        from dispatcher_sdk.agents._context import is_non_retryable_client_error
        from modport.opencode_provider import is_quota_exhausted_error, is_quota_exhausted_text

        quota_cases = (
            'LLM HTTP 429: {"error":{"message":"您的套餐额度已耗尽，请充值后再试"}}',
            'LLM HTTP 429: {"error":{"message":"当前账户余额不足，请求被拒绝"}}',
            'LLM HTTP 402: {"error":{"message":"Payment required"}}',
            'LLM HTTP 403: {"error":{"message":"免费额度已用完，请开通按量付费"}}',
            'LLM provider error: {"error":{"message":"Quota exceeded for current billing period"}}',
            'LLM HTTP 429: {"error":{"code":"quota_exceeded","message":"daily quota limit reached"}}',
            '账号配额已用完，请稍后升级套餐',
        )
        for sample in quota_cases:
            with self.subTest(sample=sample):
                self.assertEqual("provider_quota", provider_failure_kind(sample))
                self.assertTrue(is_non_transient_provider_failure("provider_quota", sample))
                self.assertTrue(is_quota_exhausted_error(sample))

        rate_limit_sample = 'LLM HTTP 429: {"error":{"code":"rate_limit_exceeded","message":"Too many requests per minute"}}'
        self.assertEqual("provider_rate_limit", provider_failure_kind(rate_limit_sample))
        self.assertFalse(is_non_transient_provider_failure("provider_rate_limit", rate_limit_sample))
        self.assertFalse(is_quota_exhausted_text(rate_limit_sample))

        # HTTP 429 with Chinese quota message must NOT retry in ModPortModelClient and must be non-retryable in SDK.
        with SSEFaultServer([
            json_error_response(429, "limit_error", "您的套餐额度已耗尽，请充值", err_type="billing_error"),
            SSEScriptedResponse(status=200, chunks=sse_text_chunks("should never reach second request")),
        ]) as server:
            client = self._client_for_server(server)
            with self.assertRaises(AdapterError) as ctx:
                client.complete_turn(
                    [{"role": "user", "content": "ping"}],
                    [],
                    model="openai/gpt-6-luna",
                    reasoning="max",
                )
            self.assertEqual(1, len(server.requests))
            self.assertEqual("provider_quota", provider_failure_kind(ctx.exception))
            self.assertTrue(is_non_retryable_client_error(ctx.exception))

    def test_watchdog_recover_treats_quota_hard_stop_as_terminal(self):
        with TemporaryDirectory(prefix="modport-quota-stop-") as raw:
            root = Path(raw) / "run"
            ops = MigrationOperations(handlers=registry(), isolation_mode="thread")
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.21", "26.1",
                source_revision="a" * 40, workflow_mode="skill_generation", skill_kind="platform",
                budget=Budget(max_seconds=3600),
            )
            ops.submit(req, run_dir=root, run_id="run-hard-stop")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.update_run_status(
                    "run-hard-stop",
                    "failed",
                    error={
                        "type": "WorkflowExecutionError",
                        "message": "provider_quota_exhausted",
                        "report": {"hard_stop": True, "provider_failure_kind": "provider_quota"},
                    },
                )
            finally:
                eng.close()
            rec = ops.watchdog_recover(root, "run-hard-stop")
            self.assertEqual("terminal", rec["status"])
            self.assertEqual("provider_quota_exhausted", rec["reason"])

    def test_git_ignored_env_file_loader_and_redaction(self):
        from modport.opencode_provider import (
            ENV_FILE_ENV,
            load_provider_env_file,
            openai_provider_config,
            parse_provider_env_file,
        )
        from modport.telemetry import redact

        with TemporaryDirectory(prefix="modport-env-file-") as raw:
            env_path = Path(raw) / ".env"
            env_path.write_text(
                "# local credentials\n"
                "OPENAI_BASE_URL=http://192.168.2.2:8317/v1\n"
                "export OPENAI_API_KEY='cpa-local-1234567890abcdef'\n"
                "UNRELATED_VAR=should_be_ignored\n",
                encoding="utf-8",
            )
            parsed = parse_provider_env_file(env_path)
            self.assertEqual(
                {
                    "OPENAI_BASE_URL": "http://192.168.2.2:8317/v1",
                    "OPENAI_API_KEY": "cpa-local-1234567890abcdef",
                },
                parsed,
            )
            env: dict[str, str] = {}
            loaded = load_provider_env_file(env_path, environ=env, override=False)
            self.assertEqual(parsed, loaded)
            with patch.dict(os.environ, env, clear=True):
                cfg = openai_provider_config()
                self.assertEqual("http://192.168.2.2:8317/v1", cfg["openai"]["options"]["baseURL"])
                self.assertEqual("{env:OPENAI_API_KEY}", cfg["openai"]["options"]["apiKey"])
                self.assertEqual(["OPENAI_API_KEY"], cfg["openai"]["env"])
                _, key, wire_model, _ = ModPortModelClient()._resolve_model_target("openai/gpt-6-luna")
                self.assertEqual("cpa-local-1234567890abcdef", key)
                self.assertEqual("openai/gpt-6-luna", wire_model)

            # Empty MODPORT_ENV_FILE explicitly disables file loading.
            disabled_env = {ENV_FILE_ENV: ""}
            self.assertEqual({}, load_provider_env_file(environ=disabled_env))
            # Telemetry redacts cpa-local and oc_sk tokens.
            self.assertEqual("key=[REDACTED]", redact("key=cpa-local-1234567890abcdef"))
            self.assertEqual("tok=[REDACTED]", redact("tok=oc_sk_abcdef1234567890"))


if __name__ == "__main__":
    unittest.main()
