"""Tests for the unified dual-mode FastAPI + Uvicorn + SSE ui_server."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import uuid

from fastapi.testclient import TestClient

from modport.desktop_model_settings import ModelSettingsStore
from modport.desktop_service import DesktopApplication, DesktopServer
from modport.ui_server import (
    DESKTOP_CAPABILITIES,
    WEB_CAPABILITIES,
    UvicornServerHandle,
    create_app,
    export_unified_openapi_schema,
)
from modport.ui_server.schemas import (
    BootstrapResponse,
    InvocationDetailResponse,
    RunArtifactResponse,
    RunDetail,
    RunListResponse,
)
from modport.web_data import ProgressStore


class _InertOperations:
    def __init__(self) -> None:
        self.submissions: list[tuple[Path, object, str]] = []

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
        self.submissions.append((run_dir, request, run_id))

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

    def cancel(self, run_dir, run_id):
        class _Cancelled:
            snapshot = {
                "run_id": run_id,
                "state": "cancelled",
                "generation": 1,
                "revision": 2,
                "tasks": {},
                "waits": {},
                "application_state": {"acceptance_status": "unverified"},
            }

        return _Cancelled()


class _InertSupervisor:
    def check(self) -> tuple[bool, str]:
        return True, "systemd persistent service supervision is available"

    def launch(self, instance_id: str, *, environment: dict[str, str]) -> None:
        del instance_id, environment

    def suppress_watchdog(self, instance_id: str, *, reason: str) -> None:
        del instance_id, reason


class UnifiedUiServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name) / "desktop-data"
        self.token = "b" * 64
        self.operations = _InertOperations()
        self.supervisor = _InertSupervisor()
        self.application = DesktopApplication(
            self.root,
            operations=self.operations,
            supervisor=self.supervisor,
        )

    def tearDown(self) -> None:
        self.application.remote_monitor.stop()
        self.application.github.close()
        self.tempdir.cleanup()

    def _create_sample_run(self, project_name: str = "Sample Mod") -> str:
        initial = ModelSettingsStore(self.root).read()
        with patch.object(self.application, "environment", return_value={"ready": True, "checks": []}):
            created = self.application.request(
                "POST",
                "/api/runs",
                {
                    "operation_id": uuid.uuid4().hex,
                    "project_name": project_name,
                    "source_repository": "https://github.com/example/sample",
                    "source_minecraft": "1.20.1",
                    "target_minecraft": "26.1",
                    "max_seconds": 3600,
                    "max_tokens": 200000,
                    "model_config": initial["model_config"],
                },
            )
        return created["id"]

    def test_physical_route_isolation_and_capabilities_between_desktop_and_web(self) -> None:
        desktop_app = create_app(
            mode="desktop",
            application=self.application,
            token=self.token,
            expected_host="testserver",
        )
        web_app = create_app(
            mode="web",
            store=ProgressStore(self.application.state.instances),
            password="MP-1234-5678-9012",
            serve_static=False,
        )

        from modport.ui_server.app import iter_api_routes

        desktop_paths = {r.path for r in iter_api_routes(desktop_app.routes)}
        web_paths = {r.path for r in iter_api_routes(web_app.routes)}
        for desktop_only in (
            "/api/model-settings",
            "/api/model-settings/probe",
            "/api/budget-settings",
            "/api/billing-settings",
            "/api/billing-settings/fetch-prices",
            "/api/preferences",
            "/api/usage-summary",
            "/api/remote-monitor",
            "/api/cache/prune",
            "/api/local-source",
            "/api/local-java",
            "/api/local-instances",
            "/api/repository",
            "/api/setup",
            "/api/setup/java",
            "/api/setup/java/start",
            "/api/setup/java/cancel",
            "/api/setup/java/clear-custom",
            "/api/setup/instances/clear-custom",
            "/api/runs/{run_id}/chat",
            "/api/runs/{run_id}/cancel",
            "/api/github/status",
            "/api/wiki/contributions",
        ):
            self.assertIn(desktop_only, desktop_paths)
            self.assertNotIn(desktop_only, web_paths)

        with TestClient(desktop_app) as dclient:
            # Unauthenticated desktop bootstrap fails with 401
            self.assertEqual(dclient.get("/api/bootstrap").status_code, 401)
            resp = dclient.get(
                "/api/bootstrap",
                headers={"Authorization": f"Bearer {self.token}", "Accept-Language": "zh-CN"},
            )
            self.assertEqual(resp.status_code, 200)
            parsed = BootstrapResponse.model_validate(resp.json())
            self.assertEqual(parsed.mode, "desktop")
            self.assertEqual(parsed.auth_state, "authenticated")
            self.assertEqual(parsed.capabilities.model_dump(), DESKTOP_CAPABILITIES)

        with TestClient(web_app) as wclient:
            # Unauthenticated web bootstrap returns login_required without leaking data
            unauth = wclient.get("/api/bootstrap")
            self.assertEqual(unauth.status_code, 200)
            unauth_parsed = BootstrapResponse.model_validate(unauth.json())
            self.assertEqual(unauth_parsed.mode, "web")
            self.assertEqual(unauth_parsed.auth_state, "login_required")
            self.assertEqual(unauth_parsed.capabilities.model_dump(), WEB_CAPABILITIES)
            self.assertEqual(unauth_parsed.recent_runs, [])
            self.assertIsNone(unauth_parsed.data_root)
            self.assertIsNone(unauth_parsed.model_config_data)

            # Temporary password clipboard wrapper accepted on login
            login = wclient.post(
                "/api/login",
                json={"password": "`MP-1234-5678-9012`\n"},
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(login.status_code, 200)
            auth_boot = wclient.get("/api/bootstrap")
            self.assertEqual(auth_boot.status_code, 200)
            auth_parsed = BootstrapResponse.model_validate(auth_boot.json())
            self.assertEqual(auth_parsed.auth_state, "authenticated")
            self.assertTrue(auth_parsed.capabilities.rework_run)
            self.assertTrue(auth_parsed.capabilities.view_artifacts)
            self.assertTrue(auth_parsed.capabilities.view_messages)
            self.assertFalse(auth_parsed.capabilities.create_run)
            self.assertFalse(auth_parsed.capabilities.chat_supervisor)
            self.assertFalse(auth_parsed.capabilities.cancel_run)
            self.assertFalse(auth_parsed.capabilities.configure_providers)

            # Desktop-only mutation and sensitive routes remain unreachable in web mode
            self.assertEqual(wclient.get("/api/model-settings").status_code, 404)
            self.assertEqual(wclient.get("/api/github/status").status_code, 404)
            self.assertEqual(wclient.post("/api/runs", json={}).status_code, 405)
            self.assertEqual(wclient.post("/api/runs/demo/chat", json={"message": "hi"}).status_code, 405)
            self.assertEqual(wclient.post("/api/runs/demo/cancel", json={"confirmed": True}).status_code, 405)
            self.assertEqual(wclient.post("/api/local-source", json={"path": "/tmp"}).status_code, 405)
            self.assertEqual(wclient.post("/api/local-java", json={"path": "/tmp"}).status_code, 405)
            self.assertEqual(wclient.post("/api/local-instances", json={"path": "/tmp"}).status_code, 405)
            self.assertEqual(wclient.get("/api/setup/java").status_code, 404)
            self.assertEqual(wclient.post("/api/setup/java/start", json={"scope": "modport"}).status_code, 405)
            self.assertEqual(wclient.post("/api/setup/java/cancel", json={}).status_code, 405)
            self.assertEqual(wclient.post("/api/setup/java/clear-custom", json={}).status_code, 405)
            self.assertEqual(wclient.post("/api/setup/instances/clear-custom", json={}).status_code, 405)

    def test_desktop_run_projection_artifact_and_sse_streaming(self) -> None:
        run_id = self._create_sample_run("Foundry Demo")
        art_dir = self.application.state.run_dir(run_id) / "artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "manifest-alignment-report.json").write_text(
            json.dumps({"status": "passed", "summary": "aligned", "secret": "sk-secret-token-1234567890"}),
            encoding="utf-8",
        )

        desktop_app = create_app(
            mode="desktop",
            application=self.application,
            token=self.token,
            expected_host="testserver",
            sse_poll_interval=0.05,
            sse_keepalive_interval=0.12,
        )
        headers = {"Authorization": f"Bearer {self.token}", "Accept-Language": "zh-CN"}
        with TestClient(desktop_app) as client:
            runs_resp = client.get("/api/runs", headers=headers)
            self.assertEqual(runs_resp.status_code, 200)
            RunListResponse.model_validate(runs_resp.json())

            detail_resp = client.get(f"/api/runs/{run_id}", headers=headers)
            self.assertEqual(detail_resp.status_code, 200)
            detail = RunDetail.model_validate(detail_resp.json())
            self.assertEqual(detail.id, run_id)
            self.assertEqual(detail.project_name, "Foundry Demo")

            art_resp = client.get(f"/api/runs/{run_id}/artifact/manifest-alignment-report.json", headers=headers)
            self.assertEqual(art_resp.status_code, 200)
            art = RunArtifactResponse.model_validate(art_resp.json())
            self.assertNotIn("sk-secret-token-1234567890", art.content)

            # Unknown run SSE returns 404 before streaming
            self.assertEqual(
                client.get("/api/runs/desktop-" + "0" * 32 + "/events", headers=headers).status_code,
                404,
            )

        # Real live loopback SSE test: initial snapshot + change-triggered update + keepalive
        server = UvicornServerHandle(desktop_app, "127.0.0.1", 0)
        desktop_app.state.desktop_auth._expected_host = f"127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            import httpx

            frames: list[tuple[str, str]] = []
            keepalives = 0
            mutated = False
            with httpx.Client(timeout=5.0) as hc:
                with hc.stream(
                    "GET",
                    f"http://127.0.0.1:{server.server_port}/api/runs/{run_id}/events",
                    headers={"Authorization": f"Bearer {self.token}"},
                ) as resp:
                    self.assertEqual(resp.status_code, 200)
                    self.assertIn("text/event-stream", resp.headers.get("content-type", ""))
                    current_event = ""
                    for line in resp.iter_lines():
                        if line == ": keepalive":
                            keepalives += 1
                            if not mutated:
                                mutated = True
                                self.application.state.enqueue_message(run_id, "Check status")
                        elif line.startswith("event: "):
                            current_event = line[len("event: "):]
                        elif line.startswith("data: "):
                            frames.append((current_event, line[len("data: "):]))
                            if len(frames) >= 2:
                                break
            self.assertGreaterEqual(len(frames), 2)
            self.assertEqual(frames[0][0], "run_snapshot")
            self.assertEqual(frames[1][0], "run_snapshot")
            first_doc = json.loads(frames[0][1])
            second_doc = json.loads(frames[1][1])
            self.assertEqual(len(first_doc["messages"]), 0)
            self.assertEqual(len(second_doc["messages"]), 1)
            self.assertGreaterEqual(keepalives, 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    def test_web_mode_readonly_messages_and_redacted_artifact_viewer(self) -> None:
        run_id = self._create_sample_run("Remote Observed Mod")
        self.application.state.enqueue_message(run_id, "Explain blocker in /root/secret/file.java")
        art_dir = self.application.state.run_dir(run_id) / "artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "manifest-alignment-report.json").write_text(
            json.dumps(
                {
                    "status": "passed",
                    "summary": "checked /root/private/workspace",
                    "secret": "sk-remote-secret-999999999999",
                }
            ),
            encoding="utf-8",
        )

        store = ProgressStore(self.application.state.instances)
        web_app = create_app(mode="web", store=store, password="remote-view-password", serve_static=False)
        with TestClient(web_app) as client:
            self.assertEqual(client.post("/api/login", json={"password": "remote-view-password"}).status_code, 200)
            runs = client.get("/api/runs").json()["runs"]
            self.assertEqual(len(runs), 1)
            web_run_id = runs[0]["id"]
            self.assertEqual(runs[0]["project_name"], "Remote Observed Mod")
            self.assertEqual(runs[0]["message_count"], 1)

            detail = client.get(f"/api/runs/{web_run_id}").json()
            parsed_detail = RunDetail.model_validate(detail)
            self.assertEqual(parsed_detail.project_name, "Remote Observed Mod")
            self.assertIsNone(parsed_detail.workspace)
            self.assertEqual(len(parsed_detail.messages), 1)
            self.assertNotIn("/root/secret/file.java", parsed_detail.messages[0].content)

            art_resp = client.get(f"/api/runs/{web_run_id}/artifact/manifest-alignment-report.json")
            self.assertEqual(art_resp.status_code, 200)
            art = RunArtifactResponse.model_validate(art_resp.json())
            self.assertNotIn("sk-remote-secret-999999999999", art.content)
            self.assertNotIn("/root/private/workspace", art.content)
            self.assertEqual(client.get(f"/api/runs/{web_run_id}/artifact/run.json").status_code, 404)

    def test_invocations_scoped_readonly_desktop_and_web(self) -> None:
        from modport.invocation_details import read_invocations

        identifier = self._create_sample_run()
        root = self.application.state.run_dir(identifier)
        run_id = json.loads((root / "run.json").read_text())["run_id"]
        ticket = "root/converge:work/coder[u]"
        incident = {
            "kind": "branch_fault", "ticket_id": "root/environment", "rev": 1, "attempt": 2,
            "error": {"original_error": {"type": "Build", "error_code": "BUILD", "message": "Compile failed",
                                         "details": {"log_excerpt": r"at C:\private\build.log"}}},
            "nested": {"api_key": "do-not-show", "authorization": "Bearer very-secret"},
        }
        row = {
            "run_id": run_id, "invocation_id": "supervisor-123", "request_id": "inv-456", "agent": "supervisor",
            "state": "succeeded", "created_at": 10, "updated_at": 14, "metadata_json": "{}",
            "input_json": json.dumps(incident),
            "output_json": json.dumps({"action": "escalate", "reason": "Review /home/private/build.log",
                                       "report": "z" * 20000}), "error_json": None,
        }
        review = dict(row, invocation_id="review-1", request_id=f"wf:{run_id}:{ticket}:e2:v1:a1",
                      agent="coder", input_json='{"decision_key":"review:r1"}', output_json=None,
                      error_json='{"type":"ProviderError","message":"token=very-secret","details":{"password":"private"}}')
        conn = Mock()

        def execute(sql, params):
            self.assertTrue(sql.startswith("SELECT"))
            self.assertEqual(params[0], run_id)
            if "FROM wf_tickets" in sql:
                return [("root/environment", "environment", None, None), (ticket, "coder", "u", None)]
            if "FROM wf_decisions" in sql:
                found = None
                if params[1] == "review:r1":
                    found = dict(action="rework", target_ticket_id="root/environment", reason="repair", data_json="{}")
                return Mock(fetchone=lambda: found)
            self.assertIn("FROM sdk_invocations WHERE run_id=?", sql)
            if len(params) == 2:
                self.assertIn("AND invocation_id=?", sql)
                return [item for item in [row, review] if item["invocation_id"] == params[1]]
            self.assertIn("LIMIT 40", sql)
            return [row, review]

        conn.execute.side_effect = execute
        desktop = create_app(mode="desktop", application=self.application, token=self.token, expected_host="testserver")
        web = create_app(mode="web", store=ProgressStore(self.application.state.instances), password="remote-view-password")
        with (patch("modport.invocation_details.open_sdk_state_readonly", return_value=conn),
              patch("modport.invocation_details.sdk_state_db_path", return_value=root / "run.json"),
              TestClient(desktop) as local, TestClient(web) as remote):
            events = read_invocations(root, run_id, web=True)
            self.assertEqual([ev["target_task_id"] for ev in events], ["environment", "coder.u"])
            self.assertEqual(events[1]["target_stage_id"], "coder")
            self.assertEqual(events[1]["decision_action"], "rework")
            self.assertNotIn("private", json.dumps(events))
            self.assertNotIn("input_preview", events[0])
            path = f"/api/runs/{identifier}/invocations/supervisor-123"
            self.assertIn(local.get(path).status_code, (401, 403))
            local.headers.update({"Authorization": f"Bearer {self.token}"})
            result = local.get(path)
            self.assertEqual(result.status_code, 200, result.text)
            parsed = InvocationDetailResponse.model_validate(result.json())
            self.assertEqual(parsed.duration_seconds, 4)
            self.assertEqual(parsed.trigger_kind, "branch_fault")
            self.assertEqual(parsed.trigger_error.error_code, "BUILD")
            self.assertEqual(parsed.decision.action, "escalate")
            self.assertIn("/home/private", parsed.decision.reason)
            self.assertNotIn("do-not-show", result.text)
            self.assertLessEqual(len(parsed.output_preview), 12001)
            self.assertEqual(local.get(path.replace("supervisor-123", "absent")).status_code, 404)
            self.assertEqual(local.get(path.replace(identifier, "desktop-" + "0"*32)).status_code, 404)
            self.assertIn(remote.get(path).status_code, (401, 403))
            remote.post("/api/login", json={"password": "remote-view-password"})
            alias = remote.get("/api/runs").json()["runs"][0]["id"]
            path = path.replace(identifier, alias)
            response = remote.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn("private", response.text)
            self.assertNotIn("very-secret", response.text)
            self.assertNotIn("do-not-show", response.text)
            other = remote.get(path.replace("supervisor-123", "review-1"))
            parsed = InvocationDetailResponse.model_validate(other.json())
            self.assertEqual(parsed.decision.target_ticket_id, "root/environment")
            self.assertEqual(parsed.target_task_id, "coder.u")
            self.assertEqual(parsed.invocation_error.error_type, "ProviderError")
            self.assertNotIn("very-secret", other.text)
            self.assertEqual(remote.post(path, json={}).status_code, 405)

            # SDK outputs above the inline threshold are scoped to this invocation.
            outputs = root / "outputs"
            outputs.mkdir(exist_ok=True)
            output = outputs / "supervisor-123.output.json"
            output.write_text(json.dumps({
                "action": "rework", "target": "environment", "targets": ["environment", "coder[u]"],
                "instructions": "repair both", "secret": "never-print",
            }), encoding="utf-8")
            row["output_json"] = json.dumps({"_sdk_offloaded": True, "_sdk_output_file": str(output)})
            row["metadata_json"] = json.dumps({"decision_context": {
                "ticket_id": "root/environment", "kind": "branch_fault",
                "allowed_rework_targets": [{"ticket_id": ticket, "role": "coder", "instance_key": "u"},
                                           {"ticket_id": "root/environment", "role": "environment"}],
            }})
            result = remote.get(path)
            parsed = InvocationDetailResponse.model_validate(result.json())
            self.assertEqual(parsed.decision.target_ticket_ids, ["root/environment", ticket])
            self.assertEqual(parsed.target_task_id, "environment")
            self.assertEqual(parsed.decision.reason, "repair both")
            self.assertNotIn("never-print", result.text)
            row["output_json"] = json.dumps({"_sdk_offloaded": True, "_sdk_output_file": str(root / "run.json")})
            self.assertEqual(remote.get(path).json()["output_preview"], "")

    def test_openapi_export_script_and_schema_completeness(self) -> None:
        schema = export_unified_openapi_schema()
        self.assertIn("paths", schema)
        self.assertIn("components", schema)
        schemas = schema["components"]["schemas"]
        for expected_model in (
            "BootstrapResponse",
            "Capabilities",
            "RunDetail",
            "RunSummary",
            "ChatThreadSummary",
            "RunArtifactResponse",
            "InvocationDetailResponse",
            "InvocationDecision",
            "InvocationTriggerError",
            "InvocationError",
            "CreateRunRequest",
            "ReworkRequest",
            "ModelSettingsResponse",
            "ProviderProbeRequest",
            "SseRunSnapshotEvent",
        ):
            self.assertIn(expected_model, schemas)
        for expected_path in (
            "/api/runs/{run_id}/invocations/{invocation_id}",
            "/api/bootstrap",
            "/api/runs",
            "/api/runs/{run_id}",
            "/api/runs/{run_id}/events",
            "/api/runs/{run_id}/artifact/{filename}",
            "/api/runs/{run_id}/rework",
            "/api/login",
            "/api/logout",
            "/api/model-settings",
            "/api/remote-monitor",
        ):
            self.assertIn(expected_path, schema["paths"])

        out_path = Path(self.tempdir.name) / "openapi.json"
        script = Path(__file__).resolve().parents[1] / "scripts" / "export_openapi.py"
        completed = subprocess.run(
            [sys.executable, str(script), "--output", str(out_path)],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0)
        exported = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(exported["paths"].keys(), schema["paths"].keys())

    def test_sse_signature_tracks_chat_thread_title_updates(self) -> None:
        from modport.ui_server.projection import signature_of_run_detail

        base_detail = {
            "status": "cancelled",
            "messages": [{"id": "m1", "role": "user", "state": "completed", "thread_id": "t1"}],
            "chat_threads": [
                {
                    "thread_id": "t1",
                    "title": "配方注册冲突",
                    "title_source": "fallback",
                    "turn_count": 1,
                    "message_count": 2,
                }
            ],
        }
        updated_detail = {
            **base_detail,
            "chat_threads": [
                {
                    "thread_id": "t1",
                    "title": "修复配方注册表冲突",
                    "title_source": "llm",
                    "turn_count": 1,
                    "message_count": 2,
                }
            ],
        }
        self.assertNotEqual(
            signature_of_run_detail(base_detail),
            signature_of_run_detail(updated_detail),
        )

    def test_model_pricing_catalog_lookup_and_desktop_endpoint(self) -> None:
        from modport.model_pricing import fetch_model_prices

        models_dev_payload = json.dumps(
            {
                "alibaba-cn": {
                    "models": {
                        "deepseek-v4-flash-0731": {
                            "cost": {"input": 0.44, "output": 1.32, "cache_read": 0.044}
                        },
                        "qwen3-coder-flash": {
                            "cost": {
                                "input": 0.144,
                                "output": 0.574,
                                "cache_read": 0.0288,
                                "cache_write": 0.18,
                                "tiers": [
                                    {
                                        "input": 0.216,
                                        "output": 0.861,
                                        "cache_read": 0.0432,
                                        "cache_write": 0.27,
                                        "tier": {"type": "context", "size": 32000},
                                    },
                                    {
                                        "input": 0.359,
                                        "output": 1.434,
                                        "cache_read": 0.0718,
                                        "cache_write": 0.44875,
                                        "tier": {"type": "context", "size": 128001},
                                    },
                                ],
                            }
                        },
                    }
                },
                "merge-gateway": {
                    "models": {
                        "qwen/qwen3-coder-plus": {
                            "cost": {"input": 0.574, "output": 2.294}
                        }
                    }
                },
                "google": {
                    "models": {
                        "gemini-legacy-over200k": {
                            "cost": {
                                "input": 1.25,
                                "output": 10.0,
                                "cache_read": 0.125,
                                "context_over_200k": {"input": 2.5, "output": 15.0, "cache_read": 0.25},
                            }
                        }
                    }
                },
                "anthropic": {
                    "models": {
                        "claude-sonnet-4-6": {
                            "cost": {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75}
                        }
                    }
                },
            }
        ).encode("utf-8")
        openrouter_payload = json.dumps(
            {
                "data": [
                    {
                        "id": "openrouter/auto",
                        "pricing": {"prompt": "-1", "completion": "-1"},
                    },
                    {
                        "id": "openai/gpt-6.3-astra",
                        "pricing": {
                            "prompt": "0.000008",
                            "completion": "0.00004",
                            "input_cache_read": "0.0000004",
                            "input_cache_write": "0.00001",
                            "overrides": [
                                {
                                    "utc_days": ["monday"],
                                    "utc_start": 0,
                                    "utc_end": 100,
                                    "prompt": "0.000004",
                                    "completion": "0.00002",
                                },
                                {
                                    "min_prompt_tokens": 272000,
                                    "prompt": "0.000016",
                                    "completion": "0.00006",
                                    "input_cache_read": "0.0000008",
                                },
                            ],
                        },
                    },
                    {
                        "id": "minimax/minimax-m3.1-flash",
                        "pricing": {
                            "prompt": "0.000000075",
                            "completion": "0.0000003",
                            "input_cache_read": "0.0000000075",
                            "overrides": [
                                {
                                    "utc_start": 1500,
                                    "utc_end": 100,
                                    "prompt": "0.000000075",
                                    "completion": "0.0000003",
                                    "input_cache_read": "0.0000000075",
                                },
                                {
                                    "utc_start": 100,
                                    "utc_end": 1500,
                                    "prompt": "0.00000015",
                                    "completion": "0.0000006",
                                    "input_cache_read": "0.000000015",
                                },
                            ],
                        },
                    },
                ]
            }
        ).encode("utf-8")
        litellm_payload = json.dumps(
            {
                "sample_spec": {"input_cost_per_token": 0.1},
                "dashscope/deepseek-v4-flash-0731": {
                    "input_cost_per_token": 4.4e-7,
                    "output_cost_per_token": 1.32e-6,
                    "cache_read_input_token_cost": 4.4e-8,
                    "off_peak_pricing": {
                        "hours_utc": "14:00-00:00",
                        "input_cost_per_token": 2.2e-7,
                        "output_cost_per_token": 6.6e-7,
                        "cache_read_input_token_cost": 2.2e-8,
                    },
                },
                "deepseek/deepseek-v4-flash": {
                    "input_cost_per_token": 3e-7,
                    "output_cost_per_token": 1.2e-6,
                    "cache_read_input_token_cost": 6e-9,
                    "off_peak_pricing": {
                        "input_cost_per_token": 1.5e-7,
                        "output_cost_per_token": 6e-7,
                        "cache_read_input_token_cost": 3e-9,
                        "windows": [
                            {
                                "hours_utc": ["00:00-01:00", "10:00-00:00"],
                                "weekdays": [1, 2, 3, 4, 5],
                            },
                            {"hours_utc": "00:00-00:00", "weekdays": [6, 7]},
                        ],
                    },
                },
                "custom-litellm-model": {
                    "input_cost_per_token": 1.5e-6,
                    "output_cost_per_token": 6.0e-6,
                    "cache_read_input_token_cost": 1.5e-7,
                    "input_cost_per_token_above_200k_tokens": 3.0e-6,
                    "output_cost_per_token_above_200k_tokens": 9.0e-6,
                    "cache_read_input_token_cost_above_200k_tokens": 3.0e-7,
                    "input_cost_per_token_above_200k_tokens_flex": 1.5e-6,
                },
                "dashscope/qwen3-coder-plus": {
                    "tiered_pricing": [
                        {
                            "range": [0, 32000.0],
                            "input_cost_per_token": 1e-6,
                            "output_cost_per_token": 5e-6,
                            "cache_read_input_token_cost": 1e-7,
                        },
                        {
                            "range": [32000.0, 128000.0],
                            "input_cost_per_token": 1.8e-6,
                            "output_cost_per_token": 9e-6,
                            "cache_read_input_token_cost": 1.8e-7,
                        },
                        {
                            "range": [128000.0, 256000.0],
                            "input_cost_per_token": 3e-6,
                            "output_cost_per_token": 1.5e-5,
                            "cache_read_input_token_cost": 3e-7,
                        },
                    ]
                },
            }
        ).encode("utf-8")

        def _fake_fetcher(url: str, max_bytes: int, timeout: float) -> bytes:
            del max_bytes, timeout
            if "models.dev" in url:
                return models_dev_payload
            if "openrouter.ai" in url:
                return openrouter_payload
            if "litellm" in url:
                return litellm_payload
            raise ValueError(f"unexpected url: {url}")

        res = fetch_model_prices(
            [
                {
                    "key": "bailian/deepseek-v4-flash-0731",
                    "provider_id": "bailian",
                    "model_id": "deepseek-v4-flash-0731",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                },
                {
                    "key": "bailian/qwen3-coder-flash",
                    "provider_id": "bailian",
                    "model_id": "qwen3-coder-flash",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                },
                {
                    "key": "bailian/qwen3-coder-plus",
                    "provider_id": "bailian",
                    "model_id": "qwen3-coder-plus",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                },
                {
                    "key": "google/gemini-legacy-over200k",
                    "provider_id": "google",
                    "model_id": "gemini-legacy-over200k",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                },
                {
                    "key": "openai/gpt-6.3-astra",
                    "provider_id": "openai",
                    "model_id": "gpt-6.3-astra",
                    "base_url": "https://api.openai.com/v1",
                },
                {
                    "key": "proxy/claude-sonnet-4-6-20260219",
                    "provider_id": "proxy",
                    "model_id": "claude-sonnet-4-6-20260219",
                    "base_url": "https://proxy.example/v1",
                },
                {
                    "key": "corp/custom-litellm-model",
                    "provider_id": "corp",
                    "model_id": "custom-litellm-model",
                    "base_url": "https://corp.example/v1",
                },
                {
                    "key": "local-llm/qwen3-coder",
                    "provider_id": "local-llm",
                    "model_id": "qwen3-coder",
                    "base_url": "http://127.0.0.1:11434/v1",
                },
                {
                    "key": "openrouter/auto",
                    "provider_id": "openrouter",
                    "model_id": "openrouter/auto",
                    "base_url": "https://openrouter.ai/api/v1",
                },
            ],
            fetcher=_fake_fetcher,
        )
        self.assertEqual(res["sources"], ["models.dev", "openrouter", "litellm"])
        self.assertEqual(res["errors"], [])
        self.assertEqual(
            res["prices"]["bailian/deepseek-v4-flash-0731"],
            {"input": 0.44, "cache_read": 0.044, "cache_write": 0.0, "output": 1.32},
        )
        self.assertEqual(res["matched_sources"]["bailian/deepseek-v4-flash-0731"], "models.dev")
        # models.dev multi-tier context pricing + off-by-one boundary normalization (128001 -> 128000)
        self.assertEqual(
            res["prices"]["bailian/qwen3-coder-flash"],
            {
                "input": 0.144,
                "cache_read": 0.0288,
                "cache_write": 0.18,
                "output": 0.574,
                "tiers": [
                    {
                        "min_context_tokens": 32000,
                        "input": 0.216,
                        "cache_read": 0.0432,
                        "cache_write": 0.27,
                        "output": 0.861,
                    },
                    {
                        "min_context_tokens": 128000,
                        "input": 0.359,
                        "cache_read": 0.0718,
                        "cache_write": 0.4487,
                        "output": 1.434,
                    },
                ],
            },
        )
        # Provider-exact LiteLLM tiered_pricing wins over non-canonical models.dev leaf fallback
        self.assertEqual(res["matched_sources"]["bailian/qwen3-coder-plus"], "litellm")
        self.assertEqual(
            res["prices"]["bailian/qwen3-coder-plus"],
            {
                "input": 1.0,
                "cache_read": 0.1,
                "cache_write": 0.0,
                "output": 5.0,
                "tiers": [
                    {
                        "min_context_tokens": 32000,
                        "input": 1.8,
                        "cache_read": 0.18,
                        "cache_write": 0.0,
                        "output": 9.0,
                    },
                    {
                        "min_context_tokens": 128000,
                        "input": 3.0,
                        "cache_read": 0.3,
                        "cache_write": 0.0,
                        "output": 15.0,
                    },
                ],
            },
        )
        # models.dev legacy context_over_200k fallback
        self.assertEqual(
            res["prices"]["google/gemini-legacy-over200k"]["tiers"],
            [
                {
                    "min_context_tokens": 200000,
                    "input": 2.5,
                    "cache_read": 0.25,
                    "cache_write": 0.0,
                    "output": 15.0,
                }
            ],
        )
        # OpenRouter overrides: ignores UTC time-of-day override, inherits omitted cache_write from base
        self.assertEqual(
            res["prices"]["openai/gpt-6.3-astra"],
            {
                "input": 8.0,
                "cache_read": 0.4,
                "cache_write": 10.0,
                "output": 40.0,
                "tiers": [
                    {
                        "min_context_tokens": 272000,
                        "input": 16.0,
                        "cache_read": 0.8,
                        "cache_write": 10.0,
                        "output": 60.0,
                    }
                ],
            },
        )
        self.assertEqual(res["matched_sources"]["openai/gpt-6.3-astra"], "openrouter")
        self.assertEqual(
            res["prices"]["proxy/claude-sonnet-4-6-20260219"],
            {"input": 3.0, "cache_read": 0.3, "cache_write": 3.75, "output": 15.0},
        )
        self.assertEqual(res["matched_sources"]["proxy/claude-sonnet-4-6-20260219"], "models.dev")
        # LiteLLM *_above_<N>k_tokens keys (excluding _flex/_batches variants)
        self.assertEqual(
            res["prices"]["corp/custom-litellm-model"],
            {
                "input": 1.5,
                "cache_read": 0.15,
                "cache_write": 0.0,
                "output": 6.0,
                "tiers": [
                    {
                        "min_context_tokens": 200000,
                        "input": 3.0,
                        "cache_read": 0.3,
                        "cache_write": 0.0,
                        "output": 9.0,
                    }
                ],
            },
        )
        self.assertEqual(res["matched_sources"]["corp/custom-litellm-model"], "litellm")
        self.assertEqual(
            res["prices"]["local-llm/qwen3-coder"],
            {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0},
        )
        self.assertEqual(res["matched_sources"]["local-llm/qwen3-coder"], "local")
        self.assertIn("openrouter/auto", res["unmatched_models"])

        # Offline fallback still resolves built-in reference models cleanly (including context tiers)
        def _offline_fetcher(url: str, max_bytes: int, timeout: float) -> bytes:
            del url, max_bytes, timeout
            raise OSError("network offline")

        offline = fetch_model_prices(
            [
                {
                    "key": "openai/gpt-5.4",
                    "provider_id": "openai",
                    "model_id": "gpt-5.4",
                    "base_url": "https://api.openai.com/v1",
                }
            ],
            fetcher=_offline_fetcher,
        )
        self.assertEqual(offline["sources"], [])
        self.assertEqual(len(offline["errors"]), 3)
        self.assertEqual(offline["matched_sources"]["openai/gpt-5.4"], "builtin")
        self.assertEqual(offline["prices"]["openai/gpt-5.4"]["input"], 2.5)
        self.assertEqual(offline["prices"]["openai/gpt-5.4"]["tiers"][0]["min_context_tokens"], 272000)
        self.assertEqual(offline["prices"]["openai/gpt-5.4"]["tiers"][0]["input"], 5.0)

        # UTC off-peak lookup when enabled per model (LiteLLM single/multi-window + OpenRouter peak/off-peak split)
        off_peak_res = fetch_model_prices(
            [
                {
                    "key": "bailian/deepseek-v4-flash-0731",
                    "provider_id": "bailian",
                    "model_id": "deepseek-v4-flash-0731",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "off_peak_pricing": True,
                },
                {
                    "key": "deepseek/deepseek-v4-flash",
                    "provider_id": "deepseek",
                    "model_id": "deepseek-v4-flash",
                    "base_url": "https://api.deepseek.com/v1",
                    "off_peak_pricing": True,
                },
                {
                    "key": "openrouter/minimax/minimax-m3.1-flash",
                    "provider_id": "openrouter",
                    "model_id": "minimax/minimax-m3.1-flash",
                    "base_url": "https://openrouter.ai/api/v1",
                    "off_peak_pricing": True,
                },
            ],
            fetcher=_fake_fetcher,
        )
        # When off_peak_pricing=True, LiteLLM off-peak entry wins over models.dev flat entry
        self.assertEqual(off_peak_res["matched_sources"]["bailian/deepseek-v4-flash-0731"], "litellm")
        self.assertEqual(
            off_peak_res["prices"]["bailian/deepseek-v4-flash-0731"]["off_peak"],
            {
                "windows": [{"start_utc": "14:00", "end_utc": "00:00", "weekdays": [1, 2, 3, 4, 5, 6, 7]}],
                "input": 0.22,
                "cache_read": 0.022,
                "cache_write": 0.0,
                "output": 0.66,
            },
        )
        self.assertEqual(
            off_peak_res["prices"]["deepseek/deepseek-v4-flash"]["off_peak"]["windows"],
            [
                {"start_utc": "00:00", "end_utc": "01:00", "weekdays": [1, 2, 3, 4, 5]},
                {"start_utc": "10:00", "end_utc": "00:00", "weekdays": [1, 2, 3, 4, 5]},
                {"start_utc": "00:00", "end_utc": "00:00", "weekdays": [6, 7]},
            ],
        )
        # OpenRouter separates peak base (0.15 / 0.6) from off-peak (0.075 / 0.3, 15:00-01:00 UTC)
        self.assertEqual(off_peak_res["prices"]["openrouter/minimax/minimax-m3.1-flash"]["input"], 0.15)
        self.assertEqual(off_peak_res["prices"]["openrouter/minimax/minimax-m3.1-flash"]["output"], 0.6)
        self.assertEqual(
            off_peak_res["prices"]["openrouter/minimax/minimax-m3.1-flash"]["off_peak"],
            {
                "windows": [{"start_utc": "15:00", "end_utc": "01:00", "weekdays": [1, 2, 3, 4, 5, 6, 7]}],
                "input": 0.075,
                "cache_read": 0.0075,
                "cache_write": 0.0,
                "output": 0.3,
            },
        )

        # Desktop FastAPI route wiring + web isolation
        desktop_app = create_app(
            mode="desktop",
            application=self.application,
            token=self.token,
            expected_host="testserver",
        )
        with patch("modport.model_pricing._default_fetcher", side_effect=_fake_fetcher):
            from modport.model_pricing import clear_pricing_cache

            clear_pricing_cache()

    def test_custom_instances_directory_preserves_existing_runs_and_isolates_new_runs(self) -> None:
        from modport.desktop_state import managed_state

        legacy_run_id = self._create_sample_run("Legacy Instance")
        legacy_dir = self.application.state.run_dir(legacy_run_id)
        self.assertEqual(legacy_dir.parent.resolve(), (self.application.state.root / "instances").resolve())

        custom_dir = self.application.state.root.parent / "short-mp-runs"
        desktop_app = create_app(
            mode="desktop",
            application=self.application,
            token=self.token,
            expected_host="testserver",
        )
        headers = {"Authorization": f"Bearer {self.token}", "Accept-Language": "zh-CN"}
        with TestClient(desktop_app) as dclient:
            # Broad system/home root rejected
            bad_resp = dclient.post("/api/local-instances", headers=headers, json={"path": str(Path.home())})
            self.assertEqual(bad_resp.status_code, 400)

            ok_resp = dclient.post("/api/local-instances", headers=headers, json={"path": str(custom_dir)})
            self.assertEqual(ok_resp.status_code, 200)
            payload = ok_resp.json()
            self.assertEqual(payload["source"], "custom")
            self.assertEqual(Path(payload["instances_dir"]).resolve(), custom_dir.resolve())
            ws_chk = next(c for c in payload["environment"]["checks"] if c["id"] == "workspace")
            self.assertEqual(ws_chk["source"], "custom")
            self.assertIn("自定义", ws_chk["detail"])

            # New run goes into custom instances directory; legacy run remains accessible in original directory
            new_run_id = self._create_sample_run("Short Path Instance")
            new_dir = self.application.state.run_dir(new_run_id)
            self.assertEqual(new_dir.parent.resolve(), custom_dir.resolve())
            self.assertEqual(self.application.state.run_dir(legacy_run_id).resolve(), legacy_dir.resolve())
            self.assertIsNotNone(managed_state({"run_dir": str(new_dir), "run_id": new_run_id}))
            self.assertIsNotNone(managed_state({"run_dir": str(legacy_dir), "run_id": legacy_run_id}))

            # Detail response includes artifacts_dir for desktop opener
            detail_resp = dclient.get(f"/api/runs/{new_run_id}", headers=headers)
            self.assertEqual(detail_resp.status_code, 200)
            self.assertEqual(Path(detail_resp.json()["artifacts_dir"]).resolve(), (new_dir / "artifacts").resolve())

            # Reset to default restores default directory for future runs while preserving custom run lookup
            reset_resp = dclient.post("/api/setup/instances/clear-custom", headers=headers, json={})
            self.assertEqual(reset_resp.status_code, 200)
            ws_reset = next(c for c in reset_resp.json()["environment"]["checks"] if c["id"] == "workspace")
            self.assertEqual(ws_reset["source"], "default")
            self.assertEqual(self.application.state.run_dir(new_run_id).resolve(), new_dir.resolve())
            with TestClient(desktop_app) as dclient:
                resp = dclient.post(
                    "/api/billing-settings/fetch-prices",
                    headers={"Authorization": f"Bearer {self.token}", "Accept-Language": "zh-CN"},
                    json={
                        "models": [
                            {
                                "key": "bailian/deepseek-v4-flash-0731",
                                "provider_id": "bailian",
                                "model_id": "deepseek-v4-flash-0731",
                                "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                            }
                        ]
                    },
                )
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertEqual(body["matched_count"], 1)
                self.assertEqual(body["prices"]["bailian/deepseek-v4-flash-0731"]["output"], 1.32)
            clear_pricing_cache()

    def test_custom_instances_directory_preserves_existing_runs_and_isolates_new_runs(self) -> None:
        from modport.desktop_state import managed_state

        legacy_run_id = self._create_sample_run("Legacy Instance")
        legacy_dir = self.application.state.run_dir(legacy_run_id)
        self.assertEqual(legacy_dir.parent.resolve(), (self.application.state.root / "instances").resolve())

        custom_dir = self.application.state.root.parent / "short-mp-runs"
        desktop_app = create_app(
            mode="desktop",
            application=self.application,
            token=self.token,
            expected_host="testserver",
        )
        headers = {"Authorization": f"Bearer {self.token}", "Accept-Language": "zh-CN"}
        with TestClient(desktop_app) as dclient:
            # Broad system/home root rejected
            bad_resp = dclient.post("/api/local-instances", headers=headers, json={"path": str(Path.home())})
            self.assertEqual(bad_resp.status_code, 400)

            ok_resp = dclient.post("/api/local-instances", headers=headers, json={"path": str(custom_dir)})
            self.assertEqual(ok_resp.status_code, 200)
            payload = ok_resp.json()
            self.assertEqual(payload["source"], "custom")
            self.assertEqual(Path(payload["instances_dir"]).resolve(), custom_dir.resolve())
            ws_chk = next(c for c in payload["environment"]["checks"] if c["id"] == "workspace")
            self.assertEqual(ws_chk["source"], "custom")
            self.assertIn("自定义", ws_chk["detail"])

            # New run goes into custom instances directory; legacy run remains accessible in original directory
            new_run_id = self._create_sample_run("Short Path Instance")
            new_dir = self.application.state.run_dir(new_run_id)
            self.assertEqual(new_dir.parent.resolve(), custom_dir.resolve())
            self.assertEqual(self.application.state.run_dir(legacy_run_id).resolve(), legacy_dir.resolve())
            self.assertIsNotNone(managed_state({"run_dir": str(new_dir), "run_id": new_run_id}))
            self.assertIsNotNone(managed_state({"run_dir": str(legacy_dir), "run_id": legacy_run_id}))

            # Detail response includes artifacts_dir for desktop opener
            detail_resp = dclient.get(f"/api/runs/{new_run_id}", headers=headers)
            self.assertEqual(detail_resp.status_code, 200)
            self.assertEqual(Path(detail_resp.json()["artifacts_dir"]).resolve(), (new_dir / "artifacts").resolve())

            # Reset to default restores default directory for future runs while preserving custom run lookup
            reset_resp = dclient.post("/api/setup/instances/clear-custom", headers=headers, json={})
            self.assertEqual(reset_resp.status_code, 200)
            ws_reset = next(c for c in reset_resp.json()["environment"]["checks"] if c["id"] == "workspace")
            self.assertEqual(ws_reset["source"], "default")
            self.assertEqual(self.application.state.run_dir(new_run_id).resolve(), new_dir.resolve())


if __name__ == "__main__":
    unittest.main()
