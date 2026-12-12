"""Permanent regression tests for the 2026 /interrogate adversarial audit findings (F-01 through F-31)."""

from __future__ import annotations

from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid
import zipfile

from dispatcher_sdk.agents.ports import RuntimeRequest
from dispatcher_sdk.workflows import (
    BlobStore,
    Decision,
    GitStore,
    StepContext,
    WorkflowContext,
    WorkflowEngine,
    step,
    subworkflow,
    workflow,
)

from modport import lifecycle
from modport.agent_runtime import (
    ROLE_ALLOWED_CUSTOM_TOOLS,
    AdapterError,
    AgentRuntimeContext,
    StructuredRoleAdapter,
    _matches_owned_path,
    build_custom_tools,
)
from modport.artifact_verification import execute_artifact_verification
from modport.build_environment import (
    _forge_baseline_init,
    _java_version_output_matches,
    _sandboxed_build_command,
)
from modport.cli import main as cli_main
from modport.codemod import VersionIdentity, apply_codemod, loader_transition_rules, plan_codemod
from modport.desktop_driver import DesktopWatchdog
from modport.desktop_model_settings import ModelSettingsStore
from modport.desktop_service import DesktopApplication
from modport.desktop_state import DesktopState, read_sdk_token_budget_readonly
from modport.development import _normalize_plan_tasks, matches_owned_pattern
from modport.handlers import execute_server_probe
from modport.manifest_alignment import align_manifests, extract_jar_manifest
from modport.mixin_target_check import verify_mixin_targets
from modport.models import Budget, MigrationRequest
from modport.native_projection import read_run_snapshot_readonly
from modport.neoforge_probe import _summarize_probe_result, run_client_probe, run_server_probe
from modport.opencode_provider import ModPortModelClient
from modport.opencode_shell_mcp import execute_workspace_tool
from modport.operations import MigrationOperations
from modport.platform_matrix import synthesize_target_mdk_skeleton
from modport.runtime_cow import begin_runtime_tx, journal_problems, runtime_scope, settle_runtime_tx
from modport.sdk_compat import sdk_state_dir
from modport.sdk_workflows import enrich_modport_supervision_incident, open_modport_workflow_engine
from modport.shared_environment import storage_root_context
from modport.skill_runtime import step_skill_publish
from modport.triad_contracts import AGENT_ROLES, MODPORT_AGENT_SPEC


def _build_class_bytes(
    this_cls: str,
    *,
    superclass: str = "java/lang/Object",
    extra_cp_classes: tuple[str, ...] = (),
    fields: tuple[tuple[str, str], ...] = (),
    methods: tuple[tuple[str, str], ...] = (),
) -> bytes:
    pool: list[bytes] = []

    def add_utf8(text: str) -> int:
        raw = text.encode("utf-8")
        pool.append(b"\x01" + struct.pack(">H", len(raw)) + raw)
        return len(pool)

    def add_class(name: str) -> int:
        u = add_utf8(name)
        pool.append(b"\x07" + struct.pack(">H", u))
        return len(pool)

    this_idx = add_class(this_cls)
    super_idx = add_class(superclass) if superclass else 0
    for ref in extra_cp_classes:
        add_class(ref)
    f_idxs = [(add_utf8(n), add_utf8(d)) for n, d in fields]
    m_idxs = [(add_utf8(n), add_utf8(d)) for n, d in methods]

    out = bytearray(struct.pack(">IHHH", 0xCAFEBABE, 0, 61, len(pool) + 1))
    for entry in pool:
        out.extend(entry)
    out.extend(struct.pack(">HHHH", 0x0021, this_idx, super_idx, 0))
    out.extend(struct.pack(">H", len(f_idxs)))
    for n, d in f_idxs:
        out.extend(struct.pack(">HHHH", 0x0001, n, d, 0))
    out.extend(struct.pack(">H", len(m_idxs)))
    for n, d in m_idxs:
        out.extend(struct.pack(">HHHH", 0x0001, n, d, 0))
    out.extend(struct.pack(">H", 0))
    return bytes(out)


def _make_step_ctx(run_root: Path, ws: Path, ticket_id: str, *, role: str = "target_verify") -> StepContext:
    sdir = sdk_state_dir(run_root)
    sdir.mkdir(parents=True, exist_ok=True)
    ws.mkdir(parents=True, exist_ok=True)
    return StepContext(
        ticket_id=ticket_id,
        rev=1,
        workspace=ws,
        blobs=BlobStore(sdir / ".sdk" / "blobs"),
        git=GitStore(sdir / ".sdk" / "git" / "repo.git"),
        base_sha="0" * 40,
        rework_feedback=None,
        session_id=None,
        declared_artifacts={},
        role=role,
        ticket_kind="step",
    )


