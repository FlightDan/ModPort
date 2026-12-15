"""Unit tests for thin stateless AgentApp mounting, StructuredRoleAdapter, and run-level zero budgets."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import json
import threading
import unittest

from dispatcher_sdk.agents.model_client import ModelTurnResponse, ToolCallRequest
from dispatcher_sdk.core.budget import BudgetSpec
from dispatcher_sdk.workflows import SupervisionPolicy, WorkflowContext, WorkflowEngine, step, workflow

from modport.agent_runtime import build_agent_app
from modport.triad_contracts import AGENT_ROLES


class _ScriptedRoleModelClient:
    """Thread-safe scripted ModelClient driving real AgentApp + DurableAgentRuntime turns."""

    def __init__(self, violate_owned_paths_once: bool = False) -> None:
        self._lock = threading.Lock()
        self.calls: list[dict] = []
        self._coder_attempts: dict[str, int] = {}
        self._review_rounds = 0
        self._violate_once = violate_owned_paths_once

    def complete_turn(self, messages, tools, *, model: str, **kwargs) -> ModelTurnResponse:
        del tools, kwargs
        user_msgs = [m for m in messages if m.get("role") == "user"]
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        last_role = messages[-1].get("role")
        first_user = str(user_msgs[0].get("content") or "") if user_msgs else ""
        with self._lock:
            self.calls.append({"model": model, "msg_count": len(messages)})

        if "allowed_rework_targets" in first_user or any(m.get("name") == "decide" for m in tool_msgs):
            if last_role == "user":
                with self._lock:
                    self._review_rounds += 1
                    rnum = self._review_rounds
                if rnum == 1:
                    return ModelTurnResponse(
                        text="",
                        tool_calls=[
                            ToolCallRequest(
                                id="tc-dec-rework",
                                name="decide",
                                arguments={"action": "rework", "target": "coder[u1]", "instructions": "refine u1"},
                            ),
                        ],
                        input_tokens=40,
                        output_tokens=20,
                    )
                return ModelTurnResponse(
                    text="",
                    tool_calls=[
                        ToolCallRequest(id="tc-dec-ok", name="decide", arguments={"action": "ok", "reason": "verified"}),
                    ],
                    input_tokens=40,
                    output_tokens=15,
                )
            return ModelTurnResponse(text="", tool_calls=[], input_tokens=10, output_tokens=5)

        if '"unit": "u1"' in first_user or '"unit":"u1"' in first_user or '"unit": "u2"' in first_user or '"unit":"u2"' in first_user:
            uid = "u1" if ('"unit": "u1"' in first_user or '"unit":"u1"' in first_user) else "u2"
            if last_role == "user":
                with self._lock:
                    attempt = self._coder_attempts.get(uid, 0) + 1
                    self._coder_attempts[uid] = attempt
                bad_touch = "src/other/Forbidden.java" if (self._violate_once and uid == "u1" and attempt == 1) else f"src/{uid}/ModPart.java"
                return ModelTurnResponse(
                    text="",
                    tool_calls=[
                        ToolCallRequest(
                            id=f"tc-write-code-{uid}-{attempt}",
                            name="write",
                            arguments={"path": f"src/{uid}/ModPart.java", "content": f"class ModPart_{uid}_{attempt} {{}}\n"},
                        ),
                        ToolCallRequest(
                            id=f"tc-write-rep-{uid}-{attempt}",
                            name="write",
                            arguments={
                                "path": ".modport/goal-reports/report.json",
                                "content": f'{{"unit": "{uid}", "touched_files": ["{bad_touch}"]}}\n',
                            },
                        ),
                    ],
                    input_tokens=50,
                    output_tokens=30,
                )
            return ModelTurnResponse(
                text=f'{{"unit": "{uid}", "status": "completed", "touched_files": ["src/{uid}/ModPart.java"]}}',
                tool_calls=[],
                input_tokens=20,
                output_tokens=15,
            )

        return ModelTurnResponse(text='{"action": "ok", "reason": "supervisor fallback"}', tool_calls=[], input_tokens=10, output_tokens=10)


@step(
    name="seed_dev",
    declared_artifacts={
        "coder_goal": ".modport/out/coder-goal.json",
        "normalized_dev_plan": ".modport/out/development-plan.json",
        "locked_manifest": ".modport/out/locked-manifest.json",
        "manifest_alignment_report": ".modport/out/manifest-alignment-report.json",
        "target_build_log": ".modport/out/target-build.log",
        "neoforge_server_probe_report": ".modport/out/neoforge-server-probe-report.json",
        "neoforge_client_probe_report": ".modport/out/neoforge-client-probe-report.json",
    },
    produces_git_commit=True,
)
def _seed_dev(ctx) -> dict:
    for rel, txt in (
        (".modport/out/coder-goal.json", '{"task_id": "u1"}\n'),
        (".modport/out/development-plan.json", '{"tasks": []}\n'),
        (".modport/out/locked-manifest.json", '{"minecraft_version": "1.21.1"}\n'),
        (".modport/out/manifest-alignment-report.json", '{"status": "passed"}\n'),
        (".modport/out/target-build.log", "BUILD SUCCESSFUL\n"),
        (".modport/out/neoforge-server-probe-report.json", '{"status": "unverified"}\n'),
        (".modport/out/neoforge-client-probe-report.json", '{"status": "unverified"}\n'),
        ("README.txt", "base\n"),
    ):
        p = ctx.workspace / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt, encoding="utf-8")
    return {
        "product_state": "produced",
        "preparation_status": "applied",
        "changed_paths": ["README.txt"],
        "status": "passed",
        "needs_integration_fix": False,
        "merged_head_sha": "a" * 40,
        "primary_jar_rel": "build/libs/mod.jar",
        "jar_count": 1,
        "alignment_status": "passed",
        "preflight_status": "passed",
        "server_probe_status": "unverified",
        "client_probe_status": "unverified",
        "impl": {
            "development_base": "a" * 40,
            "tasks": [
                {"id": "u1", "dependencies": [], "owned_paths": ["src/u1/**"]},
                {"id": "u2", "dependencies": [], "owned_paths": ["src/u2/**"]},
            ],
            "unit_ids": ["u1", "u2"],
        },
        "env": {"minecraft_version": "1.21.1", "neoforge_version": "21.1.1", "java_version": 21, "gradle_version": "8.11"},
        "build": {"status": "passed", "primary_jar_rel": "build/libs/mod.jar", "jar_count": 1, "alignment_status": "passed"},
    }


class AgentRuntimeIntegrationTests(unittest.TestCase):
    def test_parallel_coders_rework_session_continuity_and_owned_paths_isolation(self) -> None:
        role_coder = AGENT_ROLES["coder"]
        role_review = AGENT_ROLES["code_review"]

        @workflow
        async def _mini_wf(ctx: WorkflowContext) -> dict:
            seed = await _seed_dev()
            c1_t = role_coder["u1"](
                impl=seed.data["impl"],
                deps=[],
                env=seed.data["env"],
                unit="u1",
                base=seed,
            )
            c2_t = role_coder["u2"](
                impl=seed.data["impl"],
                deps=[],
                env=seed.data["env"],
                unit="u2",
                base=seed,
            )
            for turn in ctx.converge("mini_conv", max_rounds=3):
                snaps = await ctx.all([c1_t, c2_t])
                if await turn.decide(role_review, build=seed, verify=seed, coders=snaps, base_commit=seed):
                    break
            final_snaps = await ctx.all([c1_t, c2_t])
            return {"u1": final_snaps[0].data, "u2": final_snaps[1].data}

        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            client = _ScriptedRoleModelClient()
            app = build_agent_app(run_dir, model_client=client)
            engine = WorkflowEngine(app.state_dir, agent_app=app, enable_dbos=True)
            try:
                engine.configure_run_budget("run-live", BudgetSpec(agent_calls=10, tokens=100_000))
                wf_run = engine.run(_mini_wf, run_id="run-live")
                self.assertEqual("succeeded", wf_run.status, wf_run.error)
                self.assertFalse((run_dir / "worktree").exists())
                # Verify coder[u1] reworked across rev 1 -> rev 2 with identical session_id
                s1 = engine.store.get_snapshot("run-live", "root/coder[u1]", 1)
                s2 = engine.store.get_snapshot("run-live", "root/coder[u1]", 2)
                self.assertIsNotNone(s1)
                self.assertIsNotNone(s2)
                self.assertEqual(s1["session_id"], s2["session_id"])
            finally:
                engine.close()
                app.close()

    def test_zero_agent_budget_aborts_immediately_without_supervisor_call(self) -> None:
        role_coder = AGENT_ROLES["coder"]
        role_sup = AGENT_ROLES["supervisor"]

        @workflow(supervision=SupervisionPolicy(supervisor=role_sup, max_retries=1))
        async def _zero_wf(ctx: WorkflowContext) -> dict:
            seed = await _seed_dev()
            c1 = await role_coder["u1"](
                impl=seed.data["impl"],
                deps=[],
                env=seed.data["env"],
                unit="u1",
                base=seed,
            )
            return c1.data

        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "zero-run"
            run_dir.mkdir()
            client = _ScriptedRoleModelClient()
            app = build_agent_app(run_dir, model_client=client)
            engine = WorkflowEngine(app.state_dir, agent_app=app, enable_dbos=True)
            try:
                engine.configure_run_budget("run-zero", BudgetSpec(agent_calls=0, tokens=0))
                wf_run = engine.run(_zero_wf, run_id="run-zero")
                self.assertEqual("failed", wf_run.status)
                self.assertEqual([], client.calls)
                snap = engine.budget.snapshot(engine.run_budget_scope_id("run-zero"))
                self.assertEqual(0, snap["used"]["agent_calls"])
            finally:
                engine.close()
                app.close()

    def test_role_tools_block_settled_ticket_dark_box_undeclared_artifacts_and_disk_lying(self) -> None:
        from dispatcher_sdk.agents.ports import RuntimeRequest
        from dispatcher_sdk.core.errors import AdapterError
        from dispatcher_sdk.workspace.git_store import GitStore
        from modport.agent_runtime import AgentRuntimeContext, StructuredRoleAdapter, build_custom_tools

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            (root / "artifacts").mkdir(parents=True)
            (root / "artifacts/secret-rubric.json").write_text('{"secret":1}\n', encoding="utf-8")
            ws = root / "workspaces/ephem-coder"
            (ws / ".modport/in").mkdir(parents=True)
            (ws / ".modport/in/allowed.json").write_text('{"declared":true}\n', encoding="utf-8")

            from modport.opencode_shell_mcp import execute_workspace_tool

            rt_ctx = AgentRuntimeContext(run_dir=root)
            tools = build_custom_tools(rt_ctx)
            with self.assertRaises(PermissionError):
                tools["proof"]["handler"]({}, {"workspace": str(ws), "agent": "coder"})
            with self.assertRaisesRegex(RuntimeError, "confined to declared .modport/in/"):
                execute_workspace_tool(rt_ctx, ws, "read_run_artifact", {"path": "artifacts/secret-rubric.json"}, agent="coder")
            ok_in = execute_workspace_tool(rt_ctx, ws, "read_run_artifact", {"path": ".modport/in/allowed.json"}, agent="coder")
            self.assertIn('"declared":true', ok_in["content_utf8"])

            # StructuredRoleAdapter must inspect actual workspace changes against base_sha, not just LLM self-reported touched_files
            gstore = GitStore(root / ".modport/sdk/.sdk/git/repo.git")
            base_ref = gstore.commit_synthetic(base_sha=None, files={"build.gradle": "// clean\n"}, ticket_id="base", rev=1)
            coder_ws = root / "workspaces/lying-coder"
            gstore.checkout_workspace(coder_ws, base_ref.head_sha)
            (coder_ws / "build.gradle").write_text("// covert unowned edit\n", encoding="utf-8")
            (coder_ws / ".modport/goal-reports").mkdir(parents=True, exist_ok=True)
            (coder_ws / ".modport/goal-reports/report.json").write_text('{"touched_files":["src/u1/Ok.java"]}', encoding="utf-8")
            req = RuntimeRequest(
                invocation_id="inv-lie",
                agent="coder",
                config={},
                prompt="",
                input={"unit": "u1", "goal": {"owned_paths": ["src/u1/**"]}},
                workspace=coder_ws,
                state_dir=root / ".modport/sdk",
                session_id="s1",
                deadline=None,
                metadata={"_sdk_internal_ephemeral": {"git_dir": str(gstore.repo_path), "base_sha": base_ref.head_sha}},
            )
            with self.assertRaisesRegex(AdapterError, "owned_paths"):
                StructuredRoleAdapter()._finalize_output(req, '{"unit":"u1","touched_files":["src/u1/Ok.java"]}')

    def test_supervisor_branch_fault_receives_submit_decision_and_recovers(self) -> None:
        class _RetrySupervisorClient:
            def __init__(self) -> None:
                self.seen_tools: list[list[str]] = []
                self.faults: list[str] = []

            def complete_turn(self, messages, tools, *, model: str, **kwargs) -> ModelTurnResponse:
                del model, kwargs
                self.seen_tools.append([str(t.get("name") or "") for t in (tools or ())])
                if messages[-1].get("role") == "user":
                    self.faults.append(str(messages[-1].get("content") or ""))
                    return ModelTurnResponse(
                        text="",
                        tool_calls=[
                            ToolCallRequest(
                                id="tc-sup-retry",
                                name="decide",
                                arguments={"action": "retry", "reason": "recover faulted step"},
                            )
                        ],
                        input_tokens=30,
                        output_tokens=15,
                    )
                return ModelTurnResponse(text="", tool_calls=[], input_tokens=10, output_tokens=5)

        attempts = [0]

        @step(name="flaky_build_step")
        def _flaky_step(ctx) -> dict:
            del ctx
            attempts[0] += 1
            if attempts[0] == 1:
                raise RuntimeError("target_build_failed: synthetic failure")
            return {"status": "passed"}

        @workflow(supervision=SupervisionPolicy(supervisor=AGENT_ROLES["supervisor"], max_retries=2))
        async def _wf(ctx: WorkflowContext) -> dict:
            del ctx
            snap = await _flaky_step()
            return snap.data

        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-sup"
            run_dir.mkdir()
            client = _RetrySupervisorClient()
            app = build_agent_app(run_dir, model_client=client)
            engine = WorkflowEngine(app.state_dir, agent_app=app, enable_dbos=True)
            try:
                wf_run = engine.run(_wf, run_id="run-sup-retry")
                self.assertEqual("succeeded", wf_run.status, wf_run.error)
                self.assertEqual(2, attempts[0])
                self.assertTrue(client.seen_tools)
                self.assertIn("decide", client.seen_tools[0])
                self.assertIn("target_build_failed: synthetic failure", client.faults[0])
            finally:
                engine.close()
                app.close()

    def test_coder_prose_touched_files_summary_does_not_trigger_false_owned_paths_violation(self) -> None:
        import json
        from dispatcher_sdk.agents.ports import RuntimeRequest
        from dispatcher_sdk.core.errors import AdapterError
        from modport.agent_runtime import StructuredRoleAdapter

        with TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            (ws / ".modport/in").mkdir(parents=True)
            (ws / ".modport/goal-reports").mkdir(parents=True)
            (ws / ".modport/in/coder-goal.json").write_text(
                '{"task_id": "u1", "owned_paths": ["src/u1/**"]}',
                encoding="utf-8",
            )
            (ws / ".modport/goal-reports/report.json").write_text(
                '{"unit": "u1", "status": "completed", "touched_files": ["src/u1/Alpha.java", "src/u1/Beta.java"]}',
                encoding="utf-8",
            )
            req = RuntimeRequest(
                invocation_id="inv-prose-1",
                agent="coder",
                config={},
                prompt="",
                input={"unit": "u1"},
                workspace=ws,
                state_dir=Path(tmp) / "sdk",
                session_id="s1",
                deadline=None,
                metadata={},
            )
            prose = "62 owned Java files; full list recorded in .modport/goal-reports/report.json"
            out = StructuredRoleAdapter()._finalize_output(
                req,
                json.dumps({"unit": "u1", "status": "completed", "touched_files": prose}),
            )
            self.assertEqual("u1", out["unit"])
            self.assertEqual(["src/u1/Alpha.java", "src/u1/Beta.java"], out["touched_files"])

            (ws / ".modport/goal-reports/report.json").write_text(
                '{"unit": "u1", "status": "completed", "touched_files": ["src/other/Rogue.java"]}',
                encoding="utf-8",
            )
            with self.assertRaises(AdapterError) as bad_err:
                StructuredRoleAdapter()._finalize_output(
                    req,
                    json.dumps({"unit": "u1", "status": "completed", "touched_files": prose}),
                )
            self.assertEqual("owned_paths_violation", bad_err.exception.code)

    def test_embedded_vendor_skills_and_escalation_audit_model_policy_and_blob_evidence(self) -> None:
        from modport.agent_runtime import AgentRuntimeContext, build_spec_with_model_policy
        from modport.model_policy import load_model_config, resolve_model
        from modport.opencode_shell_mcp import execute_workspace_tool
        from modport.prompts import READONLY_ROLES, STAGE_PROMPTS, role_prompt_text
        from modport.sdk_workflows import open_modport_workflow_engine

        for role_name in STAGE_PROMPTS:
            prompt = role_prompt_text(role_name)
            self.assertLessEqual(len(prompt), 12_000, f"{role_name} exceeded prompt budget")
            if role_name in READONLY_ROLES:
                self.assertNotIn("MODPORT_TARGET_RUNTIME_DIR", prompt)
            if role_name == "coder":
                self.assertIn("Preserve observable behavior", prompt)
            self.assertNotIn("superpowers-handoff", prompt)
            self.assertNotIn("artifacts/diagnostics/target-build.log", prompt)
            self.assertNotIn("MODPORT_GRADLE_LAUNCHER", prompt)

        with TemporaryDirectory() as cfg_tmp:
            cfg_file = Path(cfg_tmp) / "test-modport-models.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "default": {"model": "openai/gpt-5.4", "reasoning_effort": "medium"},
                        "roles": {"supervisor": {"model": "openai/gpt-5.4", "reasoning_effort": "medium"}},
                        "stages": {},
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_model_config(cfg_file)
        self.assertEqual(("openai/gpt-5.4", "medium"), resolve_model(cfg, "supervisor"))
        spec = build_spec_with_model_policy(cfg)
        self.assertEqual("openai/gpt-5.4", spec["agents"]["supervisor"]["runtime"]["model"])
        self.assertEqual("medium", spec["agents"]["supervisor"]["runtime"]["reasoning"])
        self.assertNotIn("escalation_audit", spec["agents"])

        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-blob-ev"
            ws = run_dir / "workspaces" / "audit"
            ws.mkdir(parents=True)
            eng = open_modport_workflow_engine(run_dir, enable_dbos=False)
            try:
                eng.store.create_or_get_run("r-blob-ev", "modport_migration_workflow", {})
                trow, _ = eng.store.register_or_invalidate_ticket(
                    run_id="r-blob-ev",
                    ticket_id="root/coder[__integrate__]",
                    scope_path="root",
                    role="coder",
                    instance_key="__integrate__",
                    kind="role",
                    reworkable=True,
                    owner_loop_key=None,
                    input_digest="d1",
                    input_lineage=[],
                    payload={},
                )
                handle = eng.blobs.put_text(
                    '{"unit": "__integrate__", "summary": "target error belongs to unit u2"}\n',
                    name="coder_goal_report",
                    source_path=".modport/goal-reports/report.json",
                )
                eng.store.settle_ticket(
                    run_id="r-blob-ev",
                    ticket_id="root/coder[__integrate__]",
                    rev=int(trow["current_rev"]),
                    role="coder",
                    instance_key="__integrate__",
                    input_digest="d1",
                    input_lineage=[],
                    data={"unit": "__integrate__", "status": "completed", "touched_files": []},
                    artifacts={"coder_goal_report": handle.to_dict()},
                    git_commit=None,
                    session_id=None,
                    invocation_id=None,
                )
            finally:
                eng.close()

            rt_ctx = AgentRuntimeContext(run_dir=run_dir)
            ev = execute_workspace_tool(
                rt_ctx,
                ws,
                "retrieve_producer_evidence",
                {"producer_id": "coder[__integrate__]", "path": ".modport/goal-reports/report.json"},
                agent="supervisor",
            )
            self.assertIn("belongs to unit u2", ev["content"])

    def test_phase1_d3_d4_tool_whitelist_readonly_shell_and_anthropic_settings(self) -> None:
        import json
        import os
        from unittest.mock import patch

        from dispatcher_sdk.agents.model_client import ModelTurnResponse, ToolCallRequest
        from modport.agent_runtime import (
            AgentRuntimeContext,
            ROLE_ALLOWED_CUSTOM_TOOLS,
            build_agent_app,
            build_custom_tools,
        )
        from modport.desktop_model_settings import provider_key_environment, validate_providers
        from modport.opencode_provider import managed_provider_config
        from modport.opencode_shell_mcp import _READ_ONLY_ROLES
        from modport.triad_contracts import MODPORT_AGENT_SPEC
        from modport.working_goal import working_goal_schema

        # D3.5: Readonly judge/supervisor roles disable shell in both spec and MCP dispatcher
        for ro_role in ("code_review", "skill_review", "supervisor"):
            self.assertEqual({"shell": False}, MODPORT_AGENT_SPEC["agents"][ro_role].get("tools"))
            self.assertIn(ro_role, _READ_ONLY_ROLES)

        # D3.6: Desktop settings accept native anthropic provider and map ANTHROPIC_API_KEY
        self.assertEqual("ANTHROPIC_API_KEY", provider_key_environment("anthropic"))
        validated = validate_providers(
            [
                {
                    "id": "anthropic",
                    "name": "Anthropic",
                    "api_type": "anthropic",
                    "base_url": "https://api.anthropic.com/v1",
                    "models": [
                        {
                            "id": "claude-opus-4-6",
                            "context_window": 200000,
                            "max_output_tokens": 32000,
                            "reasoning_efforts": ["medium", "high", "max"],
                        }
                    ],
                }
            ]
        )
        with patch.dict(
            os.environ,
            {
                "MODPORT_DESKTOP_PROVIDER_CONFIG": json.dumps(validated),
                "ANTHROPIC_API_KEY": "sk-ant-test",
            },
            clear=False,
        ):
            cat = managed_provider_config()
            self.assertEqual("@ai-sdk/anthropic", cat["anthropic"]["npm"])

        # D4: 1-Token canonical custom tools exposed cleanly per role without dead legacy prefixes
        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run-d4").resolve()
            root.mkdir(parents=True)
            tools_dict = build_custom_tools(AgentRuntimeContext(run_dir=root))
            self.assertEqual({"goal", "build", "graph", "archive", "proof"}, set(tools_dict))
            self.assertEqual(working_goal_schema(), tools_dict["goal"]["parameters"])
            self.assertIn("context", tools_dict["archive"]["parameters"]["properties"])
            self.assertIn("source_kind", tools_dict["archive"]["parameters"]["properties"])
            self.assertIn("/modport-minecraft-artifacts", tools_dict["archive"]["description"])
            self.assertIn("seed_ids", tools_dict["graph"]["parameters"]["properties"])
            self.assertIn("output", tools_dict["proof"]["parameters"]["properties"])

            seen_tools: dict[str, list[str]] = {}

            class _InspectToolsClient:
                def complete_turn(self, messages, tools, **_kw) -> ModelTurnResponse:
                    sys_txt = str(messages[0].get("content") or "")
                    tool_names = [str(t["name"]) for t in tools]
                    if "Inspect branch fault diagnostics" in sys_txt:
                        seen_tools["supervisor"] = tool_names
                        if messages[-1].get("role") == "user":
                            return ModelTurnResponse(
                                text="",
                                tool_calls=[
                                    ToolCallRequest(id="d1", name="decide", arguments={"action": "ok"})
                                ],
                            )
                        return ModelTurnResponse(text="", tool_calls=[])
                    if "Audit the migrated code tree" in sys_txt:
                        seen_tools["code_review"] = tool_names
                        if messages[-1].get("role") == "user":
                            return ModelTurnResponse(
                                text="",
                                tool_calls=[
                                    ToolCallRequest(id="d2", name="decide", arguments={"action": "ok"})
                                ],
                            )
                        return ModelTurnResponse(text="", tool_calls=[])
                    if "Migrate ONLY files matching your assigned unit" in sys_txt:
                        seen_tools["coder"] = tool_names
                        return ModelTurnResponse(text='{"unit": "u1", "status": "completed", "touched_files": []}')
                    return ModelTurnResponse(text='{"ok": true}', tool_calls=[])

            app = build_agent_app(root, model_client=_InspectToolsClient())
            try:
                ws_sup = root / "workspaces" / "sup"
                ws_sup.mkdir(parents=True)
                app.invoke(
                    "supervisor",
                    {"kind": "escalation_audit"},
                    workspace=ws_sup,
                    metadata={"decision_context": {"kind": "escalation_audit"}},
                ).wait(timeout=10.0)

                ws_ro = root / "workspaces" / "ro"
                ws_ro.mkdir(parents=True)
                app.invoke(
                    "code_review",
                    {"build": {}, "verify": {}},
                    workspace=ws_ro,
                    metadata={"decision_context": {"loop_key": "dev"}},
                ).wait(timeout=10.0)

                ws_c = root / "workspaces" / "c1"
                (ws_c / ".modport/goal-reports").mkdir(parents=True)
                (ws_c / ".modport/goal-reports/report.json").write_text(
                    '{"unit": "u1", "status": "completed", "touched_files": []}',
                    encoding="utf-8",
                )
                app.invoke("coder", {"unit": "u1"}, workspace=ws_c).wait(timeout=10.0)
            finally:
                app.close()

            self.assertIn("proof", seen_tools["supervisor"])
            self.assertIn("decide", seen_tools["supervisor"])
            self.assertNotIn("build", seen_tools["supervisor"])
            self.assertNotIn("publish", seen_tools["supervisor"])
            self.assertNotIn("shell", seen_tools["code_review"])
            self.assertNotIn("cmd", seen_tools["code_review"])
            self.assertNotIn("bash", seen_tools["code_review"])
            self.assertNotIn("build", seen_tools["code_review"])
            self.assertNotIn("proof", seen_tools["code_review"])
            self.assertNotIn("publish", seen_tools["code_review"])
            for native_ro in ("read", "ls", "glob", "grep"):
                self.assertIn(native_ro, seen_tools["code_review"])
            for expected_ro in ROLE_ALLOWED_CUSTOM_TOOLS["code_review"]:
                self.assertIn(expected_ro, seen_tools["code_review"])
            self.assertNotIn("proof", seen_tools["coder"])
            self.assertNotIn("goal", seen_tools["coder"])
            self.assertNotIn("publish", seen_tools["coder"])
            self.assertNotIn("bash", seen_tools["coder"])
            for native_rw in ("shell", "read", "edit", "write", "rm", "ls", "glob", "grep"):
                self.assertIn(native_rw, seen_tools["coder"])
            for coord_tool in ("agent_send", "agent_call", "agent_wait", "agent_cancel"):
                self.assertNotIn(coord_tool, seen_tools["coder"])
                self.assertNotIn(coord_tool, seen_tools["code_review"])
                self.assertNotIn(coord_tool, seen_tools["supervisor"])
            for expected_c in ROLE_ALLOWED_CUSTOM_TOOLS["coder"]:
                self.assertIn(expected_c, seen_tools["coder"])

    def test_phase1_d5_head_tail_truncation_and_triad_safe_unit_compile_slicing(self) -> None:
        import json
        import sys

        from dispatcher_sdk.agents.model_client import ModelTurnResponse
        from dispatcher_sdk.workflows import StepContext
        from dispatcher_sdk.workspace.blobs import BlobStore
        from dispatcher_sdk.workspace.git_store import GitStore
        from modport.agent_runtime import build_agent_app
        from modport.goal_planning import build_unit_goal_doc, slice_unit_compiler_diagnostics
        from modport.handlers import _bounded_failure_tail
        from modport.opencode_shell_mcp import _bounded_command

        # 1. _bounded_command retains both head and tail with inline [TRUNCATED ...] marker
        with TemporaryDirectory() as tmp:
            ws = Path(tmp) / "cmd-ws"
            ws.mkdir()
            py_cmd = [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('HEAD_ERR_MARKER\\n' + ('x' * 45000) + '\\nTAIL_SUMMARY_MARKER\\n')",
            ]
            res = _bounded_command(py_cmd, ws, timeout=10.0)
            self.assertTrue(res["stdout_truncated"])
            self.assertIn("HEAD_ERR_MARKER", res["stdout"])
            self.assertIn("TAIL_SUMMARY_MARKER", res["stdout"])
            self.assertIn("[TRUNCATED", res["stdout"])

            # 2. _bounded_failure_tail preserves head and tail
            big_log = Path(tmp) / "target-build.log"
            big_log.write_text("FIRST_JAVAC_ERROR\n" + ("y" * 50000) + "\nGRADLE_BUILD_FAILED_TAIL\n", encoding="utf-8")
            tail_txt = _bounded_failure_tail("", big_log, max_chars=2000)
            self.assertIn("FIRST_JAVAC_ERROR", tail_txt)
            self.assertIn("GRADLE_BUILD_FAILED_TAIL", tail_txt)
            self.assertIn("[TRUNCATED", tail_txt)

            # 3. slice_unit_compiler_diagnostics filters owned multi-line javac/kotlinc blocks
            sample_log = (
                "/workspace/src/main/java/com/mod/core/CoreApi.java:14: error: cannot find symbol\n"
                "    MissingType x;\n"
                "    ^\n"
                "  symbol:   class MissingType\n"
                "  location: class CoreApi\n"
                "/workspace/src/main/java/com/mod/feature/Feat.java:28: error: incompatible types: int cannot be converted to String\n"
                "    String s = 42;\n"
                "               ^\n"
                "> Task :compileJava FAILED\n"
            )
            sliced = slice_unit_compiler_diagnostics(sample_log, ["src/main/java/com/mod/feature/**"])
            self.assertEqual(1, sliced["owned_error_count"])
            self.assertEqual(1, sliced["other_error_count"])
            self.assertEqual(1, len(sliced["owned_blocks"]))
            self.assertIn("Feat.java:28: error:", sliced["owned_blocks"][0])
            self.assertIn("String s = 42;", sliced["owned_blocks"][0])
            self.assertNotIn("CoreApi.java", sliced["owned_blocks"][0])

            # 4. build_unit_goal_doc embeds owned initial_compile_errors
            step_ws = Path(tmp) / "goal-ws"
            (step_ws / ".modport/in").mkdir(parents=True)
            plan_sample = {"tasks": [{"id": "u_feat", "owned_paths": ["src/main/java/com/mod/feature/**"]}]}
            (step_ws / ".modport/in/migration-inventory.json").write_text(
                json.dumps(
                    {
                        "issues": [
                            {"kind": "compiler_error", "path": "src/main/java/com/mod/core/CoreApi.java", "line": 14, "summary": "cannot find symbol"},
                            {"kind": "compiler_error", "path": "src/main/java/com/mod/feature/Feat.java", "line": 28, "summary": "incompatible types"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            goal_written = build_unit_goal_doc(step_ws, plan_doc=plan_sample, unit="u_feat")
            self.assertEqual(1, len(goal_written["initial_compile_errors"]))
            self.assertEqual("src/main/java/com/mod/feature/Feat.java", goal_written["initial_compile_errors"][0]["path"])

            # 5. StructuredRoleAdapter injects _modport_unit_compile_diagnostics without dirtying .modport/in/**
            run_root = (Path(tmp) / "run-d5").resolve()
            (run_root / "artifacts/diagnostics").mkdir(parents=True)
            (run_root / "artifacts/diagnostics/target-build.log").write_text(sample_log, encoding="utf-8")
            c_ws = run_root / "workspaces" / "c_feat"
            (c_ws / ".modport/in").mkdir(parents=True)
            (c_ws / ".modport/in/coder-goal.json").write_text(
                json.dumps({"task_id": "u_feat", "owned_paths": ["src/main/java/com/mod/feature/**"]}),
                encoding="utf-8",
            )
            (c_ws / ".modport/goal-reports").mkdir(parents=True)
            (c_ws / ".modport/goal-reports/report.json").write_text(
                json.dumps({"unit": "u_feat", "status": "completed", "touched_files": []}),
                encoding="utf-8",
            )
            before_in_files = sorted(p.name for p in (c_ws / ".modport/in").iterdir())
            seen_user_payloads: list[str] = []

            class _DiagCaptureClient:
                def complete_turn(self, messages, tools, **_kw) -> ModelTurnResponse:
                    del tools
                    seen_user_payloads.append(str(messages[-1].get("content") or ""))
                    return ModelTurnResponse(text='{"unit": "u_feat", "status": "completed", "touched_files": []}')

            app = build_agent_app(run_root, model_client=_DiagCaptureClient())
            try:
                app.invoke(
                    "coder",
                    {"unit": "u_feat", "_sdk_rework_feedback": {"instructions": "fix compile"}},
                    workspace=c_ws,
                ).wait(timeout=10.0)
            finally:
                app.close()

            after_in_files = sorted(p.name for p in (c_ws / ".modport/in").iterdir())
            self.assertEqual(before_in_files, after_in_files)
            self.assertIn("_modport_unit_compile_diagnostics", seen_user_payloads[0])
            self.assertIn("Feat.java:28: error:", seen_user_payloads[0])
            self.assertNotIn("CoreApi.java", seen_user_payloads[0])

    def test_phase3_step4_default_meter_stripped_report_canonicalized_and_plan_self_repair(self) -> None:
        """Step 4 encoded invariants: default tool_result omits countdown, report.json canonicalizes 5 fields, and migration_plan self-repairs once."""
        import json
        from dispatcher_sdk.agents.model_client import ModelTurnResponse, ToolCallRequest
        from modport.agent_runtime import build_agent_app

        with TemporaryDirectory() as tmp:
            run_root = (Path(tmp) / "run-p3s4").resolve()
            seen_tool_msgs: list[str] = []
            seen_tool_names: list[set[str]] = []
            plan_turns = {"n": 0}

            class _Step4Client:
                def complete_turn(self, messages, tools, **_kw) -> ModelTurnResponse:
                    seen_tool_names.append(
                        {str(t.get("name") or (t.get("function") or {}).get("name") or "") for t in (tools or [])}
                    )
                    sys_txt = str(messages[0].get("content") or "")
                    if ".modport/development-plan.json" in sys_txt and "migration-plan.md" in sys_txt:
                        plan_turns["n"] += 1
                        last_user = str(messages[-1].get("content") or "")
                        if plan_turns["n"] == 1:
                            # First attempt writes invalid empty owned_paths task
                            return ModelTurnResponse(
                                text="",
                                tool_calls=[
                                    ToolCallRequest(
                                        id="p-w1",
                                        name="write",
                                        arguments={
                                            "path": ".modport/development-plan.json",
                                            "content": json.dumps({"tasks": [{"id": "bad-meta", "dependencies": [], "owned_paths": []}]}),
                                        },
                                    )
                                ],
                            )
                        if plan_turns["n"] == 2 and "invalid_plan_tasks" not in last_user:
                            return ModelTurnResponse(text='{"task_count": 1, "task_ids": ["bad-meta"]}')
                        if "invalid_plan_tasks" in last_user:
                            return ModelTurnResponse(
                                text="",
                                tool_calls=[
                                    ToolCallRequest(
                                        id="p-w2",
                                        name="write",
                                        arguments={
                                            "path": ".modport/development-plan.json",
                                            "content": json.dumps({"tasks": [{"id": "core", "dependencies": [], "owned_paths": ["src/main/**"]}]}),
                                        },
                                    )
                                ],
                            )
                        return ModelTurnResponse(text='{"task_count": 1, "task_ids": ["core"]}')

                    # coder path
                    t_msgs = [m for m in messages if m.get("role") == "tool"]
                    if not t_msgs:
                        return ModelTurnResponse(
                            text="",
                            tool_calls=[
                                ToolCallRequest(
                                    id="c-rep",
                                    name="write",
                                    arguments={
                                        "path": ".modport/goal-reports/report.json",
                                        "content": json.dumps({"unit": "core", "validation": "compileJava passed"}),
                                    },
                                )
                            ],
                        )
                    seen_tool_msgs.append(str(t_msgs[-1].get("content") or ""))
                    return ModelTurnResponse(text='{"unit": "core", "status": "completed", "touched_files": []}')

            app = build_agent_app(run_root, model_client=_Step4Client())
            try:
                p_ws = run_root / "workspaces" / "plan1"
                (p_ws / ".modport").mkdir(parents=True)
                (p_ws / ".modport/dependency-plan.md").write_text("# dep\n", encoding="utf-8")
                (p_ws / ".modport/migration-plan.md").write_text("# plan\n", encoding="utf-8")
                p_out = app.invoke("architect", {"phase": "plan_author", "inventory": {}}, workspace=p_ws).wait(timeout=10.0)
                self.assertEqual({"task_count": 1, "task_ids": ["core"]}, p_out)

                c_ws = run_root / "workspaces" / "coder1"
                c_ws.mkdir(parents=True)
                app.invoke("coder", {"unit": "core"}, workspace=c_ws).wait(timeout=10.0)
            finally:
                app.close()

            self.assertTrue(seen_tool_names)
            for names in seen_tool_names:
                self.assertNotIn("agent_call", names)
                self.assertNotIn("agent_send", names)
            self.assertTrue(seen_tool_msgs)
            self.assertNotIn("budget_left:", seen_tool_msgs[-1])
            norm_rep = json.loads((c_ws / ".modport/goal-reports/report.json").read_text(encoding="utf-8"))
            self.assertEqual("core", norm_rep["unit"])
            self.assertEqual("completed", norm_rep["status"])
            self.assertEqual([], norm_rep["touched_files"])
            self.assertEqual("compileJava passed", norm_rep["verification_evidence"])
            self.assertEqual([], norm_rep["external_blockers"])

    def test_architect_continuous_shared_session_and_on_demand_integration_cleanup(self) -> None:
        """Architect inherits one continuous session across compile_inventory; coder[__integrate__] runs only on seam failure."""
        import json
        from modport import Budget, MigrationOperations, MigrationRequest
        from modport.sdk_workflows import open_modport_workflow_engine
        from tests.support.stage_fakes import registry, write_fixture_declared_artifacts

        seen_sys: list[str] = []
        seen_tools: list[str] = []
        plan_phase_history: list[str] = []

        class _ArchitectSharedClient:
            def complete_turn(self, messages, tools, **_kw) -> ModelTurnResponse:
                seen_sys.append(str(messages[0].get("content") or ""))
                seen_tools.append(json.dumps(tools, sort_keys=True))
                t_msgs = [m for m in messages if m.get("role") == "tool"]
                last_user = next((str(m.get("content") or "") for m in reversed(messages) if m.get("role") == "user"), "")
                is_plan = '"phase": "plan_author"' in last_user or "migration-inventory.json" in last_user
                if not is_plan:
                    if not t_msgs:
                        return ModelTurnResponse(
                            text="ENV_ADAPT_MEMORY_ANCHOR",
                            tool_calls=[
                                ToolCallRequest(id="ea-bg", name="write", arguments={"path": ".modport/background.md", "content": "# BG\n"}),
                                ToolCallRequest(id="ea-ep", name="write", arguments={"path": ".modport/env-prepare.md", "content": "# EP\n"}),
                            ],
                        )
                    return ModelTurnResponse(text='{"product_state": "empty_valid", "preparation_status": "verified_existing", "changed_paths": []}')
                if not plan_phase_history:
                    plan_phase_history.append(json.dumps(messages, ensure_ascii=False))
                if len(t_msgs) <= 2:
                    plan_json = json.dumps(
                        {
                            "tasks": [
                                {"id": "u_a", "dependencies": [], "owned_paths": ["src/a/**"]},
                                {"id": "u_b", "dependencies": [], "owned_paths": ["src/b/**"]},
                            ]
                        }
                    )
                    return ModelTurnResponse(
                        text="",
                        tool_calls=[
                            ToolCallRequest(id="pa-dep", name="write", arguments={"path": ".modport/dependency-plan.md", "content": "# Dep\n"}),
                            ToolCallRequest(id="pa-mp", name="write", arguments={"path": ".modport/migration-plan.md", "content": "# Plan\n"}),
                            ToolCallRequest(id="pa-dp", name="write", arguments={"path": ".modport/development-plan.json", "content": plan_json}),
                        ],
                    )
                return ModelTurnResponse(text='{"task_count": 2, "task_ids": ["u_a", "u_b"]}')

        with TemporaryDirectory() as tmp:
            # Case A: Clean multi-unit integration -> continuous architect session + 0 coder[__integrate__] calls
            coder_units_clean: list[str] = []

            def track_coder_clean(ctx, *, unit: str, **_kw):
                coder_units_clean.append(unit)
                write_fixture_declared_artifacts(ctx)
                return {"unit": unit, "status": "completed", "touched_files": []}

            h_clean = registry(overrides={"coder": track_coder_clean})
            h_clean.pop("architect", None)
            h_clean.pop("plan_lock", None)
            root_clean = Path(tmp) / "run-clean"
            ops_clean = MigrationOperations(handlers=h_clean, model_client=_ArchitectSharedClient(), isolation_mode="thread")
            req = MigrationRequest(
                "demo", "https://example.invalid/demo.git", "1.20.1", "1.21.1",
                source_revision="a" * 40, validation_scope="compile_package", budget=Budget(max_seconds=600),
            )
            res_clean = ops_clean.run(req, run_dir=root_clean, run_id="arch-clean-1")
            self.assertEqual("succeeded", res_clean.status)
            self.assertEqual(["u_a", "u_b"], sorted(coder_units_clean))
            self.assertNotIn("__integrate__", coder_units_clean)
            self.assertGreaterEqual(len(seen_sys), 4)
            self.assertEqual(1, len(set(seen_sys)))
            self.assertEqual(1, len(set(seen_tools)))
            self.assertTrue(plan_phase_history)
            self.assertIn("ENV_ADAPT_MEMORY_ANCHOR", plan_phase_history[0])

            eng = open_modport_workflow_engine(root_clean, enable_dbos=False)
            try:
                s_env = eng.store.get_snapshot("arch-clean-1", "root/architect[env_adapt]", 1)
                s_plan = eng.store.get_snapshot("arch-clean-1", "root/architect[plan_author]", 1)
                self.assertIsNotNone(s_env)
                self.assertIsNotNone(s_plan)
                self.assertTrue(s_env["session_id"])
                self.assertEqual(s_env["session_id"], s_plan["session_id"])
            finally:
                eng.close()

            # Case B: Cross-unit seam failure on soft build -> invokes coder[__integrate__] on demand
            coder_units_seam: list[str] = []
            build_calls = [0]

            def track_coder_seam(ctx, *, unit: str, **_kw):
                coder_units_seam.append(unit)
                write_fixture_declared_artifacts(ctx)
                return {"unit": unit, "status": "completed", "touched_files": []}

            def soft_then_pass_build(ctx, *, allow_soft_build_failure: bool = False, **_kw):
                build_calls[0] += 1
                write_fixture_declared_artifacts(ctx)
                if build_calls[0] == 1 and allow_soft_build_failure:
                    return {
                        "status": "needs_fix",
                        "needs_integration_fix": True,
                        "merged_head_sha": ctx.base_sha or ("a" * 40),
                        "primary_jar_rel": "pending",
                        "jar_count": 0,
                        "alignment_status": "failed",
                    }
                return {
                    "status": "passed",
                    "needs_integration_fix": False,
                    "merged_head_sha": ctx.base_sha or ("a" * 40),
                    "primary_jar_rel": "build/libs/demo.jar",
                    "jar_count": 1,
                    "alignment_status": "passed",
                }

            def two_unit_plan(ctx, **_kw):
                ws = ctx.workspace
                (ws / ".modport").mkdir(parents=True, exist_ok=True)
                (ws / ".modport/dependency-plan.md").write_text("# Dep\n", encoding="utf-8")
                (ws / ".modport/migration-plan.md").write_text("# Plan\n", encoding="utf-8")
                (ws / ".modport/development-plan.json").write_text(
                    json.dumps(
                        {
                            "tasks": [
                                {"id": "u_a", "dependencies": [], "owned_paths": ["src/a/**"]},
                                {"id": "u_b", "dependencies": [], "owned_paths": ["src/b/**"]},
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                return {"task_count": 2, "task_ids": ["u_a", "u_b"]}

            h_seam = registry(
                overrides={
                    "architect[plan_author]": two_unit_plan,
                    "coder": track_coder_seam,
                    "target_integrate_build": soft_then_pass_build,
                }
            )
            h_seam.pop("plan_lock", None)
            root_seam = Path(tmp) / "run-seam"
            ops_seam = MigrationOperations(handlers=h_seam, isolation_mode="thread")
            res_seam = ops_seam.run(req, run_dir=root_seam, run_id="arch-seam-1")
            self.assertEqual("succeeded", res_seam.status)
            self.assertIn("__integrate__", coder_units_seam)
            self.assertEqual(2, build_calls[0])

    def test_coder_integrate_rework_injects_compile_and_probe_gate_diagnostics_cleanly(self) -> None:
        import json

        from dispatcher_sdk.agents.ports import RuntimeRequest
        from modport.agent_runtime import StructuredRoleAdapter
        from modport.handlers import _clear_failure_diagnostic, _publish_failure_diagnostic

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run-int-diag"
            ws = root / "workspaces" / "int-ws"
            (ws / ".modport/in").mkdir(parents=True)
            _publish_failure_diagnostic(
                root,
                "target-build.log",
                "/workspace/src/main/java/demo/BrokenMixin.java:14: error: cannot find symbol\n  Foo.bar();\n     ^\n",
            )
            _publish_failure_diagnostic(
                root,
                "neoforge-server-probe-report.json",
                json.dumps(
                    {
                        "status": "failed",
                        "errors": ["missing valid NeoForge server probe report in log"],
                        "log_tail": "Caused by: org.spongepowered.asm.mixin.transformer.throwables.MixinTransformerError",
                    }
                ),
            )
            adapter = StructuredRoleAdapter(run_dir=root)
            req = RuntimeRequest(
                invocation_id="inv-int-1",
                agent="coder",
                config={},
                prompt="p",
                input={
                    "unit": "__integrate__",
                    "_sdk_rework_feedback": {"instructions": "Fix server mixin crash"},
                },
                workspace=ws,
                state_dir=root / "state",
                session_id="s-int",
                deadline=None,
                metadata={},
            )
            prepared = adapter._prepare_role_request(req)
            self.assertIn("_modport_unit_compile_diagnostics", prepared.input)
            self.assertEqual(1, prepared.input["_modport_unit_compile_diagnostics"]["owned_error_count"])
            self.assertIn("_modport_gate_diagnostics", prepared.input)
            self.assertIn("server_probe", prepared.input["_modport_gate_diagnostics"])
            self.assertIn(
                "MixinTransformerError",
                prepared.input["_modport_gate_diagnostics"]["server_probe"]["log_tail"],
            )
            self.assertEqual([], list((ws / ".modport/in").iterdir()))

            # Clearing diagnostics after gate passes prevents stale leakage on subsequent rounds
            _clear_failure_diagnostic(root, "target-build.log")
            _clear_failure_diagnostic(root, "neoforge-server-probe-report.json")
            prepared_clean = adapter._prepare_role_request(req)
            self.assertNotIn("_modport_unit_compile_diagnostics", prepared_clean.input)
            self.assertNotIn("_modport_gate_diagnostics", prepared_clean.input)

    def test_code_review_original_mod_source_reader_and_context_injection(self) -> None:
        from contextlib import closing
        import json

        from dispatcher_sdk.agents.ports import RuntimeRequest
        from dispatcher_sdk.workflows import Decision
        from dispatcher_sdk.workflows.convergence import apply_unified_decision
        from dispatcher_sdk.workspace.git_store import GitStore
        from modport.agent_runtime import AgentRuntimeContext, StructuredRoleAdapter
        from modport.opencode_shell_mcp import SOURCE_ARCHIVE_MOUNT, execute_workspace_tool
        from modport.sdk_compat import open_sdk_state_readonly, sdk_state_db_path
        from modport.sdk_workflows import open_modport_workflow_engine

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run-review-ctx").resolve()
            (root / "artifacts").mkdir(parents=True)
            gstore = GitStore(root / ".modport/sdk/.sdk/git/repo.git")
            orig_text = "package demo;\n// 原始注释\npublic class Feature {\n    int scale() { return (int) 1.5; }\n}\n"
            orig_commit = gstore.commit_synthetic(
                base_sha=None,
                files={
                    "src/main/java/demo/Feature.java": orig_text,
                    "README.md": "# Original Mod\n",
                },
                ticket_id="source",
                rev=1,
            )
            mod_commit = gstore.commit_synthetic(
                base_sha=orig_commit.head_sha,
                files={
                    "src/main/java/demo/Feature.java": "package demo;\npublic class Feature { /* edited */ }\n",
                },
                ticket_id="coder",
                rev=2,
            )
            ws = root / "workspaces" / "review-ws"
            gstore.checkout_workspace(ws, mod_commit.head_sha)
            (root / "artifacts" / "source.json").write_text(
                json.dumps(
                    {
                        "source_commit": orig_commit.head_sha,
                        "source_loader_version": "0.15.11",
                    }
                ),
                encoding="utf-8",
            )
            (root / "request.json").write_text(
                json.dumps(
                    {
                        "source_minecraft": "1.21",
                        "source_loader": "fabric",
                    }
                ),
                encoding="utf-8",
            )

            # Record one applied review decision in state.sqlite3 via public SDK convergence API
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.create_or_get_run("r-rev-ctx", "modport_migration_workflow", {})
                target_tid = "root/converge:development_convergence/coder[__integrate__]"
                trow, _ = eng.store.register_or_invalidate_ticket(
                    run_id="r-rev-ctx",
                    ticket_id=target_tid,
                    scope_path="root",
                    role="coder",
                    instance_key="__integrate__",
                    kind="role",
                    reworkable=True,
                    owner_loop_key="root/converge:development_convergence",
                    input_digest="d1",
                    input_lineage=[],
                    payload={},
                )
                eng.store.settle_ticket(
                    run_id="r-rev-ctx",
                    ticket_id=target_tid,
                    rev=int(trow["current_rev"]),
                    role="coder",
                    instance_key="__integrate__",
                    input_digest="d1",
                    input_lineage=[],
                    data={"unit": "__integrate__", "status": "completed", "touched_files": []},
                    artifacts={},
                    git_commit=None,
                    session_id=None,
                    invocation_id=None,
                )
                apply_unified_decision(
                    eng.store,
                    run_id="r-rev-ctx",
                    decision_key="root/converge:development_convergence:r1:code_review",
                    source_kind="review",
                    reviewer_ticket_id="root/converge:development_convergence/code_review",
                    decision=Decision.rework(
                        target_tid,
                        instructions="Preserve original Feature.scale behavior.",
                        reason="Target regression found",
                    ),
                    allowed_target_ids=[target_tid],
                    loop_key="root/converge:development_convergence",
                    round_num=1,
                )
            finally:
                eng.close()

            rt_ctx = AgentRuntimeContext(run_dir=root)
            listing = execute_workspace_tool(
                rt_ctx,
                ws,
                "read_source_archive",
                {
                    "path": SOURCE_ARCHIVE_MOUNT,
                    "context": "original",
                    "source_kind": "mod",
                    "query": "Feature.java",
                },
                agent="code_review",
            )
            self.assertEqual("locked_original_mod_source", listing["kind"])
            self.assertEqual(orig_commit.head_sha, listing["source_commit"])
            self.assertEqual(["src/main/java/demo/Feature.java"], [m["member"] for m in listing["members"]])

            first_slice = execute_workspace_tool(
                rt_ctx,
                ws,
                "read_source_archive",
                {
                    "path": SOURCE_ARCHIVE_MOUNT,
                    "context": "original",
                    "source_kind": "mod",
                    "member": "src/main/java/demo/Feature.java",
                    "offset": 0,
                    "limit": 20,
                },
                agent="code_review",
            )
            second_slice = execute_workspace_tool(
                rt_ctx,
                ws,
                "read_source_archive",
                {
                    "path": SOURCE_ARCHIVE_MOUNT,
                    "context": "original",
                    "source_kind": "mod",
                    "member": "src/main/java/demo/Feature.java",
                    "offset": first_slice["next_offset"],
                },
                agent="code_review",
            )
            self.assertEqual(orig_text, first_slice["content_utf8"] + second_slice["content_utf8"])
            self.assertEqual("1.21", first_slice["stack"]["source_minecraft"])
            self.assertEqual("fabric", first_slice["stack"]["source_loader"])

            with self.assertRaisesRegex(RuntimeError, "requires context='original'"):
                execute_workspace_tool(
                    rt_ctx,
                    ws,
                    "read_source_archive",
                    {
                        "path": SOURCE_ARCHIVE_MOUNT,
                        "context": "target",
                        "source_kind": "mod",
                    },
                    agent="code_review",
                )

            # StructuredRoleAdapter._prepare_role_request injects baseline + prior review decisions read-only
            db_path = sdk_state_db_path(root)
            before_bytes = db_path.read_bytes()
            adapter = StructuredRoleAdapter(run_dir=root)
            req = RuntimeRequest(
                invocation_id="inv-rev-ctx",
                agent="code_review",
                config={},
                prompt="p",
                input={
                    "_sdk_decision_context": {
                        "loop_key": "root/converge:development_convergence",
                        "round": 2,
                    },
                    "build": {},
                    "verify": {},
                },
                workspace=ws,
                state_dir=root / ".modport/sdk",
                session_id="s-rev-ctx",
                deadline=None,
                metadata={},
            )
            prepared = adapter._prepare_role_request(req)
            self.assertEqual(orig_commit.head_sha, prepared.input["_modport_source_baseline"]["source_commit"])
            self.assertEqual("1.21", prepared.input["_modport_source_baseline"]["source_minecraft"])
            self.assertIn("source_kind='mod'", prepared.input["_modport_source_baseline"]["read_tool"])
            prior = prepared.input["_modport_prior_review_decisions"]
            self.assertEqual(1, len(prior))
            self.assertEqual(1, prior[0]["round"])
            self.assertEqual("rework", prior[0]["action"])
            self.assertIn("Preserve original Feature.scale behavior.", prior[0]["instructions_excerpt"])
            with closing(open_sdk_state_readonly(db_path)) as conn:
                self.assertEqual(1, conn.execute("SELECT COUNT(*) FROM wf_decisions").fetchone()[0])
            self.assertEqual(before_bytes, db_path.read_bytes())

    def test_summary_role_model_wired_into_durable_runtime_compaction(self) -> None:
        import json
        from modport.agent_runtime import build_spec_with_model_policy

        policy = {
            "default": {"model": "bailian/coder-main", "reasoning_effort": "high"},
            "roles": {
                "coder": {"model": "bailian/coder-main", "reasoning_effort": "xhigh"},
                "summary": {"model": "bailian/summary-fast", "reasoning_effort": "low"},
            },
            "stages": {},
        }
        spec = build_spec_with_model_policy(policy)
        for role_cfg in spec["agents"].values():
            self.assertEqual("durable", role_cfg["runtime"]["name"])
            self.assertEqual("bailian/summary-fast", role_cfg["runtime"]["compaction_model"])
            self.assertEqual("low", role_cfg["runtime"]["compaction_reasoning"])

        summary_invocations: list[tuple[str, int]] = []
        turn_n = {"i": 0}

        class _CompactionRoutingClient:
            def complete_turn(self, messages, tools, *, model: str, **_kw) -> ModelTurnResponse:
                if model == "bailian/summary-fast":
                    summary_invocations.append((model, len(tools)))
                    return ModelTurnResponse(
                        text=(
                            "<working_memory_checkpoint>\n"
                            "1. Goal & Scope: Migrate ItemFoo.java.\n"
                            "2. Verified Technical Facts & APIs: Item.Properties#setId required in 26.4.\n"
                            "3. Completed File Changes: Edited ItemFoo.java.\n"
                            "4. Errors, Diagnostics & Ruled-Out Approaches: None.\n"
                            "5. Pending Tasks & Next Immediate Step: Write report.json and finish.\n"
                            "</working_memory_checkpoint>"
                        ),
                        input_tokens=150,
                        output_tokens=60,
                    )
                idx = turn_n["i"]
                turn_n["i"] += 1
                if idx == 0:
                    return ModelTurnResponse(
                        tool_calls=[
                            ToolCallRequest(
                                id="ed-1",
                                name="edit",
                                arguments={
                                    "path": "src/ItemFoo.java",
                                    "old_text": "new Item.Properties()",
                                    "new_text": "new Item.Properties().setId(ID)",
                                },
                            )
                        ],
                        input_tokens=400,
                        output_tokens=40,
                    )
                if idx < 4:
                    return ModelTurnResponse(
                        text="Exploring " + ("Z" * 3000),
                        tool_calls=[
                            ToolCallRequest(id=f"g-{idx}", name="grep", arguments={"pattern": "setId", "path": "src"})
                        ],
                        input_tokens=900,
                        output_tokens=80,
                    )
                return ModelTurnResponse(
                    text=json.dumps({"unit": "core", "status": "completed", "touched_files": ["src/ItemFoo.java"]}),
                    input_tokens=300,
                    output_tokens=30,
                )

        with TemporaryDirectory() as tmp:
            root = (Path(tmp) / "run-sum").resolve()
            ws = root / "workspaces" / "c-sum"
            (ws / "src").mkdir(parents=True)
            (ws / "src/ItemFoo.java").write_text("class ItemFoo { Object p = new Item.Properties(); }\n", encoding="utf-8")
            (ws / ".modport/goal-reports").mkdir(parents=True)
            (ws / ".modport/goal-reports/report.json").write_text(
                json.dumps({"unit": "core", "status": "completed", "touched_files": ["src/ItemFoo.java"]}),
                encoding="utf-8",
            )
            app = build_agent_app(root, model_client=_CompactionRoutingClient(), model_policy=policy)
            try:
                out = app.invoke(
                    "coder",
                    {"unit": "core"},
                    workspace=ws,
                    metadata={"max_input_tokens": 3200, "compaction_reserved_tokens": 500},
                ).wait(timeout=15.0)
            finally:
                app.close()
            self.assertEqual("completed", out["status"])
            self.assertIn("setId(ID)", (ws / "src/ItemFoo.java").read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(summary_invocations), 1)
            self.assertEqual(("bailian/summary-fast", 0), summary_invocations[0])

    def test_controlled_shell_env_injects_locked_jdk_and_python_into_shell_and_env_header(self) -> None:
        import json
        import os
        import stat
        from unittest.mock import patch

        from dispatcher_sdk.agents.model_client import ModelTurnResponse, ToolCallRequest
        from modport.agent_runtime import AgentRuntimeContext, _build_controlled_shell_env, build_agent_app
        from modport.prompts import role_prompt_text

        self.assertIn("Run Gradle builds via build.", role_prompt_text("architect"))
        self.assertIn("Run Gradle builds via build.", role_prompt_text("coder"))
        self.assertNotIn("Run Gradle builds via build.", role_prompt_text("skill_diff"))

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "run-shell-env"
            storage = base / "storage"
            jdk_bin = storage / "cache" / "gradle" / "9.1" / "jdks" / "locked-jdk21" / "bin"
            jdk_bin.mkdir(parents=True)
            for tool_name, body in (
                ("java", "#!/bin/sh\necho java-locked\n"),
                ("javap", "#!/bin/sh\necho javap-locked-21\n"),
                ("jar", "#!/bin/sh\necho jar-locked-21\n"),
            ):
                p = jdk_bin / tool_name
                p.write_text(body, encoding="utf-8")
                p.chmod(p.stat().st_mode | stat.S_IXUSR)

            (root / "artifacts").mkdir(parents=True)
            (root / "run.json").write_text(
                json.dumps({"definition": {"workflow_version": 1}, "request": {"gradle_version": "9.1"}}),
                encoding="utf-8",
            )
            (root / "artifacts" / "locked-manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "sdk_version": "0.9.0.dev2",
                        "request": {
                            "mod_id": "demo",
                            "source_repository": "https://example.invalid/demo.git",
                            "source_minecraft": "1.20.1",
                            "target_minecraft": "1.21.1",
                            "source_loader": "forge",
                            "target_loader": "neoforge",
                        },
                        "minecraft_version": "1.21.1",
                        "neoforge_version": "21.1.1",
                        "gradle_version": "9.1",
                        "java_version": "21",
                        "mdk_repository": "https://example.invalid/mdk.git",
                        "mdk_commit": "a" * 40,
                        "java_toolchain": {"executable": "jdks/locked-jdk21/bin/java"},
                    }
                ),
                encoding="utf-8",
            )

            rt_ctx = AgentRuntimeContext(run_dir=root, storage_root=storage)
            controlled = _build_controlled_shell_env(rt_ctx)
            self.assertEqual(str(jdk_bin.parent), controlled.get("JAVA_HOME"))
            path_entries = (controlled.get("PATH") or "").split(os.pathsep)
            self.assertEqual(str(jdk_bin), path_entries[0])

            captured: dict[str, Any] = {}

            class _ProbeShellClient:
                def __init__(self) -> None:
                    self._turn = 0

                def complete_turn(self, messages, tools, *, model=None, reasoning=None, **kwargs):
                    self._turn += 1
                    if self._turn == 1:
                        captured["system"] = str(messages[0]["content"])
                        captured["tools"] = {str(t["name"]): str(t["description"]) for t in (tools or ())}
                        return ModelTurnResponse(
                            text="",
                            tool_calls=[
                                ToolCallRequest(
                                    id="sh-1",
                                    name="shell",
                                    arguments={"command": "javap && jar && echo JAVA_HOME=$JAVA_HOME"},
                                )
                            ],
                            input_tokens=100,
                            output_tokens=20,
                        )
                    captured["tool_output"] = str(messages[-1]["content"])
                    return ModelTurnResponse(
                        text=json.dumps({"kind": "java", "skill_id": "java-21", "rule_count": 0}),
                        input_tokens=100,
                        output_tokens=20,
                    )

            ws = root / "workspaces" / "sdiff"
            (ws / ".modport/out/skill").mkdir(parents=True)
            (ws / ".modport/out/skill/rules.json").write_text('{"rules": []}\n', encoding="utf-8")
            (ws / ".modport/out/skill-manifest.json").write_text(
                '{"skill_id": "java-21", "rules": []}\n',
                encoding="utf-8",
            )
            app = build_agent_app(root, storage_root=storage, model_client=_ProbeShellClient())
            try:
                out = app.invoke(
                    "skill_diff",
                    {"lookup": {"requested_kinds": ["java"], "reusable_kinds": [], "identities": {}}, "env": {
                        "minecraft_version": "1.21.1", "neoforge_version": "21.1.1", "java_version": 21, "gradle_version": "9.1",
                    }, "kind": "java"},
                    workspace=ws,
                ).wait(timeout=15.0)
            finally:
                app.close()

            self.assertEqual("java-21", out["skill_id"])
            sys_lines = captured["system"].splitlines()
            env_lines = [ln for ln in sys_lines if ln.startswith("Env: ")]
            self.assertEqual(1, len(env_lines))
            self.assertNotIn("Available:", env_lines[0])
            self.assertIn("shell", captured["tools"])
            self.assertNotIn("bash", captured["tools"])
            self.assertIn("javap", captured["tools"]["shell"])
            self.assertIn("jar", captured["tools"]["shell"])
            self.assertIn("javap-locked-21", captured["tool_output"])
            self.assertIn("jar-locked-21", captured["tool_output"])
            self.assertIn(str(jdk_bin.parent), captured["tool_output"])

    def test_windows_build_prefers_pwsh_with_locale_checked_utf8_and_legacy_javac_encoding(self) -> None:
        import json
        from unittest.mock import patch

        from modport.build_environment import FORGE_BASELINE_INIT
        from modport.shared_gradle import _SHARED_INIT
        from modport.source_compile_probe import compile_source_probe
        from modport.windows_build import _POWERSHELL_UTF8_PREAMBLE, build_command

        self.assertIn("compileTask.options.encoding == null", _SHARED_INIT)
        self.assertIn("compileTask.options.encoding = 'UTF-8'", _SHARED_INIT)
        self.assertIn("options.encoding == null", FORGE_BASELINE_INIT)
        self.assertIn("options.encoding = 'UTF-8'", FORGE_BASELINE_INIT)

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "run-win"
            worktree = root / "workspaces" / "wt"
            worktree.mkdir(parents=True)
            java = root / "toolchains" / "jdk"
            (java / "bin").mkdir(parents=True)
            (java / "bin" / "java.exe").write_text("stub", encoding="utf-8")
            pwsh_src = base / "pwsh7"
            pwsh_src.mkdir()
            (pwsh_src / "pwsh.exe").write_text("stub-pwsh", encoding="utf-8")

            # 1. pwsh available + non-UTF-8 Windows codepage -> materialized pwsh.exe + UTF-8 preamble + /pwsh-home mount
            with patch("modport.windows_build.shutil.which", side_effect=lambda name: str(pwsh_src / "pwsh.exe") if name == "pwsh.exe" else None), \
                 patch("modport.windows_build._windows_shell_needs_utf8_preamble", return_value=True):
                cmd_args = build_command(
                    root, worktree, ["bash", "-lc", "echo hi"],
                    cache_name="gradle-cache", java_home=java, timeout_seconds=15,
                )
            spec_doc = json.loads(Path(cmd_args[cmd_args.index("--spec") + 1]).read_text(encoding="utf-8"))
            self.assertTrue(spec_doc["argv"][0].endswith("pwsh.exe"))
            self.assertTrue(spec_doc["argv"][-1].startswith(_POWERSHELL_UTF8_PREAMBLE))
            mount_targets = {m["target"] for m in spec_doc["mounts"]}
            self.assertIn("/pwsh-home", mount_targets)

            # 2. pwsh absent + UTF-8 Windows codepage -> WindowsPowerShell 5.1 without redundant preamble
            with patch("modport.windows_build.shutil.which", return_value=None), \
                 patch("modport.windows_build._windows_shell_needs_utf8_preamble", return_value=False):
                cmd_args_ps5 = build_command(
                    root, worktree, ["/bin/sh", "-lc", "echo clean"],
                    cache_name="gradle-cache", java_home=java, timeout_seconds=15,
                )
            spec_ps5 = json.loads(Path(cmd_args_ps5[cmd_args_ps5.index("--spec") + 1]).read_text(encoding="utf-8"))
            self.assertIn("WindowsPowerShell", spec_ps5["argv"][0])
            self.assertEqual("echo clean", spec_ps5["argv"][-1])

            # 3. compile_source_probe injects -Dfile.encoding=UTF-8 only when windows_needs_utf8_override() is True
            probe_dir = root / "workspaces" / "source-probes" / "candidate-test"
            probe_dir.mkdir(parents=True)
            prep_ret = (probe_dir, (), {"scope": "provisional_mdk_source_compile", "source_files": ["src/main/java/A.java"]})
            import subprocess as sp

            with patch("modport.source_compile_probe.prepare_source_probe", return_value=prep_ret), \
                 patch("modport.source_compile_probe.probe_java_home", return_value=java), \
                 patch("dispatcher_sdk.core._shell_env.windows_needs_utf8_override", return_value=True), \
                 patch("modport.handlers._sandboxed_build_command", return_value=["sandbox"]) as sb_mock, \
                 patch("modport.handlers._exec", return_value=sp.CompletedProcess([], 0, "ok")):
                compile_source_probe(root, worktree, {})
            gradle_argv = sb_mock.call_args.args[2]
            self.assertIn("-Dfile.encoding=UTF-8", gradle_argv)
            self.assertTrue(any("-Dorg.gradle.jvmargs=-Xmx1536m -Dfile.encoding=UTF-8" == a for a in gradle_argv))


if __name__ == "__main__":
    unittest.main()
