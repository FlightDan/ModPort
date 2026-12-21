"""Environment failures, fixed host actions and actual Dispatcher workflow routing."""

import json
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from dispatcher_sdk import Decision
from dispatcher_sdk.agents.model_client import ModelTurnResponse

from modport.agent_runtime import build_agent_app
from modport.build_environment import _launcher_major
from modport.environment_repair import (
    EnvironmentAttempt, EnvironmentFailure, classify, public_excerpt, windows_daemon_failure,
)
from modport.models import Budget, MigrationRequest
from modport.operations import MigrationOperations
from modport.producer_evidence import retrieve
from modport.target_session import target_session_support_files
from modport.windows_sandbox import _appcontainer_paths, SandboxUnavailableError
from tests.support.stage_fakes import FixtureHandler, registry


TEMP_ERROR = (r"java.io.IOException: java.io.tmpdir is set to a directory that doesn't exist: "
              r"C:\Users\tester\AppData\Local\Packages\modport.123\AC\Packages\modport.123\AC\Temp")


class EnvironmentDiagnosticsTests(unittest.TestCase):
    def test_appcontainer_projection_only_once(self):
        base = PureWindowsPath(r"C:\Users\test user\AppData\Local")
        profile = base / "Packages/modport.123/AC"
        env = _appcontainer_paths(profile, "modport.123")
        self.assertEqual(profile, PureWindowsPath(env["LOCALAPPDATA"]) / "Packages/modport.123/AC")
        for key in ("TMP", "TEMP", "MODPORT_SANDBOX_TEMP"):
            self.assertEqual(str(profile / "Temp"), env[key])
        with self.assertRaises(SandboxUnavailableError):
            _appcontainer_paths(profile, "modport.other")

    def test_nested_launcher_has_explicit_windows_pipes_and_temp(self):
        ns = {"__name__": "test_launcher"}
        exec(target_session_support_files()["gradle-launch.py"], ns)
        with TemporaryDirectory() as tmp:
            env = {"JAVA_HOME": tmp, "MODPORT_SANDBOX_TEMP": tmp, "MODPORT_GRADLE_USER_HOME": tmp}
            ns["os"] = SimpleNamespace(name="nt", environ=env)
            ns["sys"] = SimpleNamespace(argv=["python", "--", "gradlew.bat", "compileJava"],
                                        stdout=object(), stderr=object())
            call = Mock(return_value=1)
            ns["subprocess"] = SimpleNamespace(call=call, DEVNULL=-3)
            self.assertEqual(1, ns["main"]())
            self.assertIn("-Djava.io.tmpdir=" + tmp, call.call_args.args[0])
            self.assertEqual(tmp, call.call_args.kwargs["env"]["TMP"])
            self.assertIs(ns["sys"].stderr, call.call_args.kwargs["stderr"])
            self.assertIs(ns["sys"].stdout, call.call_args.kwargs["stdout"])

    def test_classify_nested_causes(self):
        for output, expected in (
            (TEMP_ERROR, "sandbox_temp"), ("", "missing_output"), ("bwrap: invalid uid map", "sandbox"),
            ("Could not resolve x\nCaused by: UnknownHostException", "network"),
            ("Could not resolve x\nPKIX path building failed", "tls"),
            ("AccessDeniedException", "permission"), ("Could not resolve foo:bar:1", "dependency"),
            ("Cannot find a Java installation on your machine", "jdk_missing"),
            ("Unsupported class file major version 69", "jdk_incompatible"),
            ("Configuration cache cannot be stored", "configuration"),
            ("Execution failed for task ':compileJava'", "mdk_build"),
        ):
            self.assertEqual(expected, classify(output), output)
        self.assertNotIn("secret123", public_excerpt("password='secret123'"))
        self.assertNotIn("secret123", public_excerpt("Authorization: Bearer secret123"))

    def test_empty_pipe_fallback_requires_one_fresh_matching_native_build(self):
        with TemporaryDirectory() as tmp:
            cache = Path(tmp)
            logs = cache / "daemon/9.2.1"
            logs.mkdir(parents=True)
            workspace = PureWindowsPath(r"C:\ModPort\instances\one\toolchains\mdk")
            body = (f"Build{{id=123-456, currentDir={workspace}}}\n"
                    f"* What went wrong:\n{TEMP_ERROR} password=secret123\n* Try:\n")
            (logs / "daemon-123.out.log").write_text(body)
            excerpt = windows_daemon_failure(cache, "9.2.1", workspace, 0)
            self.assertEqual("sandbox_temp", classify(excerpt))
            self.assertNotIn("secret123", excerpt)
            self.assertFalse(windows_daemon_failure(cache, "9.2.1", workspace.parent, 0))
            self.assertFalse(windows_daemon_failure(cache, "9.2.1", workspace, time.time_ns() + 10**9))
            (logs / "daemon-456.out.log").write_text(body)
            self.assertFalse(windows_daemon_failure(cache, "9.2.1", workspace, 0))

    def test_attempt_logs_are_independent_redacted_and_visible_to_proof(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "logs").mkdir()
            for n in range(2):
                attempt = EnvironmentAttempt(root)
                attempt.log.write_text(f"{TEMP_ERROR} token=hide-me {n}")
                message = str(attempt.failure("sandbox_temp", attempt.log.read_text()))
                self.assertNotIn("hide-me", message)
                self.assertIn("java.io.tmpdir", message)
            paths = retrieve(root)["host_diagnostics"]
            self.assertEqual(2, sum("diagnostics/environment-" in path for path in paths))
            self.assertEqual(2, sum("logs/mdk-java-toolchain-" in path for path in paths))
            for path in paths:
                content = retrieve(root, path=path)["content"]
                self.assertIn("java.io.tmpdir", content)
                self.assertNotIn("hide-me", content)
            (root / "logs/mdk-java-toolchain-unknown.log").write_text("private")
            with self.assertRaises(ValueError):
                retrieve(root, path="logs/mdk-java-toolchain-unknown.log")

    def test_gradle_launch_matrix(self):
        for wrapper, compiler, expected in (
            ("8.1.1", 17, 17), ("8.1.1", 20, 17), ("8.4", 21, 17), ("8.5", 21, 21),
            ("9.0", 25, 21), ("9.2.1", 25, 25), ("9.2.1", 8, 21), ("7.2", 17, 11),
        ):
            self.assertEqual(expected, _launcher_major(wrapper, compiler))
        self.assertEqual(21, _launcher_major("9.2.1", 25, alternate=True))