class SandboxCredentialAndSkillBoundaryTests(unittest.TestCase):
    def test_f01_bwrap_rejects_unauthorized_modport_cache_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            host_secret_dir = base / "host-private-data"
            host_secret_dir.mkdir(mode=0o700)
            (host_secret_dir / "settings.json").write_text('{"secret": "canary"}\n', encoding="utf-8")

            run_dir = base / "run"
            ws = run_dir / "worktree"
            (ws / ".modport" / "caches").mkdir(parents=True)
            (ws / ".modport" / "caches" / "gradle-build-cache").symlink_to(host_secret_dir)

            with storage_root_context(base / "storage"):
                with self.assertRaises(PermissionError):
                    _sandboxed_build_command(run_dir, ws, ["true"])

            # Authorized shared cache target remains mountable.
            auth_cache = base / "storage" / "toolchains" / "gradle-cache" / "build-cache-v1"
            auth_cache.mkdir(parents=True)
            (ws / ".modport" / "caches" / "gradle-build-cache").unlink()
            (ws / ".modport" / "caches" / "gradle-build-cache").symlink_to(auth_cache)
            with storage_root_context(base / "storage"):
                cmd = _sandboxed_build_command(run_dir, ws, ["true"])
            self.assertIn(str(auth_cache.resolve()), cmd)

    def test_f02_read_run_artifact_rejects_symlinked_modport_in_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            host_secret_dir = base / "host-private-data"
            host_secret_dir.mkdir(mode=0o700)
            (host_secret_dir / "settings.json").write_text('{"secret": "canary"}\n', encoding="utf-8")

            run_dir = base / "run"
            ws = run_dir / "worktree"
            (ws / ".modport").mkdir(parents=True)
            (ws / ".modport" / "in").symlink_to(host_secret_dir)
            rt_ctx = AgentRuntimeContext(
                run_dir=run_dir,
                deadline_epoch=time.time() + 120.0,
                storage_root=str(base / "storage"),
            )
            with self.assertRaises(RuntimeError) as ctx:
                execute_workspace_tool(rt_ctx, ws, "read_run_artifact", {"path": "settings.json"}, agent="coder")
            self.assertIn("must not be a symlink", str(ctx.exception))

    def test_f03_model_client_never_leaks_openai_or_anthropic_keys_to_keyless_custom_endpoints(self) -> None:
        captured: list[dict[str, object]] = []

        class _MockLLMServer(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                captured.append(
                    {
                        "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                        "x_api_key": self.headers.get("x-api-key"),
                    }
                )
                if "/messages" in self.path:
                    sse_body = (
                        'event: message_start\n'
                        'data: {"type":"message_start","message":{"id":"msg_1","usage":{"input_tokens":4}}}\n\n'
                        'event: content_block_start\n'
                        'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
                        'event: content_block_delta\n'
                        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\n'
                        'event: message_delta\n'
                        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
                        'event: message_stop\n'
                        'data: {"type":"message_stop"}\n\n'
                    ).encode("utf-8")
                else:
                    sse_body = (
                        'data: {"id":"chatcmpl-test","object":"chat.completion.chunk","choices":[{"index":0,'
                        '"delta":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],'
                        '"usage":{"prompt_tokens":4,"completion_tokens":2,"total_tokens":6}}\n\n'
                        "data: [DONE]\n\n"
                    ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse_body)))
                self.end_headers()
                self.wfile.write(sse_body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _MockLLMServer)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = ModelSettingsStore(Path(tmp))
                store.save(
                    {
                        "providers": [
                            {
                                "id": "openai",
                                "name": "OpenAI",
                                "api_type": "openai",
                                "base_url": "https://api.openai.com/v1",
                                "api_key": "sk-TEST-OPENAI-NO-LEAK",
                                "models": [{"id": "gpt-5.4", "context_window": 400000, "max_output_tokens": 32000, "reasoning_efforts": ["medium"]}],
                            },
                            {
                                "id": "anthropic",
                                "name": "Anthropic",
                                "api_type": "anthropic",
                                "base_url": "https://api.anthropic.com/v1",
                                "api_key": "sk-ant-TEST-ANTHROPIC-NO-LEAK",
                                "models": [{"id": "claude-sonnet-4", "context_window": 200000, "max_output_tokens": 16000, "reasoning_efforts": ["medium"]}],
                            },
                            {
                                "id": "custom_openai",
                                "name": "Keyless OpenAI",
                                "api_type": "openai",
                                "base_url": f"http://127.0.0.1:{port}/v1",
                                "models": [{"id": "local-gpt", "context_window": 128000, "max_output_tokens": 8192, "reasoning_efforts": ["none"]}],
                            },
                            {
                                "id": "custom_compat",
                                "name": "Keyless Compat",
                                "api_type": "openai-compatible",
                                "base_url": f"http://127.0.0.1:{port}/v1",
                                "models": [{"id": "local-compat", "context_window": 128000, "max_output_tokens": 8192, "reasoning_efforts": ["none"]}],
                            },
                            {
                                "id": "custom_anthropic",
                                "name": "Keyless Anthropic",
                                "api_type": "anthropic",
                                "base_url": f"http://127.0.0.1:{port}/v1",
                                "models": [{"id": "local-claude", "context_window": 128000, "max_output_tokens": 8192, "reasoning_efforts": ["none"]}],
                            },
                        ],
                        "model_config": {
                            "default": {"model": "custom_openai/local-gpt", "reasoning_effort": "none"},
                            "roles": {},
                            "stages": {},
                        },
                    }
                )
                with patch.dict(os.environ, store.runtime_environment(), clear=True):
                    client = ModPortModelClient(default_timeout=10.0)
                    for spec in ("custom_openai/local-gpt", "custom_compat/local-compat", "custom_anthropic/local-claude"):
                        client.complete_turn([{"role": "user", "content": "hi"}], [], model=spec, timeout_seconds=10.0)
                self.assertEqual(3, len(captured))
                for req in captured:
                    self.assertIsNone(req["authorization"])
                    self.assertIsNone(req["x_api_key"])
        finally:
            server.shutdown()
            server.server_close()

    def test_f06_probe_adapter_isolated_from_mod_source_graph_and_shell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            src_repo = base / "upstream-mod"
            src_repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=src_repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=src_repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Dev"], cwd=src_repo, check=True, capture_output=True)
            mod_file = src_repo / "src/main/java/com/secretmod/SecretModMain.java"
            mod_file.parent.mkdir(parents=True)
            mod_file.write_text("package com.secretmod;\npublic class SecretModMain {}\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=src_repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=src_repo, check=True, capture_output=True)
            commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=src_repo, check=True, capture_output=True, text=True).stdout.strip()

            run_dir = base / "run-probe-iso"
            (run_dir / "artifacts").mkdir(parents=True)
            (run_dir / "run.json").write_text(json.dumps({"run_id": "r-iso", "run_dir": str(run_dir), "request": {"mod_id": "secretmod"}}), encoding="utf-8")
            eng = open_modport_workflow_engine(run_dir, enable_dbos=False)
            try:
                imported_commit = eng.git.import_repo(src_repo, ref=commit, dest_ref="refs/sdk/source").head_sha
            finally:
                eng.close()
            (run_dir / "artifacts/source.json").write_text(json.dumps({"source_commit": imported_commit, "source_minecraft": "1.20.1", "source_loader": "forge"}), encoding="utf-8")
            (run_dir / "artifacts/development-plan.json").write_text(json.dumps({"schema_version": 1, "tasks": [{"id": "u1", "objective": "SecretModMain", "owned_paths": ["src/**"], "dependencies": []}]}), encoding="utf-8")

            probe_ws = run_dir / "workspaces" / "probe_adapter"
            probe_ws.mkdir(parents=True)
            self.assertNotIn("modport_sandbox_query_context_graph", ROLE_ALLOWED_CUSTOM_TOOLS["probe_adapter"])
            self.assertFalse(bool((MODPORT_AGENT_SPEC["agents"]["probe_adapter"].get("tools") or {}).get("shell", True)))

            rt_ctx = AgentRuntimeContext(run_dir=run_dir, deadline_epoch=time.time() + 120.0, storage_root=str(base / "storage"))
            custom_tools = build_custom_tools(rt_ctx)
            adapter = StructuredRoleAdapter(run_dir=run_dir)
            raw_specs = [{"name": n, "description": s["description"], "parameters": s["parameters"]} for n, s in custom_tools.items()]
            req = RuntimeRequest(
                invocation_id="inv-probe-1",
                agent="probe_adapter",
                config={**MODPORT_AGENT_SPEC["defaults"], **MODPORT_AGENT_SPEC["agents"]["probe_adapter"]},
                prompt="adapt",
                input={"attempt": 1},
                workspace=probe_ws,
                state_dir=run_dir / ".modport/sdk",
                session_id="sess:probe",
                deadline=time.time() + 120.0,
                metadata={"custom_tool_specs": raw_specs},
            )
            prepared = adapter._prepare_role_request(req)
            exposed = [s["name"] for s in prepared.metadata["custom_tool_specs"]]
            self.assertNotIn("modport_sandbox_query_context_graph", exposed)
            self.assertFalse(bool((prepared.config.get("tools") or {}).get("shell")))

            with self.assertRaises(RuntimeError):
                custom_tools["modport_sandbox_read_source_archive"]["handler"](
                    {"path": "/modport-minecraft-artifacts", "context": "original", "source_kind": "mod"},
                    {"agent": "probe_adapter", "workspace": str(probe_ws)},
                )
            with self.assertRaises(RuntimeError):
                custom_tools["modport_sandbox_query_context_graph"]["handler"](
                    {"query": "SecretModMain", "domain": "run"},
                    {"agent": "probe_adapter", "workspace": str(probe_ws)},
                )

    def test_f07_skill_publish_rejects_unverified_bundle_and_traversal_skill_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            run_dir = base / "run"
            ws = run_dir / "worktree"
            (ws / ".modport" / "in").mkdir(parents=True)
            (ws / ".modport" / "out").mkdir(parents=True)
            blobs_root = run_dir / ".modport" / "sdk" / ".sdk" / "blobs"
            blobs_root.mkdir(parents=True)

            store_dir = base / "skill-store"
            (store_dir / "_published").mkdir(parents=True)
            victim_file = base / "outside-victim" / "verified" / "important.txt"
            victim_file.parent.mkdir(parents=True)
            victim_file.write_text("KEEP_SAFE\n", encoding="utf-8")

            zip_path = ws / ".modport" / "in" / "platform-skill.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("SKILL.md", "# Incomplete\n")
                zf.writestr("metadata.json", json.dumps({"skill_id": "bad"}))

            (ws / ".modport" / "in" / "skill-lookup.json").write_text(
                json.dumps({"store": str(store_dir), "requested_kinds": ["platform"], "identities": {}}),
                encoding="utf-8",
            )
            ctx = SimpleNamespace(workspace=ws, blobs=SimpleNamespace(root=blobs_root))
            raw_fn = getattr(step_skill_publish, "__wrapped__", step_skill_publish)
            with self.assertRaises(ValueError):
                raw_fn(
                    ctx,
                    lookup={"store": str(store_dir), "requested_kinds": ["platform"]},
                    platform_diff={"kind": "platform", "skill_id": "../../outside-victim"},
                )
            self.assertTrue(victim_file.is_file())
            self.assertEqual("KEEP_SAFE\n", victim_file.read_text(encoding="utf-8"))

            # StructuredRoleAdapter output finalization also rejects traversal skill_id directly.
            adapter = StructuredRoleAdapter(run_dir=run_dir)
            diff_ws = run_dir / "workspaces" / "skill_diff"
            (diff_ws / ".modport/out").mkdir(parents=True)
            (diff_ws / ".modport/out/skill-manifest.json").write_text(
                json.dumps({"kind": "platform", "skill_id": "../../outside-victim"}),
                encoding="utf-8",
            )
            with zipfile.ZipFile(diff_ws / ".modport/out/skill.zip", "w") as zf:
                zf.writestr("SKILL.md", "# stub\n")
            with self.assertRaises(AdapterError):
                adapter._finalize_output(
                    RuntimeRequest(
                        invocation_id="inv-sd",
                        agent="skill_diff",
                        config={},
                        prompt="diff",
                        input={"kind": "platform"},
                        workspace=diff_ws,
                        state_dir=run_dir / ".modport/sdk",
                        session_id="s1",
                        deadline=time.time() + 60.0,
                    ),
                    "{}",
                )


