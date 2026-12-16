"""Tests for Supervisor chat image attachments, multimodal LLM wire formatting, and red-alert error classification."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from dispatcher_sdk.agents.model_client import ModelTurnResponse, StdlibSSEClient
from dispatcher_sdk.core.errors import AdapterError
from fastapi.testclient import TestClient

from modport.agent_runtime import build_agent_app
from modport.desktop_model_settings import ModelSettingsStore
from modport.desktop_service import DesktopApplication
from modport.desktop_state import DesktopState, MAX_CHAT_IMAGE_BYTES
from modport.desktop_supervisor import process_queued_desktop_chat
from modport.opencode_provider import (
    ModPortModelClient,
    bind_chat_multimodal_context,
    is_multimodal_unsupported_error,
)
from modport.ui_server import create_app
from modport.ui_server.schemas import ChatAttachmentResponse, ChatResponse, RunDetail
from modport.web_data import ProgressStore

# Minimal valid 1x1 transparent PNG
_PNG_1X1_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)
_PNG_1X1_B64 = base64.b64encode(_PNG_1X1_BYTES).decode("ascii")


class _InertOperations:
    def submit(self, request, *, run_dir, run_id, model_policy):
        from modport.contracts import FORMAT_VERSION
        from modport.sdk_compat import SDK_VERSION
        from modport.workflow import WORKFLOW_VERSION

        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        header = {
            "format_version": FORMAT_VERSION,
            "run_id": run_id,
            "run_dir": str(run_dir.resolve()),
            "started_at": time.time(),
            "sdk_identity": {"source_version": SDK_VERSION},
            "definition": {"workflow_version": WORKFLOW_VERSION},
            "request": request.to_dict(),
            "model_policy": model_policy,
        }
        (run_dir / "run.json").write_text(json.dumps(header), encoding="utf-8")

        class _FakeRun:
            snapshot = {
                "run_id": run_id,
                "state": "running",
                "generation": 1,
                "revision": 1,
                "tasks": {},
                "waits": {},
                "application_state": {"acceptance_status": "unverified"},
            }

        return _FakeRun()


class _InertSupervisor:
    def check(self) -> tuple[bool, str]:
        return True, "systemd persistent service supervision is available"

    def launch(self, instance_id: str, *, environment: dict[str, str]) -> None:
        del instance_id, environment

    def suppress_watchdog(self, instance_id: str, *, reason: str) -> None:
        del instance_id, reason


class SupervisorMultimodalChatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name) / "desktop-data"
        self.token = "c" * 64
        self.application = DesktopApplication(
            self.root,
            operations=_InertOperations(),
            supervisor=_InertSupervisor(),
        )

    def tearDown(self) -> None:
        self.application.remote_monitor.stop()
        self.application.github.close()
        self.tempdir.cleanup()

    def _create_sample_run(self) -> str:
        initial = ModelSettingsStore(self.root).read()
        with patch.object(self.application, "environment", return_value={"ready": True, "checks": []}):
            created = self.application.request(
                "POST",
                "/api/runs",
                {
                    "operation_id": uuid.uuid4().hex,
                    "project_name": "Vision Mod",
                    "source_repository": "https://github.com/example/vision-mod",
                    "source_minecraft": "1.20.1",
                    "target_minecraft": "26.1",
                    "max_seconds": 3600,
                    "max_tokens": 200000,
                    "model_config": initial["model_config"],
                },
            )
        return created["id"]

    def test_chat_image_upload_validation_storage_and_dual_mode_fetch(self) -> None:
        run_id = self._create_sample_run()
        desktop_app = create_app(
            mode="desktop",
            application=self.application,
            token=self.token,
            expected_host="testserver",
        )
        headers = {"Authorization": f"Bearer {self.token}", "Accept-Language": "zh-CN"}

        with TestClient(desktop_app) as dclient:
            # Spoofed non-image bytes must be rejected
            bad_magic = dclient.post(
                f"/api/runs/{run_id}/chat",
                headers=headers,
                json={
                    "message": "look",
                    "images": [
                        {
                            "name": "fake.png",
                            "mime_type": "image/png",
                            "data_base64": base64.b64encode(b"<svg>not a png</svg>").decode("ascii"),
                        }
                    ],
                },
            )
            self.assertEqual(bad_magic.status_code, 400)

            # More than 4 images must be rejected
            too_many = dclient.post(
                f"/api/runs/{run_id}/chat",
                headers=headers,
                json={
                    "message": "",
                    "images": [
                        {"name": f"img-{i}.png", "mime_type": "image/png", "data_base64": _PNG_1X1_B64}
                        for i in range(5)
                    ],
                },
            )
            self.assertEqual(too_many.status_code, 400)

            # Empty text with no images must still be rejected
            empty_msg = dclient.post(
                f"/api/runs/{run_id}/chat",
                headers=headers,
                json={"message": "   ", "images": []},
            )
            self.assertEqual(empty_msg.status_code, 400)

            # Image-only message with valid PNG succeeds
            ok_resp = dclient.post(
                f"/api/runs/{run_id}/chat",
                headers=headers,
                json={
                    "message": "",
                    "images": [
                        {
                            "name": "gui-bug.png",
                            "mime_type": "image/png",
                            "data_base64": _PNG_1X1_B64,
                        }
                    ],
                },
            )
            self.assertEqual(ok_resp.status_code, 200)
            parsed_chat = ChatResponse.model_validate(ok_resp.json())
            self.assertEqual(parsed_chat.content, "")
            self.assertEqual(len(parsed_chat.attachments), 1)
            att = parsed_chat.attachments[0]
            self.assertEqual(att.name, "gui-bug.png")
            self.assertEqual(att.mime_type, "image/png")
            self.assertEqual(att.size_bytes, len(_PNG_1X1_BYTES))

            # Attachment persisted privately under run_dir/chat-attachments/
            stored_file = self.application.state.run_dir(run_id) / "chat-attachments" / f"{att.id}.png"
            self.assertTrue(stored_file.is_file())
            self.assertEqual(stored_file.read_bytes(), _PNG_1X1_BYTES)

            # RunDetail exposes lightweight metadata (no raw base64)
            detail_resp = dclient.get(f"/api/runs/{run_id}", headers=headers)
            self.assertEqual(detail_resp.status_code, 200)
            detail = RunDetail.model_validate(detail_resp.json())
            self.assertEqual(len(detail.messages), 1)
            self.assertEqual(len(detail.messages[0].attachments), 1)
            self.assertEqual(detail.messages[0].attachments[0].id, att.id)

            # Desktop GET attachment returns JSON data_url
            att_resp = dclient.get(f"/api/runs/{run_id}/chat-attachments/{att.id}", headers=headers)
            self.assertEqual(att_resp.status_code, 200)
            att_doc = ChatAttachmentResponse.model_validate(att_resp.json())
            self.assertEqual(att_doc.data_url, f"data:image/png;base64,{_PNG_1X1_B64}")

            # Unknown or invalid attachment IDs return 404
            self.assertEqual(
                dclient.get(f"/api/runs/{run_id}/chat-attachments/{'0' * 32}", headers=headers).status_code,
                404,
            )
            self.assertEqual(
                dclient.get(f"/api/runs/{run_id}/chat-attachments/not-valid-hex", headers=headers).status_code,
                404,
            )

        # Oversized single image (> 5 MiB) rejected directly at state layer without writing files
        oversized = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * (MAX_CHAT_IMAGE_BYTES + 16)).decode("ascii")
        with self.assertRaisesRegex(ValueError, "5 MiB"):
            self.application.state.enqueue_message(
                run_id,
                "huge",
                images=[{"name": "huge.png", "mime_type": "image/png", "data_base64": oversized}],
            )

        # Read-only Web mode can view message attachment metadata and fetch the image safely
        web_app = create_app(
            mode="web",
            store=ProgressStore(self.application.state.instances),
            password="MP-1111-2222-3333",
            serve_static=False,
        )
        with TestClient(web_app) as wclient:
            self.assertEqual(wclient.post("/api/login", json={"password": "MP-1111-2222-3333"}).status_code, 200)
            runs = wclient.get("/api/runs").json()["runs"]
            web_run_id = runs[0]["id"]
            web_detail = RunDetail.model_validate(wclient.get(f"/api/runs/{web_run_id}").json())
            self.assertEqual(len(web_detail.messages[0].attachments), 1)
            web_att = ChatAttachmentResponse.model_validate(
                wclient.get(f"/api/runs/{web_run_id}/chat-attachments/{att.id}").json()
            )
            self.assertEqual(web_att.data_url, f"data:image/png;base64,{_PNG_1X1_B64}")

    def test_multimodal_unsupported_error_classifier(self) -> None:
        positive_errors = [
            AdapterError(
                'LLM HTTP 400: {"error":{"message":"Failed to deserialize: unknown variant `image_url`, expected `text`"}}',
                code="llm_http_error",
            ),
            AdapterError(
                'LLM HTTP 400: {"error":{"message":"Invalid content type. image_url is only supported by certain models.","type":"invalid_request_error"}}',
                code="llm_http_error",
            ),
            AdapterError(
                'LLM HTTP 400: {"error":{"message":"model deepseek-chat does not support vision"}}',
                code="llm_http_error",
            ),
            AdapterError(
                'LLM HTTP 404: {"error":{"message":"No endpoints found that support image input"}}',
                code="llm_http_error",
            ),
            AdapterError(
                'LLM HTTP 400: {"error":{"message":"当前模型不支持图片输入，请切换视觉模型"}}',
                code="llm_http_error",
            ),
            AdapterError(
                'LLM HTTP 400: {"error":{"message":"messages.1.content: Input should be a valid string"}}',
                code="llm_http_error",
            ),
            AdapterError(
                'LLM HTTP 400: {"error":{"type":"invalid_request_error","message":"unsupported content block type: image"}}',
                code="llm_http_error",
            ),
        ]
        for err in positive_errors:
            with self.subTest(msg=str(err)):
                self.assertTrue(is_multimodal_unsupported_error(err, has_images=True))
                self.assertFalse(is_multimodal_unsupported_error(err, has_images=False))

        # Explicit multimodal_unsupported code is recognized even without has_images flag
        tagged = AdapterError("upstream rejected image", code="multimodal_unsupported")
        self.assertTrue(is_multimodal_unsupported_error(tagged, has_images=False))

        negative_errors = [
            AdapterError('LLM HTTP 401: {"error":{"code":"invalid_api_key","message":"Invalid API key"}}', code="llm_http_error"),
            AdapterError('LLM HTTP 402: {"error":{"code":"insufficient_quota","message":"quota exceeded"}}', code="llm_http_error"),
            AdapterError('LLM HTTP 429: {"error":{"code":"rate_limit_exceeded","message":"Too many requests"}}', code="llm_http_error"),
            AdapterError('LLM HTTP 503: {"error":{"message":"Service temporarily unavailable"}}', code="llm_http_error"),
            AdapterError('LLM HTTP 400: {"error":{"code":"context_length_exceeded","message":"maximum context length exceeded"}}', code="llm_http_error"),
            AdapterError('LLM HTTP 400: {"error":{"message":"image exceeds 5 MB maximum image size"}}', code="llm_http_error"),
        ]
        for err in negative_errors:
            with self.subTest(neg=str(err)):
                self.assertFalse(is_multimodal_unsupported_error(err, has_images=True))

    def test_model_client_injects_openai_and_anthropic_image_blocks_and_tags_multimodal_error(self) -> None:
        providers_env = json.dumps([
            {
                "id": "openai",
                "name": "OpenAI",
                "api_type": "openai",
                "base_url": "https://api.openai.com/v1",
                "models": [
                    {
                        "id": "gpt-5.4",
                        "context_window": 272000,
                        "max_output_tokens": 32000,
                        "reasoning_efforts": ["high"],
                    }
                ],
            },
            {
                "id": "anthropic",
                "name": "Anthropic",
                "api_type": "anthropic",
                "base_url": "https://api.anthropic.com/v1",
                "models": [
                    {
                        "id": "claude-sonnet-4-6",
                        "context_window": 200000,
                        "max_output_tokens": 32000,
                        "reasoning_efforts": ["high"],
                    }
                ],
            },
        ])
        captured: list[tuple[str, list[dict]]] = []

        def _fake_complete(self_client, messages, tools, **kwargs):
            del self_client, tools
            captured.append((kwargs["model"], list(messages)))
            return ModelTurnResponse(text="I see the screenshot.")

        client = ModPortModelClient()
        sample_msgs = [
            {"role": "system", "content": "You are supervisor."},
            {"role": "user", "content": '{"desktop_chat": true, "message": "check screenshot"}'},
        ]
        sample_img = [{"id": "a" * 32, "name": "ui.png", "mime_type": "image/png", "base64": _PNG_1X1_B64}]

        with patch.dict(os.environ, {"MODPORT_DESKTOP_PROVIDER_CONFIG": providers_env, "OPENAI_API_KEY": "k1", "ANTHROPIC_API_KEY": "k2"}, clear=False):
            with patch.object(StdlibSSEClient, "complete_turn", autospec=True, side_effect=_fake_complete):
                with bind_chat_multimodal_context(images=sample_img):
                    client.complete_turn(sample_msgs, (), model="openai/gpt-5.4", reasoning="high")
                    client.complete_turn(sample_msgs, (), model="anthropic/claude-sonnet-4-6", reasoning="high")

            self.assertEqual(len(captured), 2)
            # OpenAI format
            oai_model, oai_msgs = captured[0]
            self.assertEqual(oai_model, "openai/gpt-5.4")
            self.assertIsInstance(oai_msgs[1]["content"], list)
            self.assertEqual(oai_msgs[1]["content"][0]["type"], "text")
            self.assertEqual(oai_msgs[1]["content"][1]["type"], "image_url")
            self.assertEqual(
                oai_msgs[1]["content"][1]["image_url"]["url"],
                f"data:image/png;base64,{_PNG_1X1_B64}",
            )

            # Anthropic format
            ant_model, ant_msgs = captured[1]
            self.assertEqual(ant_model, "anthropic/claude-sonnet-4-6")
            self.assertIsInstance(ant_msgs[1]["content"], list)
            self.assertEqual(ant_msgs[1]["content"][0]["type"], "text")
            self.assertEqual(ant_msgs[1]["content"][1]["type"], "image")
            self.assertEqual(
                ant_msgs[1]["content"][1]["source"],
                {"type": "base64", "media_type": "image/png", "data": _PNG_1X1_B64},
            )

            # Multimodal rejection is tagged with code="multimodal_unsupported"
            with patch.object(
                StdlibSSEClient,
                "complete_turn",
                autospec=True,
                side_effect=AdapterError(
                    'LLM HTTP 400: {"error":{"message":"unknown variant `image_url`, expected `text`"}}',
                    code="llm_http_error",
                ),
            ):
                with bind_chat_multimodal_context(images=sample_img):
                    with self.assertRaises(AdapterError) as ctx:
                        client.complete_turn(sample_msgs, (), model="openai/gpt-5.4", reasoning="high")
            self.assertEqual(ctx.exception.code, "multimodal_unsupported")

    def test_end_to_end_supervisor_chat_multimodal_alert_and_live_settings_model_switch(self) -> None:
        run_id = self._create_sample_run()
        run_root = self.application.state.run_dir(run_id)
        header = json.loads((run_root / "run.json").read_text(encoding="utf-8"))
        snapshot = {"run_id": run_id, "state": "running", "revision": 1, "tasks": {}, "application_state": {}}

        settings_store = ModelSettingsStore(self.root)
        settings_store.save({
            "providers": [
                {
                    "id": "bailian",
                    "name": "Bailian",
                    "api_type": "openai-compatible",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "api_key": "sk-test-bailian",
                    "models": [
                        {
                            "id": "deepseek-text-only",
                            "context_window": 128000,
                            "max_output_tokens": 16000,
                            "reasoning_efforts": ["high"],
                        }
                    ],
                },
                {
                    "id": "openai",
                    "name": "OpenAI",
                    "api_type": "openai",
                    "base_url": "https://api.openai.com/v1",
                    "api_key": "sk-test-openai",
                    "models": [
                        {
                            "id": "gpt-5.4",
                            "context_window": 272000,
                            "max_output_tokens": 32000,
                            "reasoning_efforts": ["high"],
                        }
                    ],
                },
            ],
            "model_config": {
                "default": {"model": "bailian/deepseek-text-only", "reasoning_effort": "high"},
                "roles": {
                    "supervisor": {
                        "model": "bailian/deepseek-text-only",
                        "reasoning_effort": "high",
                        "fallback": {"model": "openai/gpt-5.4", "reasoning_effort": "high"},
                    }
                },
                "stages": {},
            },
        })
        saved_policy = settings_store.read()["model_config"]
        header["model_policy"] = saved_policy
        (run_root / "run.json").write_text(json.dumps(header), encoding="utf-8")

        seen_calls: list[tuple[str, list[dict]]] = []

        def _mock_sse_turn(self_client, messages, tools, **kwargs):
            del self_client, tools
            model_name = kwargs["model"]
            seen_calls.append((model_name, list(messages)))
            if "deepseek-text-only" in model_name:
                raise AdapterError(
                    'LLM HTTP 400: {"error":{"message":"unknown variant `image_url`, expected `text`"}}',
                    code="llm_http_error",
                )
            return ModelTurnResponse(text="已查看截图，GUI 按钮坐标偏移了 12px。")

        env_overlay = {
            **settings_store.runtime_environment(),
            "MODPORT_DATA_ROOT": str(self.root),
        }
        with patch.dict(os.environ, env_overlay, clear=False):
            with build_agent_app(run_root, model_policy=saved_policy, start_triggers=False) as app:
                from dispatcher_sdk import BudgetSpec

                app.budget.initialize_scope(
                    scope_id=f"run:{run_id}",
                    root_run_id=run_id,
                    configured=BudgetSpec(seconds=3600, tokens=200000, agent_calls=16),
                )
                # 1. Send image while Supervisor uses text-only model -> fails fast with multimodal_unsupported
                self.application.state.enqueue_message(
                    run_id,
                    "帮我看一下这个界面错位",
                    images=[{"name": "gui.png", "mime_type": "image/png", "data_base64": _PNG_1X1_B64}],
                )
                with patch.object(StdlibSSEClient, "complete_turn", autospec=True, side_effect=_mock_sse_turn):
                    ok1 = process_queued_desktop_chat(app, header, snapshot)
                self.assertFalse(ok1)
                # Fast-failed without silently falling back to fallback model
                self.assertEqual(len(seen_calls), 1)
                self.assertIn("deepseek-text-only", seen_calls[0][0])

                msgs1 = self.application.state.messages(run_id)
                self.assertEqual(len(msgs1), 2)
                self.assertEqual(msgs1[0]["role"], "user")
                self.assertEqual(len(msgs1[0]["attachments"]), 1)
                self.assertEqual(msgs1[1]["role"], "supervisor")
                self.assertEqual(msgs1[1]["state"], "failed")
                self.assertEqual(msgs1[1]["error_code"], "multimodal_unsupported")
                self.assertEqual(msgs1[1]["error_model"], "bailian/deepseek-text-only")

                # 2. User switches Supervisor model in Settings to vision-capable openai/gpt-5.4
                cur = settings_store.read()
                settings_store.save({
                    "providers": [
                        {k: v for k, v in p.items() if k != "api_key_configured"}
                        for p in cur["providers"]
                    ],
                    "model_config": {
                        **cur["model_config"],
                        "roles": {
                            "supervisor": {"model": "openai/gpt-5.4", "reasoning_effort": "high"},
                        },
                    },
                })

                # 3. User resends screenshot on the SAME active run -> picks up new model immediately and succeeds
                self.application.state.enqueue_message(
                    run_id,
                    "切换模型后再看这张图",
                    images=[{"name": "gui2.png", "mime_type": "image/png", "data_base64": _PNG_1X1_B64}],
                )
                with patch.object(StdlibSSEClient, "complete_turn", autospec=True, side_effect=_mock_sse_turn):
                    ok2 = process_queued_desktop_chat(app, header, snapshot)
                self.assertTrue(ok2)
                self.assertEqual(len(seen_calls), 2)
                self.assertEqual(seen_calls[1][0], "openai/gpt-5.4")
                user_blocks = seen_calls[1][1][1]["content"]
                self.assertIsInstance(user_blocks, list)
                self.assertTrue(any(b.get("type") == "image_url" for b in user_blocks))

                msgs2 = self.application.state.messages(run_id)
                self.assertEqual(len(msgs2), 4)
                self.assertEqual(msgs2[3]["state"], "completed")
                self.assertIn("GUI 按钮坐标偏移了 12px", msgs2[3]["content"])
                self.assertNotIn("error_code", msgs2[3])


if __name__ == "__main__":
    unittest.main()