class RepairRoutingTests(unittest.TestCase):
    def test_agent_runtime_only_returns_a_structured_host_choice(self):
        seen = []
        answer = {"action": "refresh_dependencies", "reason": "missing cached dependency"}

        class Model:
            def complete_turn(self, messages, tools, **kwargs):
                seen.append((messages, [tool["name"] for tool in tools]))
                return ModelTurnResponse(text=json.dumps(answer))

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = build_agent_app(root, model_client=Model())
            try:
                ws = root / "workspaces" / "repair"
                ws.mkdir()
                result = app.invoke("environment_repair", {
                    "diagnostic": "Could not resolve gradle module",
                    "allowed_actions": ["refresh_dependencies"], "attempted": [],
                }, workspace=ws).wait(timeout=10)
                self.assertEqual(answer, result)
                self.assertIn("Could not resolve gradle module", str(seen[0][0]))
                self.assertFalse(set(seen[0][1]) & {"shell", "bash", "build", "write", "edit", "proof"})
            finally:
                app.close()

    def exercise(self, cause, action, *, succeeds=True, limit=2):
        history = []
        fallback = FixtureHandler()

        def environment(ctx, **kwargs):
            history.append(("environment", list(kwargs.get("repairs", []))))
            if succeeds and kwargs.get("repairs"):
                return fallback(ctx, **kwargs)
            raise EnvironmentFailure(f"environment_{cause}: test evidence from Gradle")

        def repair(ctx, *, diagnostic, allowed_actions, attempted):
            history.append(("agent", diagnostic, list(allowed_actions), list(attempted)))
            return {"action": action, "reason": "test evidence"}

        def supervisor(ctx, *args, **kwargs):
            if ctx.get("kind") == "periodic":
                return Decision.ok("periodic")
            history.append(("supervisor", str(ctx)[:400]))
            return Decision.retry("test refusal of blind retries")

        handlers = registry(overrides={"environment": environment, "environment_repair": repair,
                                       "supervisor": supervisor})
        with TemporaryDirectory() as tmp:
            ops = MigrationOperations(handlers=handlers, isolation_mode="thread")
            req = MigrationRequest("demo", "https://example.invalid/demo.git", "1.20.1", "26.1",
                                   source_revision="a" * 40, validation_scope="compile_package",
                                   budget=Budget(max_seconds=120, max_rework_rounds=limit))
            done = ops.run(req, run_dir=Path(tmp) / "run", run_id="env-repair")
            return done.status, history

    def test_agent_only_after_failure_then_verified_step_feeds_downstream(self):
        status, history = self.exercise("dependency", "refresh_dependencies")
        self.assertEqual("succeeded", status, history)
        self.assertEqual(["environment", "agent", "environment"], [h[0] for h in history])
        self.assertIn("test evidence", history[1][1])
        self.assertEqual(["refresh_dependencies"], history[-1][1])

    def test_sandbox_fault_bypasses_agent_and_unchanged_retry(self):
        status, history = self.exercise("sandbox_temp", "private_jdk")
        self.assertNotEqual("succeeded", status)
        self.assertEqual(["environment", "supervisor"], [h[0] for h in history], history)

    def test_off_category_action_cannot_trigger_host_work(self):
        status, history = self.exercise("dependency", "private_jdk")
        self.assertNotEqual("succeeded", status)
        self.assertEqual(["environment", "agent", "supervisor"], [h[0] for h in history], history)

    def test_zero_rework_budget_skips_agent(self):
        status, history = self.exercise("dependency", "refresh_dependencies", limit=0)
        self.assertEqual("waiting", status)
        self.assertEqual(["environment", "supervisor"], [h[0] for h in history])

    def test_repeated_failure_cannot_repeat_action(self):
        status, history = self.exercise("dependency", "refresh_dependencies", succeeds=False)
        self.assertNotEqual("succeeded", status)
        self.assertEqual(["environment", "agent", "environment", "supervisor"],
                         [h[0] for h in history], history)