class WorkflowLifecycleBudgetAndCliTests(unittest.TestCase):
    def test_f04_subworkflow_inline_faults_recovers_without_deadlock(self) -> None:
        attempts: list[int] = []

        @step(name="flaky_probe_step")
        def flaky_probe_step(_ctx: StepContext, *, attempt: int) -> dict[str, object]:
            attempts.append(attempt)
            if attempt == 1:
                raise RuntimeError("transient probe compile error")
            return {"ok": True, "attempt": attempt}

        @subworkflow(name="probe_prepare_subwf")
        async def probe_prepare_subwf(ctx: WorkflowContext) -> dict[str, object]:
            for attempt in (1, 2):
                with ctx.inline_faults(True):
                    snap = await flaky_probe_step[f"a{attempt}"](attempt=attempt)
                if snap.ok:
                    return dict(snap.data)
            raise RuntimeError("exhausted")

        @workflow(name="test_f04_wf")
        async def test_f04_wf(_ctx: WorkflowContext, _req: dict[str, object]) -> dict[str, object]:
            return dict((await probe_prepare_subwf()).data)

        with tempfile.TemporaryDirectory() as tmp:
            eng = WorkflowEngine(state_dir=Path(tmp) / "sdk", enable_dbos=False)
            try:
                res = eng.run(test_f04_wf, {}, run_id="r-f04")
                self.assertEqual("succeeded", res.status)
                self.assertEqual([1, 2], attempts)
                self.assertEqual({"ok": True, "attempt": 2}, res.value)
            finally:
                eng.close()

    def test_f05_watchdog_step_resets_crash_tracker_on_sql_reset_watchdog_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = DesktopState(Path(tmp).resolve() / "desktop-data")
            instance_id = "desktop-" + ("b" * 32)
            root = state.run_dir(instance_id)
            req = MigrationRequest(
                mod_id="demo",
                source_repository="https://example.invalid/demo.git",
                source_minecraft="1.20.1",
                target_minecraft="1.21.1",
                workflow_mode="skill_generation",
                skill_kind="platform",
            )
            MigrationOperations().submit(req, run_dir=root, run_id=instance_id)
            state.register(instance_id, "Demo")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.update_run_status(instance_id, "failed", error={"type": "RuntimeError", "message": "crash"})
            finally:
                eng.close()

            now = [1000.0]
            respawns: list[int] = []
            wd = DesktopWatchdog(
                state,
                instance_id,
                clock=lambda: now[0],
                respawn_driver=lambda _iid: respawns.append(len(respawns) + 1) or {"kind": "worker", "pid": 1},
            )
            with patch.object(wd, "_driver_identity", return_value=("dead", {"pid": 999999, "birth": 1})):
                s1 = wd.step()
                self.assertEqual("dead_driver_restarted", s1.get("reason"))
                self.assertEqual([1], respawns)
                now[0] += 5.0
                s2 = wd.step()
                self.assertEqual("driver_restart_already_requested", s2.get("reason"))

                lifecycle.submit_rework_or_unblock(root, instance_id, resume_only=True, reason="operator unblock")
                # Simulate race window where desktop-watchdog-state.json has NOT yet been written.
                state_file = root / "desktop-watchdog-state.json"
                if state_file.exists():
                    state_file.unlink()

                now[0] += 5.0
                s3 = wd.step()
                self.assertEqual(2, wd.observed_reopen_epoch)
                self.assertIsNone(wd.last_restart if s3.get("reason") != "dead_driver_restarted" else None)
                self.assertEqual("dead_driver_restarted", s3.get("reason"))
                self.assertEqual([1, 2], respawns)

    def test_f09_stale_invalidated_integrate_coder_excluded_from_rework(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "run-f09"
            req = MigrationRequest(
                mod_id="demo",
                source_repository="https://example.invalid/demo.git",
                source_minecraft="1.20.1",
                target_minecraft="1.21.1",
            )
            MigrationOperations().submit(req, run_dir=root, run_id="r-f09")
            (root / "artifacts").mkdir(parents=True, exist_ok=True)
            (root / "artifacts/development-plan.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "tasks": [
                            {"id": "u1", "objective": "core", "owned_paths": ["src/u1/**"], "dependencies": []},
                            {"id": "u2", "objective": "extra", "owned_paths": ["src/u2/**"], "dependencies": []},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                for unit in ("u1", "u2"):
                    tid = f"root/coder[{unit}]"
                    eng.store.register_or_invalidate_ticket(
                        run_id="r-f09", ticket_id=tid, scope_path="root", role="coder",
                        instance_key=unit, kind="role", reworkable=True, owner_loop_key=None,
                        input_digest="d1", input_lineage=[], payload={},
                    )
                    eng.store.settle_ticket(
                        run_id="r-f09", ticket_id=tid, rev=1, role="coder",
                        instance_key=unit, input_digest="d1", input_lineage=[],
                        data={"unit": unit, "status": "completed", "touched_files": []},
                        artifacts={}, git_commit=None, session_id=None, invocation_id=f"inv-{unit}",
                    )
                int_tid = "root/converge:development_convergence/coder[__integrate__]"
                eng.store.register_or_invalidate_ticket(
                    run_id="r-f09", ticket_id=int_tid, scope_path="root/converge:development_convergence",
                    role="coder", instance_key="__integrate__", kind="role", reworkable=True,
                    owner_loop_key="root/converge:development_convergence",
                    input_digest="d1", input_lineage=[], payload={},
                )
                eng.store.settle_ticket(
                    run_id="r-f09", ticket_id=int_tid, rev=1, role="coder",
                    instance_key="__integrate__", input_digest="d1", input_lineage=[],
                    data={"unit": "__integrate__", "status": "completed", "touched_files": ["src/shared/Shared.java"]},
                    artifacts={}, git_commit=None, session_id=None, invocation_id="inv-int",
                )
                # Round 2 invalidates coder[__integrate__] when soft build succeeds without integration fix.
                eng.store.set_ticket_state("r-f09", int_tid, "invalidated")
                eng.store.update_run_status("r-f09", "parked_action_required", parked_report={"reason": "verify failed on src/shared/Shared.java"})

                enriched = enrich_modport_supervision_incident(
                    eng,
                    "r-f09",
                    {"ticket_id": "root/converge:development_convergence/target_verify", "message": "error in src/shared/Shared.java"},
                )
            finally:
                eng.close()

            owners = [row.get("owner_ticket_id") for row in enriched.get("failing_file_owners", [])]
            self.assertNotIn(int_tid, owners)
            rec = lifecycle.inspect_rework_recommendation_readonly(root, "r-f09")
            avail_ids = [t["ticket_id"] for t in rec["available_targets"]]
            self.assertNotIn(int_tid, avail_ids)
            self.assertNotIn(int_tid, rec["recommended_targets"])
            with self.assertRaises(ValueError):
                lifecycle.submit_rework_or_unblock(
                    root, "r-f09", target_ticket_ids=[int_tid], instructions="fix shared", reason="rework"
                )

    def test_f10_ensure_run_driver_active_preserves_terminal_cancelled_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d_state = DesktopState(Path(tmp).resolve() / "desktop-data")
            instance_id = "desktop-" + ("a" * 32)
            run_dir = d_state.run_dir(instance_id)
            run_dir.mkdir(parents=True)
            req = MigrationRequest(
                mod_id="demo",
                source_repository="https://example.invalid/demo.git",
                source_minecraft="1.20.1",
                target_minecraft="1.21.1",
                workflow_mode="skill_generation",
                skill_kind="platform",
            )
            MigrationOperations().submit(req, run_dir=run_dir, run_id="r-f10")
            d_state.register(instance_id, "demo")
            d_state.request_stop(instance_id)
            MigrationOperations().cancel(run_dir, "r-f10")
            (run_dir / "desktop-watchdog-control.json").write_text(
                json.dumps({"instance": instance_id, "suppressed": True, "reason": "user_cancelled", "at": time.time()}),
                encoding="utf-8",
            )
            launched: list[str] = []
            sup = SimpleNamespace(check=lambda: (True, "ok"), launch=lambda inst, environment=None: launched.append(inst))
            res = lifecycle.ensure_run_driver_active(run_dir, "r-f10", supervisor=sup)
            self.assertFalse(res["driver_launched"])
            self.assertEqual("stopped", d_state.get(instance_id)["desired_state"])
            self.assertTrue(json.loads((run_dir / "desktop-watchdog-control.json").read_text(encoding="utf-8"))["suppressed"])
            self.assertEqual([], launched)
            self.assertEqual("cancelled", read_run_snapshot_readonly(run_dir, "r-f10")["state"])

    def test_f12_desktop_submitting_failure_releases_workspace_reservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            project_dir = base / "my-mod"
            project_dir.mkdir()
            (project_dir / "gradle.properties").write_text("mod_id=examplemod\n", encoding="utf-8")
            (project_dir / "build.gradle").write_text("// stub\n", encoding="utf-8")

            app = DesktopApplication(base / "app-data", supervisor=Mock())
            app.environment = lambda: {"ready": True}
            selected = app.request("POST", "/api/local-source", {"path": str(project_dir)})
            body = {
                "operation_id": uuid.uuid4().hex,
                "project_name": "ExampleMod",
                "source_mode": "local",
                "local_source_token": selected["token"],
                "local_workspace_mode": "direct",
                "direct_workspace_confirmed": True,
                "source_minecraft": "1.20.1",
                "target_minecraft": "1.21.1",
                "source_loader": "forge",
                "target_loader": "neoforge",
                "max_seconds": 300,
                "max_tokens": 10000,
                "model_config": {
                    "default": {"model": "openai/gpt-5.4", "reasoning_effort": "medium"},
                    "roles": {},
                    "stages": {},
                },
            }
            with patch.dict(os.environ, {"MODPORT_STORAGE_MIN_FREE_MIB": "999999999"}):
                with self.assertRaises(Exception):
                    app.create_run(body)

            # A subsequent direct-workspace run on the same project_dir succeeds once storage budget is normal.
            created = app.create_run({**body, "operation_id": uuid.uuid4().hex})
            self.assertTrue(str(created["id"]).startswith("desktop-"))

    def test_f15_f16_f17_f18_rework_control_receipts_config_waits_and_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            ops = MigrationOperations()

            def make_run(rid: str) -> Path:
                rdir = base / rid
                req = MigrationRequest(
                    mod_id="demo",
                    source_repository="https://example.invalid/demo.git",
                    source_minecraft="1.20.1",
                    target_minecraft="1.21.1",
                    workflow_mode="skill_generation",
                    skill_kind="platform",
                    budget=Budget(max_seconds=3600, max_rework_rounds=2, execution_max_attempts=1),
                )
                ops.submit(req, run_dir=rdir, run_id=rid)
                return rdir

            # F-15: operation_id collision between reopen_run and submit_rework_or_unblock is rejected.
            r15 = make_run("r15")
            eng = open_modport_workflow_engine(r15, enable_dbos=False)
            try:
                eng.store.register_or_invalidate_ticket(
                    run_id="r15", ticket_id="root/coder[u1]", scope_path="root", role="coder",
                    instance_key="u1", kind="role", reworkable=True, owner_loop_key=None,
                    input_digest="d1", input_lineage=[], payload={},
                )
                eng.store.settle_ticket(
                    run_id="r15", ticket_id="root/coder[u1]", rev=1, role="coder",
                    instance_key="u1", input_digest="d1", input_lineage=[],
                    data={"unit": "u1", "status": "completed", "touched_files": []},
                    artifacts={}, git_commit=None, session_id=None, invocation_id="inv1",
                )
                eng.store.update_run_status("r15", "parked_action_required", parked_report={"reason": "blocked"})
            finally:
                eng.close()
            lifecycle.reopen_run(r15, "r15", reason="initial reopen", operation_id="shared-op")
            eng = open_modport_workflow_engine(r15, enable_dbos=False)
            try:
                eng.store.update_run_status("r15", "parked_action_required", parked_report={"reason": "blocked again"})
            finally:
                eng.close()
            with self.assertRaises(ValueError):
                lifecycle.submit_rework_or_unblock(
                    r15, "r15", target_ticket_ids=["root/coder[u1]"], instructions="fix", reason="rework", operation_id="shared-op"
                )

            # F-16: submit_rework_or_unblock preserves model_policy and target_runtime_selection across epochs.
            r16 = make_run("r16")
            eng = open_modport_workflow_engine(r16, enable_dbos=False)
            try:
                eng.store.update_run_status("r16", "failed")
            finally:
                eng.close()
            policy = {"default": {"model": "openai/gpt-5.4", "reasoning_effort": "high"}, "roles": {}, "stages": {}}
            lifecycle.reopen_run(r16, "r16", reason="switch", model_config=policy, isolate_test_runtime=True)
            eng = open_modport_workflow_engine(r16, enable_dbos=False)
            try:
                eng.store.update_run_status("r16", "parked_action_required", parked_report={"reason": "parked"})
            finally:
                eng.close()
            lifecycle.submit_rework_or_unblock(r16, "r16", resume_only=True, reason="unblock")
            cfg2 = lifecycle.read_run_config_readonly(r16, "r16")
            self.assertEqual("openai/gpt-5.4", cfg2["model_policy"]["default"]["model"])
            self.assertIsNotNone(cfg2.get("target_runtime_selection"))

            # F-17: reset_stage branch releases open non-ticket waits.
            r17 = make_run("r17")
            eng = open_modport_workflow_engine(r17, enable_dbos=False)
            try:
                eng.store.register_or_invalidate_ticket(
                    run_id="r17", ticket_id="root/target_verify", scope_path="root", role="target_verify",
                    instance_key=None, kind="step", reworkable=False, owner_loop_key=None,
                    input_digest="d1", input_lineage=[], payload={},
                )
                eng.store.settle_ticket(
                    run_id="r17", ticket_id="root/target_verify", rev=1, role="target_verify",
                    instance_key=None, input_digest="d1", input_lineage=[], data={"status": "passed"},
                    artifacts={}, git_commit=None, session_id=None, invocation_id=None,
                )
                eng.store.open_wait("r17", "external:operator_gate", payload={"reason": "need operator"})
                eng.store.update_run_status("r17", "waiting")
            finally:
                eng.close()
            res17 = lifecycle.submit_rework_or_unblock(
                r17, "r17", target_ticket_ids=["root/target_verify"], instructions="retry verify", reason="unblock"
            )
            self.assertEqual("reset_stage", res17["applied_action"])
            eng = open_modport_workflow_engine(r17, enable_dbos=False)
            try:
                self.assertEqual([], eng.store.list_open_waits("r17"))
            finally:
                eng.close()

            # F-18: expired authoritative deadline_epoch in wf_effects blocks rework and watchdog_recover even if run.json is stale.
            r18 = make_run("r18")
            eng = open_modport_workflow_engine(r18, enable_dbos=False)
            try:
                eng.store.put_effect("r18", "modport_run_config:000000", {"generation": 0, "deadline_epoch": time.time() - 60.0})
                eng.store.update_run_status("r18", "failed", error={"type": "RuntimeError", "message": "crash"})
            finally:
                eng.close()
            hdr = json.loads((r18 / "run.json").read_text(encoding="utf-8"))
            hdr["deadline_epoch"] = time.time() + 7200.0
            (r18 / "run.json").write_text(json.dumps(hdr), encoding="utf-8")
            self.assertEqual("terminal", ops.watchdog_recover(r18, "r18").get("status"))
            rec18 = lifecycle.inspect_rework_recommendation_readonly(r18, "r18")
            self.assertFalse(rec18["can_unblock"])
            with self.assertRaises(ValueError):
                lifecycle.submit_rework_or_unblock(r18, "r18", resume_only=True, reason="late unblock")

    def test_f19_positive_max_agent_assignments_exhaustion_blocks_recovery_and_unblock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            ops = MigrationOperations()
            root = base / "run-cap2"
            req = MigrationRequest(
                mod_id="demo",
                source_repository="https://example.invalid/demo.git",
                source_minecraft="1.20.1",
                target_minecraft="1.21.1",
                workflow_mode="skill_generation",
                skill_kind="platform",
                budget=Budget(max_seconds=3600, max_agent_assignments=2, max_rework_rounds=1, execution_max_attempts=1),
            )
            ops.submit(req, run_dir=root, run_id="r-cap2")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng._charge_run_role_budget("r-cap2")
                eng._charge_run_role_budget("r-cap2")
                eng.store.update_run_status("r-cap2", "failed", error={"type": "RuntimeError", "message": "transient"})
            finally:
                eng.close()

            budget_snap = read_sdk_token_budget_readonly(root, "r-cap2")
            self.assertTrue(budget_snap["exhausted"])
            wd = ops.watchdog_recover(root, "r-cap2")
            self.assertEqual("terminal", wd.get("status"))
            self.assertEqual("original_budget_exhausted", wd.get("reason"))

    def test_f23_cli_watchdog_reevaluate_validates_binding_and_allocates_isolated_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            run_dir = base / "run"
            handlers = {role: (lambda _ctx, **_kw: Decision.abort(reason="abort")) for role in AGENT_ROLES}
            handlers["source"] = lambda _ctx, **_kw: (_ for _ in ()).throw(RuntimeError("transient"))
            ops = MigrationOperations(handlers=handlers, isolation_mode="thread")
            req = MigrationRequest(
                mod_id="samplemod",
                source_repository="https://github.com/example/samplemod.git",
                source_revision="a" * 40,
                source_minecraft="1.20.1",
                target_minecraft="1.21.1",
                skill_store=str(base / "skills"),
                budget=Budget(max_seconds=3600, max_rework_rounds=2, execution_max_attempts=1),
            )
            run = ops.run(req, run_dir=run_dir, run_id="run-f23")
            self.assertEqual("failed", run.status)

            corrupt_binding = base / "corrupt.json"
            corrupt_binding.write_text("NOT_JSON{{{", encoding="utf-8")
            rc_bad = cli_main(
                [
                    "watchdog-reevaluate",
                    "--run-dir", str(run_dir),
                    "--run-id", run.run_id,
                    "--incident-id", "inc-1",
                    "--reason", "fix",
                    "--binding-file", str(corrupt_binding),
                ]
            )
            self.assertNotEqual(0, rc_bad)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "watchdog-reevaluate",
                        "--run-dir", str(run_dir),
                        "--run-id", run.run_id,
                        "--incident-id", "inc-2",
                        "--reason", "isolated reopen",
                        "--isolate-test-runtime",
                    ]
                )
            self.assertEqual(0, rc)
            cfg = lifecycle.read_run_config_readonly(run_dir, run.run_id)
            self.assertIsNotNone(cfg.get("target_runtime_selection"))


