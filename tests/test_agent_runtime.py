"""Unit tests for thin stateless AgentApp mounting, StructuredRoleAdapter, and run-level zero budgets."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from dispatcher_sdk.agents.model_client import ModelTurnResponse, ToolCallRequest
from dispatcher_sdk.core.budget import BudgetSpec
from dispatcher_sdk.workflows import SupervisionPolicy, WorkflowContext, WorkflowEngine, step, workflow

from modport.agent_runtime import build_agent_app
from modport.triad_contracts import AGENT_ROLES


class _ScriptedRoleModelClient:
    """Thread-safe scripted ModelClient driving real AgentApp + BashHarnessAdapter turns."""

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

        if "allowed_rework_targets" in first_user or any(m.get("name") == "submit_decision" for m in tool_msgs):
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
                                name="submit_decision",
                                arguments={"action": "rework", "target": "coder[u1]", "instructions": "refine u1"},
                            ),
                        ],
                        input_tokens=40,
                        output_tokens=20,
                    )
                return ModelTurnResponse(
                    text="",
                    tool_calls=[
                        ToolCallRequest(id="tc-dec-ok", name="submit_decision", arguments={"action": "ok", "reason": "verified"}),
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
                            name="file_write",
                            arguments={"path": f"src/{uid}/ModPart.java", "content": f"class ModPart_{uid}_{attempt} {{}}\n"},
                        ),
                        ToolCallRequest(
                            id=f"tc-write-rep-{uid}-{attempt}",
                            name="file_write",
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
        "primary_jar_rel": "build/libs/mod.jar",
        "jar_count": 1,
        "alignment_status": "passed",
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
                goal={"task_id": "u1", "owned_paths": ["src/u1/**"], "acceptance_count": 1, "check_count": 1},
                deps=[],
                env=seed.data["env"],
                unit="u1",
                base=seed,
            )
            c2_t = role_coder["u2"](
                impl=seed.data["impl"],
                goal={"task_id": "u2", "owned_paths": ["src/u2/**"], "acceptance_count": 1, "check_count": 1},
                deps=[],
                env=seed.data["env"],
                unit="u2",
                base=seed,
            )
            for turn in ctx.converge("mini_conv", max_rounds=3):
                snaps = await ctx.all([c1_t, c2_t])
                if await turn.decide(role_review, build=seed, coders=snaps, candidate={"modified": True, "summary": "ok"}):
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
                goal={"task_id": "u1", "owned_paths": ["src/u1/**"], "acceptance_count": 1, "check_count": 1},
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

            tools = build_custom_tools(AgentRuntimeContext(run_dir=root))
            with self.assertRaises(PermissionError):
                tools["retrieve_producer_evidence"]["handler"]({}, {"workspace": str(ws), "agent": "coder"})
            with self.assertRaisesRegex(RuntimeError, "confined to declared .modport/in/"):
                tools["read_run_artifact"]["handler"]({"path": "artifacts/secret-rubric.json"}, {"workspace": str(ws), "agent": "coder"})
            ok_in = tools["read_run_artifact"]["handler"]({"path": ".modport/in/allowed.json"}, {"workspace": str(ws), "agent": "coder"})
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


if __name__ == "__main__":
    unittest.main()
