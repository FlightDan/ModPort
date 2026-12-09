"""Parameterized matrix cells exercising upstream LLM API & SSE transport faults."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from dispatcher_sdk.core.errors import AdapterError

from modport.opencode_provider import (
    ModPortModelClient,
    is_non_transient_provider_failure,
    provider_failure_kind,
)
from tests.support.sse_fault_server import (
    SSEFaultServer,
    SSEScriptedResponse,
    json_error_response,
    sse_text_chunks,
    sse_tool_call_chunks,
)

API_FAULT_CELLS: tuple[tuple[str, str, tuple[SSEScriptedResponse, ...], str | None, bool], ...] = (
    ("sse_empty_eof_recovers", "stream", (SSEScriptedResponse(200, chunks=()), SSEScriptedResponse(200, chunks=sse_text_chunks("ok"))), None, False),
    ("sse_empty_eof_exhausted", "stream_fail", (SSEScriptedResponse(200, chunks=()), SSEScriptedResponse(200, chunks=())), "provider_protocol_error", False),
    ("sse_truncated_json_recovers", "stream", (SSEScriptedResponse(200, chunks=(b'data: {"choices":[',)), SSEScriptedResponse(200, chunks=sse_text_chunks("ok"))), None, False),
    ("sse_top_level_array_recovers", "stream", (SSEScriptedResponse(200, chunks=(b"data: []\n\n",)), SSEScriptedResponse(200, chunks=sse_text_chunks("ok"))), None, False),
    ("sse_truncated_tool_raw_recovers", "stream", (SSEScriptedResponse(200, chunks=sse_tool_call_chunks("f", "{")), SSEScriptedResponse(200, chunks=sse_text_chunks("ok"))), None, False),
    ("http_429_insufficient_quota", "http", (json_error_response(429, "insufficient_quota", "exhausted monthly quota"),) * 6, "provider_quota", True),
    ("http_429_arrearage", "http", (json_error_response(429, "Arrearage", "billing arrearage"),) * 6, "provider_quota", True),
    ("http_429_rate_limit_burst", "http", (json_error_response(429, "rate_limit_exceeded", "slow down"),) * 6, "provider_rate_limit", False),
    ("http_400_range_of_input_length", "http", (json_error_response(400, "InvalidParameter", "Range of input length should be [1, 1000000]", err_type="invalid_request_error"),) * 6, "provider_invalid_request", True),
    ("http_401_unauthorized", "http", (json_error_response(401, "invalid_api_key", "bad key"),) * 6, "provider_authentication", True),
)


class APIFaultCase(unittest.TestCase):
    """One parameterized upstream API / SSE fault-injection cell."""

    family = "api_fault"
    layer = "upstream_llm_transport"

    def __init__(self, cell) -> None:
        super().__init__("runTest")
        self.fault_id, self.mode, self.responses, self.expected_kind, self.expected_non_transient = cell

    def id(self) -> str:
        return f"api_fault.{self.fault_id}"

    def __str__(self) -> str:
        return self.id()

    def shortDescription(self) -> str | None:
        return None

    def runTest(self) -> None:  # noqa: N802
        default_resp = self.responses[-1] if (self.mode != "stream" and self.responses) else None
        with SSEFaultServer(list(self.responses), default_response=default_resp) as server:
            client = ModPortModelClient(base_url=server.base_url, api_key="sk-matrix", default_timeout=5.0)
            if self.mode == "stream":
                resp = client.complete_turn([{"role": "user", "content": "ping"}], [], model="openai/deepseek-v4-flash-0731")
                self.assertEqual("ok", resp.text)
            else:
                with patch("dispatcher_sdk.agents.model_client.time.sleep", return_value=None):
                    with self.assertRaises(AdapterError) as ctx:
                        client.complete_turn([{"role": "user", "content": "ping"}], [], model="openai/deepseek-v4-flash-0731")
                kind = provider_failure_kind(ctx.exception)
                self.assertEqual(self.expected_kind, kind)
                self.assertEqual(self.expected_non_transient, is_non_transient_provider_failure(kind, ctx.exception))


def api_fault_suite() -> unittest.TestSuite:
    """Return parameterized upstream LLM API fault-injection matrix cells."""
    return unittest.TestSuite([APIFaultCase(cell) for cell in API_FAULT_CELLS])