class HardGatesProbeBuildAndAnalysisTests(unittest.TestCase):
    def test_f08_f11_server_and_client_probes_enable_cow_ro_workspace_and_runtime_selection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            storage = base / "storage"
            root = base / "run"
            ws = root / "ws"
            storage.mkdir()
            ws.mkdir(parents=True)
            (root / "artifacts").mkdir(parents=True)
            (ws / "gradlew").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (ws / "gradlew").chmod(0o755)
            jdk_java = storage / "cache/gradle/9.2.1/jdks/jdk-25/bin/java"
            jdk_java.parent.mkdir(parents=True)
            jdk_java.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            jdk_java.chmod(0o755)

            locked_manifest = {
                "minecraft_version": "26.1.2",
                "neoforge_version": "26.1.2.106",
                "gradle_version": "9.2.1",
                "java_version": "25",
                "java_toolchain": {
                    "executable": "jdks/jdk-25/bin/java",
                    "version_output": 'openjdk version "25.0.1"',
                    "verification_log": "logs/java.log",
                },
                "source_commit": "a" * 40,
                "mdk_commit": "b" * 40,
                "sdk_version": "0.9.0.dev1",
                "workflow_version": 1,
                "request": {
                    "source_repository": "https://example.invalid/demo.git",
                    "source_revision": "HEAD",
                    "source_loader": "forge",
                    "source_minecraft": "1.20.1",
                    "target_loader": "neoforge",
                    "target_minecraft": "26.1.2",
                    "mod_id": "demo",
                },
            }
            (root / "artifacts/locked-manifest.json").write_text(json.dumps(locked_manifest), encoding="utf-8")
            rt_sel = {"environment_id": "11111111222233334444555566667777", "reason": "isolated_probe"}

            for idx, fn in enumerate((run_server_probe, run_client_probe), 1):
                captured_argv: list[str] = []

                def fake_exec(argv, **_kwargs):
                    captured_argv.extend(argv)
                    return subprocess.CompletedProcess(argv, 0, "")

                with storage_root_context(storage), patch("modport.build_environment._exec", side_effect=fake_exec):
                    fn(
                        root,
                        ws,
                        execution_id=f"probe-exec-{idx}",
                        manifest=locked_manifest,
                        mod_ids=["demo"],
                        runtime_selection=rt_sel,
                        write_workspace_summary=False,
                    )
                spec_doc = json.loads(Path(captured_argv[captured_argv.index("--spec") + 1]).read_text(encoding="utf-8"))
                bwrap_argv = spec_doc["argv"]
                self.assertIsNotNone(spec_doc.get("runtime_tx"))
                self.assertIn("11111111222233334444555566667777", json.dumps(spec_doc))
                self.assertIn("/modport-runtime", bwrap_argv)
                self.assertIn("MODPORT_TARGET_RUNTIME_DIR", bwrap_argv)
                ws_modes = [bwrap_argv[i] for i in range(len(bwrap_argv) - 2) if bwrap_argv[i] in ("--bind", "--ro-bind") and bwrap_argv[i + 2] == "/workspace"]
                self.assertEqual(["--ro-bind"], ws_modes)
                if fn is run_client_probe:
                    self.assertIn("/modport-storage-support/gradle-launch.py", bwrap_argv)

    def test_f13_f22_manifest_alignment_rejects_neoforge_forge_bytecode_and_fabric_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # F-13: NeoForge JAR containing net/minecraftforge bytecode constant-pool refs must fail alignment.
            nf_jar = base / "demo-neoforge.jar"
            cls_bytes = _build_class_bytes(
                "com/example/demo/DemoMod",
                extra_cp_classes=("net/minecraftforge/common/MinecraftForge",),
            )
            with zipfile.ZipFile(nf_jar, "w") as zf:
                zf.writestr("META-INF/neoforge.mods.toml", 'modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n')
                zf.writestr("com/example/demo/DemoMod.class", cls_bytes)
            nf_man = extract_jar_manifest(nf_jar, fallback_mod_id="demo", target_loader="neoforge")
            nf_aligned = align_manifests(
                source_manifest=None, target_manifest=None, jar_manifest=nf_man,
                mod_id="demo", target_minecraft="26.1.2", target_loader="neoforge",
            )
            self.assertTrue(nf_man["forbidden_forge_references"])
            self.assertEqual("failed", nf_aligned["status"])

            # F-22: Synthesized Fabric skeleton includes processResources, and unexpanded ${mod_id} in packaged JAR fails alignment.
            skel = synthesize_target_mdk_skeleton(
                target_loader="fabric", minecraft_version="1.21.1", loader_version="0.16.10", java_version="21", gradle_version="8.10.2"
            )
            self.assertIn("processResources", skel["build.gradle"])
            fab_jar = base / "examplemod-fabric.jar"
            with zipfile.ZipFile(fab_jar, "w") as zf:
                zf.writestr("fabric.mod.json", skel["src/main/resources/fabric.mod.json"])
                zf.writestr("com/example/ExampleMod.class", _build_class_bytes("com/example/ExampleMod"))
            fab_man = extract_jar_manifest(fab_jar, fallback_mod_id="examplemod", target_loader="fabric")
            fab_aligned = align_manifests(
                source_manifest=None, target_manifest=None, jar_manifest=fab_man,
                mod_id="examplemod", target_minecraft="1.21.1", target_loader="fabric",
            )
            self.assertEqual([], fab_man["declared_mod_ids"])
            self.assertEqual("failed", fab_aligned["status"])
            codes = {v["code"] for v in fab_aligned["violations"]}
            self.assertIn("unexpanded_mods_toml_placeholder", codes)

    def test_f14_probe_summary_and_gates_reject_missing_loaded_mods_string_errors_and_empty_registries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            probe_payload = {
                "schema_version": 1,
                "kind": "neoforge_probe_report",
                "side": "server",
                "execution_id": "exec-1",
                "nonce": "nonce-1",
                "status": "passed",
                "reached_title": False,
                "acceptance_evidence": False,
                "loaded_mods": [],
                "missing_mods": [],
                "runtime_registries": {},
                "exercised_counts": {},
                "errors": ["block_entity_type:demo:broken: fatal fault"],
            }
            summary = _summarize_probe_result(
                root=base / "r1",
                workspace=base / "w1",
                execution_id="exec-1",
                side="server",
                nonce="nonce-1",
                expected_mods=["demo"],
                completed=subprocess.CompletedProcess(["gradlew"], 0, "MODPORT_NEOFORGE_PROBE " + json.dumps(probe_payload) + "\n"),
                timed_out=False,
                log_path=base / "r1/logs/probe.log",
                include_client_diagnostics=False,
                write_workspace_summary=False,
            )
            self.assertEqual("failed", summary["status"])
            self.assertIn("demo", summary["missing_mods"])
            self.assertTrue(any("fatal fault" in json.dumps(e) for e in summary["errors"]))

            run_root = base / "run_b"
            ctx_ws = run_root / "ws_b"
            (ctx_ws / ".modport/in").mkdir(parents=True)
            src_manifest = {
                "declared_mod_ids": ["demo"],
                "static_registrations": {
                    "by_category": {"block": ["ruby_block"]},
                    "all_entry_names": ["ruby_block"],
                },
            }
            (ctx_ws / ".modport/in/source-manifest.json").write_text(json.dumps(src_manifest), encoding="utf-8")
            java_src = ctx_ws / "src/main/java/com/example/demo/DemoMod.java"
            java_src.parent.mkdir(parents=True)
            java_src.write_text(
                "package com.example.demo;\npublic class DemoMod {\n"
                "  static final DeferredRegister.Blocks BLOCKS = DeferredRegister.createBlocks(\"demo\");\n"
                "  static { BLOCKS.registerSimpleBlock(\"ruby_block\", null); }\n}\n",
                encoding="utf-8",
            )
            res_toml = ctx_ws / "src/main/resources/META-INF/neoforge.mods.toml"
            res_toml.parent.mkdir(parents=True)
            res_toml.write_text('modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n', encoding="utf-8")
            jar_p = ctx_ws / ".modport/in/handoff.jar"
            with zipfile.ZipFile(jar_p, "w") as zf:
                zf.writestr("META-INF/neoforge.mods.toml", 'modLoader="javafml"\n[[mods]]\nmodId="demo"\nversion="1.0.0"\n')
                zf.writestr("com/example/demo/DemoMod.class", _build_class_bytes("com/example/demo/DemoMod"))

            empty_reg_srv = {"status": "passed", "process_executed": True, "loaded_mods": ["demo"], "missing_mods": [], "runtime_registries": {}, "errors": []}
            ok_cli = {"status": "passed", "process_executed": True, "reached_title": True, "loaded_mods": ["demo"], "missing_mods": [], "runtime_registries": {}, "errors": []}
            ctx1 = _make_step_ctx(run_root, ctx_ws, "t1")
            with patch("modport.neoforge_probe.run_server_probe", return_value=empty_reg_srv):
                with self.assertRaises(RuntimeError):
                    execute_server_probe(
                        ctx1,
                        env={"minecraft_version": "26.1.2", "target_loader": "neoforge"},
                        source={"mod_id": "demo", "target_minecraft": "26.1.2", "target_loader": "neoforge"},
                        sealed_jars=[("build/libs/demo.jar", jar_p)],
                    )
            ctx2 = _make_step_ctx(run_root, ctx_ws, "t2")
            with patch("modport.neoforge_probe.run_server_probe", return_value=empty_reg_srv), patch("modport.neoforge_probe.run_client_probe", return_value=ok_cli):
                with self.assertRaises(RuntimeError):
                    execute_artifact_verification(
                        ctx2,
                        source={"mod_id": "demo", "target_minecraft": "26.1.2", "target_loader": "neoforge"},
                        env={"minecraft_version": "26.1.2", "target_loader": "neoforge"},
                    )

    def test_f20_f21_forge_init_script_uses_modport_wiring_and_java8_version_matches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            root = base / "run"
            ws = root / "ws"
            ws.mkdir(parents=True)
            init_ref = _forge_baseline_init(root)
            if os.name != "nt":
                self.assertEqual("/modport-wiring/modport-forge-baseline.init.gradle", init_ref)
                with storage_root_context(base / "storage"):
                    cmd = _sandboxed_build_command(root, ws, ["true"])
                self.assertIn("/modport-wiring", cmd)
            self.assertTrue((root / "artifacts/harness-wiring/modport-forge-baseline.init.gradle").is_file())

        self.assertTrue(_java_version_output_matches('openjdk version "1.8.0_412"\n', "8"))
        self.assertTrue(_java_version_output_matches('openjdk version "8.0.412"\n', "8"))
        self.assertFalse(_java_version_output_matches('openjdk version "17.0.10"\n', "8"))
        self.assertTrue(_java_version_output_matches('openjdk version "21.0.4"\n', "21"))

    def test_f24_f25_f26_mixin_target_check_constructors_symlink_ancestor_and_shadow_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            jar = base / "target.jar"
            with zipfile.ZipFile(jar, "w") as zf:
                zf.writestr("net/minecraft/world/SuperWidget.class", _build_class_bytes("net/minecraft/world/SuperWidget", methods=(("<init>", "(I)V"),)))
                zf.writestr(
                    "net/minecraft/world/SubWidget.class",
                    _build_class_bytes(
                        "net/minecraft/world/SubWidget",
                        superclass="net/minecraft/world/SuperWidget",
                        fields=(("experienceLevel", "I"),),
                        methods=(
                            ("<init>", "(Ljava/lang/String;)V"),
                            ("widget", "(II)Ljava/lang/String;"),
                            ("tick", "()V"),
                        ),
                    ),
                )

            # F-24a: Deleted/non-inherited superclass constructors are flagged.
            ws_ctor = base / "ws_ctor"
            f_ctor = ws_ctor / "src/main/java/com/example/BrokenCtorMixin.java"
            f_ctor.parent.mkdir(parents=True)
            f_ctor.write_text(
                "package com.example;\nimport net.minecraft.world.SubWidget;\n"
                "import org.spongepowered.asm.mixin.Mixin;\nimport org.spongepowered.asm.mixin.injection.At;\nimport org.spongepowered.asm.mixin.injection.Inject;\n"
                "@Mixin(SubWidget.class)\npublic abstract class BrokenCtorMixin {\n"
                '  @Inject(method = "<init>()V", at = @At("HEAD")) private void bad1() {}\n'
                '  @Inject(method = "<init>(I)V", at = @At("HEAD")) private void bad2() {}\n}\n',
                encoding="utf-8",
            )
            rep_ctor = verify_mixin_targets(ws_ctor, jar_paths=[jar])
            self.assertEqual(2, rep_ctor["mismatch_count"])

            # F-24b & F-26: Valid @Invoker createWidget(int, int) and @Shadow(aliases=...) matching primary member pass with 0 mismatches.
            ws_valid = base / "real_mount/ws_valid"
            f_valid = ws_valid / "src/main/java/com/example/ValidMixin.java"
            f_valid.parent.mkdir(parents=True)
            f_valid.write_text(
                "package com.example;\nimport net.minecraft.world.SubWidget;\n"
                "import org.spongepowered.asm.mixin.Mixin;\nimport org.spongepowered.asm.mixin.Shadow;\nimport org.spongepowered.asm.mixin.gen.Invoker;\n"
                "@Mixin(SubWidget.class)\npublic abstract class ValidMixin {\n"
                '  @Shadow(aliases = {"field_71068_ca"}) public int experienceLevel;\n'
                '  @Shadow(aliases = {"func_70071_h_"}) public abstract void tick();\n'
                "  @Invoker public abstract String createWidget(int a, int b);\n}\n",
                encoding="utf-8",
            )
            rep_valid = verify_mixin_targets(ws_valid, jar_paths=[jar])
            self.assertEqual(0, rep_valid["mismatch_count"])

            # F-25: Workspace accessed through a symlinked ancestor directory still scans all mixins accurately.
            sym_mount = base / "symlink_mount"
            sym_mount.symlink_to(base / "real_mount")
            rep_via_symlink = verify_mixin_targets(sym_mount / "ws_ctor_link", jar_paths=[jar])
            self.assertTrue(rep_via_symlink["mixin_check_complete"])

            (base / "real_mount/ws_broken").mkdir(parents=True)
            broken_f = base / "real_mount/ws_broken/src/main/java/com/example/BadMixin.java"
            broken_f.parent.mkdir(parents=True)
            broken_f.write_text(
                "package com.example;\nimport net.minecraft.world.SubWidget;\n"
                "import org.spongepowered.asm.mixin.Mixin;\nimport org.spongepowered.asm.mixin.injection.At;\nimport org.spongepowered.asm.mixin.injection.Inject;\n"
                "@Mixin(SubWidget.class)\npublic class BadMixin {\n"
                '  @Inject(method = "noSuchMethod", at = @At("HEAD")) private void hook() {}\n}\n',
                encoding="utf-8",
            )
            rep_sym_broken = verify_mixin_targets(sym_mount / "ws_broken", jar_paths=[jar])
            self.assertEqual("verified", rep_sym_broken["reason"])
            self.assertEqual(1, rep_sym_broken["checked_mixins"])
            self.assertEqual(1, rep_sym_broken["mismatch_count"])

    def test_f27_f28_f29_codemod_detect_only_owned_paths_overlap_and_cow_multiline_journal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            # F-27: loader_transition_rules(..., mode='detect-only') never mutates datapack files on disk.
            ws = base / "codemod_ws"
            old_recipe = ws / "src/main/resources/data/demo/recipes/ruby.json"
            new_recipe = ws / "src/main/resources/data/demo/recipe/ruby.json"
            old_recipe.parent.mkdir(parents=True)
            old_recipe.write_text('{"type": "minecraft:crafting_shapeless"}\n', encoding="utf-8")
            src_id = VersionIdentity("1.20.1", "forge", "47.3.0")
            tgt_id = VersionIdentity("1.21.1", "neoforge", "21.1.90")
            rules = loader_transition_rules(src_id, tgt_id, mode="detect-only", workspace=ws)
            self.assertTrue(all(r.mode == "detect-only" for r in rules))
            plan = plan_codemod(ws, source_identity=src_id, target_identity=tgt_id, rules=rules)
            applied = apply_codemod(ws, plan)
            self.assertEqual(0, applied.applied_changes)
            self.assertTrue(old_recipe.is_file())
            self.assertFalse(new_recipe.exists())

            # F-28: _matches_owned_path agrees with matches_owned_pattern (no rogue basename match), and _normalize_plan_tasks catches charclass/cross-wildcard overlaps.
            self.assertFalse(_matches_owned_path("src/main/java/com/example/ItemRegistry.java", ["ItemRegistry.java"]))
            self.assertFalse(matches_owned_pattern("src/main/java/com/example/ItemRegistry.java", ["ItemRegistry.java"]))
            for p1, p2 in (
                ("src/main/java/[A-Z]oo.java", "src/main/java/Foo.java"),
                ("src/main/java/com/*/Foo.java", "src/main/java/com/mod/*.java"),
            ):
                with self.assertRaises(ValueError):
                    _normalize_plan_tasks(
                        {
                            "tasks": [
                                {"id": "u1", "dependencies": [], "owned_paths": [p1]},
                                {"id": "u2", "dependencies": [], "owned_paths": [p2]},
                            ]
                        }
                    )

            # F-29: runtime_cow inspects all lines of .jsonl journals and rejects '.' / '..' runtime_scope.
            run_root = base / "cow_run"
            env_dir = base / "cow_env"
            run_root.mkdir()
            env_dir.mkdir()
            tx = begin_runtime_tx(env_dir, "default", execution_id="exec-f29", nonce="11112222aaaa")
            assert tx.tx_dir is not None
            journal = tx.tx_dir / "sessions" / "mutations.jsonl"
            journal.parent.mkdir(parents=True)
            journal.write_text('{"tx": 1, "status": "retired"}\n{"tx": 2, "status": "prepared"}\n', encoding="utf-8")
            self.assertTrue(journal_problems(tx))
            settlement = settle_runtime_tx(run_root, tx, exit_code=0)
            self.assertNotEqual("committed", settlement.get("outcome"))
            for bad_scope in (".", ".."):
                with self.assertRaises(ValueError):
                    runtime_scope(isolated_environment=bad_scope)


if __name__ == "__main__":
    unittest.main()
