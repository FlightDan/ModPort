"""Telemetry redaction, subprocess diagnostics, and SDK runtime blob GC tests."""
from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from dispatcher_sdk import run_supervised_subprocess

from modport.evidence import workspace_lock
from modport.models import Budget, MigrationRequest
from modport.operations import MigrationOperations
from modport.process_diagnostics import (
    CgroupMemoryEvents,
    diagnose_process_exit,
    memory_event_delta,
    process_cgroup,
    read_memory_events,
    read_process_memory_events,
)
from modport.sdk_workflows import open_modport_workflow_engine
from modport.skill_runtime import resolve_skill_inputs
from modport.telemetry import (
    extract_agent_message,
    probe_process,
    public_last_message,
    redact,
    run_process,
)
from tests.support.stage_fakes import registry


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_process_exit_records_scoped_evidence_without_claiming_shared_oom(self):
        before = CgroupMemoryEvents("/test-scope", {"oom_kill": 0}, 1)
        after = CgroupMemoryEvents("/test-scope", {"oom_kill": 1}, 2)
        log = self.root / "killed.log"
        with (
            patch("modport.process_diagnostics.read_process_memory_events", return_value=before),
            patch("modport.process_diagnostics.read_memory_events", return_value=after),
        ):
            result = run_process(
                [sys.executable, "-c", "import os,signal;os.kill(os.getpid(),signal.SIGKILL)"],
                cwd=self.root,
                log=log,
            )
        self.assertEqual(-signal.SIGKILL, result.returncode)
        saved = log.read_text(encoding="utf-8")
        self.assertIn("process_diagnostic=cgroup_oom_observed", saved)
        self.assertIn("attribution=unknown", saved)

    def test_large_prompt_uses_stdin_without_truncation_or_deadlock(self):
        content = "完整失败上下文\n" * 30000 + "test-stdin-secret-value"
        code = (
            "import hashlib,sys; "
            'sys.stdout.write("ready" * 40000 + "\\n"); sys.stdout.flush(); '
            'sys.stderr.write("error" * 40000 + "\\n"); sys.stderr.flush(); '
            "print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())"
        )
        log = self.root / "large-input.log"
        result = run_process(
            [sys.executable, "-c", code],
            cwd=self.root,
            log=log,
            input_text=content,
            env={"TEST_API_KEY": "test-stdin-secret-value"},
            timeout=10,
        )
        self.assertEqual(0, result.returncode)
        self.assertIn(hashlib.sha256(content.encode()).hexdigest(), result.stdout)
        saved = Path(str(log) + ".stdin.txt").read_text(encoding="utf-8")
        self.assertNotIn("test-stdin-secret-value", saved)
        self.assertIn("完整失败上下文", saved)

    def test_large_input_timeout_and_spawn_failure_keep_redacted_stdin_log(self):
        content = "完整历史" * 100000 + "test-stdin-secret-value"
        for name, args, error in (
            ("timeout", [sys.executable, "-c", "import time;time.sleep(10)"], subprocess.TimeoutExpired),
            ("spawn", ["/does-not-exist"], FileNotFoundError),
        ):
            with self.subTest(name=name), self.assertRaises(error):
                run_process(
                    args,
                    cwd=self.root,
                    log=self.root / (name + ".log"),
                    input_text=content,
                    env={"TEST_API_KEY": "test-stdin-secret-value"},
                    timeout=0.2,
                )
            saved = (self.root / (name + ".log.stdin.txt")).read_text(encoding="utf-8")
            self.assertNotIn("test-stdin-secret-value", saved)
            self.assertIn("完整历史", saved)

    def test_timeout_still_applies_after_both_output_streams_close(self):
        code = "import os,time;os.close(1);os.close(2);time.sleep(5)"
        started = time.monotonic()
        log = self.root / "closed.log"
        with self.assertRaises(subprocess.TimeoutExpired):
            run_process([sys.executable, "-c", code], cwd=self.root, log=log, timeout=0.2)
        self.assertLess(time.monotonic() - started, 3)
        self.assertIn("status=timeout", log.read_text(encoding="utf-8"))

    @unittest.skipUnless(hasattr(os, "fork") and hasattr(os, "setsid"), "requires POSIX detached processes")
    def test_timeout_bounds_detached_pipe_drain_and_preserves_pending_logs(self):
        code = """import os, sys, time
if os.fork() == 0:
    os.setsid()
    with open(sys.argv[1], 'w') as marker:
        marker.write(str(os.getpid()))
    secret = os.environ['TEST_API_KEY'].encode()
    os.write(1, b'pending stdout ' + secret)
    os.write(2, b'pending stderr ' + secret)
    time.sleep(8)
    os._exit(0)
while not os.path.exists(sys.argv[1]):
    time.sleep(.01)
if sys.argv[2] == 'exit':
    os._exit(0)
time.sleep(8)
"""
        secret = "test-detached-secret"
        for leader in ("running", "exit"):
            with self.subTest(leader=leader):
                marker = self.root / (leader + ".pid")
                log = self.root / (leader + ".log")
                started = time.monotonic()
                try:
                    with self.assertRaises(subprocess.TimeoutExpired) as caught:
                        run_process(
                            [sys.executable, "-c", code, str(marker), leader],
                            cwd=self.root,
                            log=log,
                            timeout=0.3,
                            combine_output=False,
                            input_text="original prompt " + secret,
                            env={"TEST_API_KEY": secret},
                        )
                    self.assertLess(time.monotonic() - started, 3)
                    self.assertEqual(caught.exception.output, "pending stdout " + secret)
                    self.assertEqual(caught.exception.stderr, "pending stderr " + secret)
                    saved = log.read_text(encoding="utf-8")
                    self.assertIn("pending stdout [REDACTED]", saved)
                    self.assertIn("pending stderr [REDACTED]", saved)
                    self.assertIn("descendant pipes remained open", saved)
                    self.assertNotIn(secret, saved)
                    self.assertEqual(
                        Path(str(log) + ".stdin.txt").read_text(encoding="utf-8"),
                        "original prompt [REDACTED]",
                    )
                finally:
                    if marker.exists():
                        try:
                            os.kill(int(marker.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    @unittest.skipUnless(sys.platform.startswith("linux"), "uses Linux environment size rejection")
    def test_e2big_reports_os_rejection_without_dumping_environment_or_prompt(self):
        log = self.root / "oversized.log"
        environment_value = "private-environment-" + "x" * (2 * 1024 * 1024)
        prompt = "original prompt must stay in the stdin audit"
        with self.assertRaises(OSError) as caught:
            run_process(
                [sys.executable, "-c", "pass"],
                cwd=self.root,
                log=log,
                env={"MODPORT_TEST_LARGE_ENV": environment_value},
                input_text=prompt,
                timeout=2,
            )
        self.assertEqual(caught.exception.errno, errno.E2BIG)
        self.assertIn("arguments or environment", str(caught.exception))
        self.assertIsNone(caught.exception.filename)
        for diagnostic in (str(caught.exception), log.read_text(encoding="utf-8")):
            self.assertNotIn("private-environment-", diagnostic)
            self.assertNotIn(prompt, diagnostic)
        self.assertEqual(Path(str(log) + ".stdin.txt").read_text(encoding="utf-8"), prompt)

    def test_last_message_uses_public_json_event_and_existing_redaction(self):
        events = [
            {"type": "item.completed", "item": {"type": "reasoning", "text": "not a public message"}},
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "API_KEY=example-value; actual-sample-value"},
            },
        ]
        with patch.dict("os.environ", {"TEST_API_KEY": "actual-sample-value"}):
            message = public_last_message("\n".join(json.dumps(event) for event in events))
            mounted = extract_agent_message("plain text output", ["Summary API_KEY=example-value; actual-sample-value"])
        self.assertNotIn("actual-sample-value", message)
        self.assertNotIn("example-value", message)
        self.assertNotIn("not a public message", message)
        self.assertIn("No final", public_last_message("not json"))
        self.assertIn("Summary", mounted)
        self.assertNotIn("actual-sample-value", mounted)
        self.assertNotIn("example-value", mounted)
        self.assertIsNone(extract_agent_message("plain text without jsonl", []))

    def test_probe_keeps_stderr_out_of_stdout(self):
        result = probe_process(
            [sys.executable, "-c", 'import sys;print("out");print("err",file=sys.stderr)'],
            cwd=self.root,
            stderr=subprocess.DEVNULL,
            cancel_check=lambda: False,
        )
        self.assertEqual(result.stdout, "out\n")
        self.assertIsNone(result.stderr)

    def test_known_secret_and_private_reasoning(self):
        code = (
            'import json;print("env-secret-value");'
            'print(json.dumps({"type":"item.completed","item":{"type":"reasoning","text":"hidden thought"}}))'
        )
        script = self.root / "fake.py"
        script.write_text(code, encoding="utf-8")
        log = self.root / "a.log"
        run_process([sys.executable, str(script)], cwd=self.root, log=log, env={"TEST_API_KEY": "env-secret-value"})
        saved = log.read_text(encoding="utf-8")
        self.assertNotIn("hidden thought", saved)
        self.assertNotIn("env-secret-value", saved)
        self.assertEqual(
            redact(["--api-key", "private", "https://me:pw@example.test"]),
            ["--api-key", "[REDACTED]", "https://[REDACTED]@example.test"],
        )


class ProcessDiagnosticsTests(unittest.TestCase):
    @staticmethod
    def events(scope, *, oom=0, oom_kill=0, group=0):
        return CgroupMemoryEvents(scope, {"oom": oom, "oom_kill": oom_kill, "oom_group_kill": group}, 1.0)

    def test_sigkill_and_exit_137_are_not_oom_without_scoped_counter_change(self):
        before = self.events("/worker", oom=2, oom_kill=1)
        after = self.events("/worker", oom=2, oom_kill=1)
        for returncode in (-signal.SIGKILL, 137):
            with self.subTest(returncode=returncode):
                result = diagnose_process_exit(returncode, before=before, after=after)
                self.assertEqual("signal_exit", result.classification)
                self.assertEqual(signal.SIGKILL, result.signal_number)

    def test_only_exclusive_same_scope_sigkill_confirms_oom(self):
        before = self.events("/worker", oom=3, oom_kill=4)
        after = self.events("/worker", oom=4, oom_kill=5)
        result = diagnose_process_exit(137, before=before, after=after, exclusive_scope=True)
        self.assertEqual("confirmed_oom", result.classification)
        self.assertEqual("confirmed", result.attribution)
        self.assertEqual(1, result.memory_event_delta["oom_kill"])

        other = self.events("/other", oom=4, oom_kill=5)
        result = diagnose_process_exit(137, before=before, after=other)
        self.assertEqual("signal_exit", result.classification)
        self.assertEqual("scope_mismatch", result.evidence_status)

    def test_shared_cgroup_oom_is_observed_but_not_attributed(self):
        before = self.events("/shared", oom=3, oom_kill=4)
        after = self.events("/shared", oom=4, oom_kill=5)
        for returncode in (1, 137, -signal.SIGKILL, 0):
            with self.subTest(returncode=returncode):
                result = diagnose_process_exit(returncode, before=before, after=after)
                self.assertEqual("cgroup_oom_observed", result.classification)
                self.assertEqual("unknown", result.attribution)

    def test_exclusive_scope_still_requires_sigkill(self):
        before = self.events("/worker", oom=3, oom_kill=4)
        after = self.events("/worker", oom=4, oom_kill=5)
        result = diagnose_process_exit(1, before=before, after=after, exclusive_scope=True)
        self.assertEqual("cgroup_oom_observed", result.classification)
        self.assertEqual("unknown", result.attribution)

    def test_oom_observation_without_kill_is_not_a_confirmed_oom(self):
        before = self.events("/worker", oom=3, oom_kill=4)
        after = self.events("/worker", oom=4, oom_kill=4)
        result = diagnose_process_exit(137, before=before, after=after)
        self.assertEqual("signal_exit", result.classification)

        successful = diagnose_process_exit(
            0, before=before, after=self.events("/worker", oom=4, oom_kill=5), exclusive_scope=True
        )
        self.assertEqual("cgroup_oom_observed", successful.classification)
        self.assertEqual("unknown", successful.attribution)

    def test_admission_timeout_process_timeout_deadline_and_unknown_are_distinct(self):
        self.assertEqual(
            "memory_admission_timeout",
            diagnose_process_exit(None, admission="timeout").classification,
        )
        self.assertEqual(
            "process_timeout",
            diagnose_process_exit(-signal.SIGKILL, timed_out=True).classification,
        )
        self.assertEqual(
            "deadline_exceeded",
            diagnose_process_exit(None, deadline_exceeded=True).classification,
        )
        self.assertEqual("unknown", diagnose_process_exit(None).classification)

    def test_memory_events_reader_is_bounded_to_supplied_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "memory.events").write_text("low 0\nhigh 2\nmax 3\noom 4\noom_kill 5\n", encoding="ascii")
            (root / "memory.max").write_text("max\n")
            (root / "memory.peak").write_text("12345\n")
            snapshot = read_memory_events(root, clock=lambda: 9.0)
        self.assertIsNone(snapshot.error)
        self.assertEqual(str(root), snapshot.scope)
        self.assertEqual(5, snapshot.counters["oom_kill"])
        self.assertEqual(0, snapshot.counters["oom_group_kill"])
        self.assertEqual("max", snapshot.memory["memory.max"])
        self.assertEqual(12345, snapshot.memory["memory.peak"])
        self.assertIsNone(snapshot.memory["memory.current"])
        self.assertIn("memory.current", snapshot.memory_errors)

    def test_counter_reset_is_not_evidence(self):
        before = self.events("/worker", oom_kill=5)
        after = self.events("/worker", oom_kill=1)
        delta, status = memory_event_delta(before, after)
        self.assertEqual({}, delta)
        self.assertEqual("counter_reset", status)

    def test_process_probe_resolves_the_target_pid_cgroup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proc = root / "proc"
            process = proc / "42"
            cgroup = root / "sys/fs/cgroup/workers/42"
            process.mkdir(parents=True)
            cgroup.mkdir(parents=True)
            (process / "cgroup").write_text("0::/workers/42\n", encoding="utf-8")
            (process / "mountinfo").write_text(
                f"29 23 0:26 / {root / 'sys/fs/cgroup'} rw - cgroup2 cgroup rw\n",
                encoding="utf-8",
            )
            (cgroup / "memory.events").write_text("oom 1\noom_kill 2\noom_group_kill 0\n", encoding="ascii")
            resolved, error = process_cgroup(42, proc_root=proc)
            self.assertIsNone(error)
            self.assertEqual(cgroup, resolved)
            snapshot = read_process_memory_events(42, proc_root=proc, clock=lambda: 8.0)
        self.assertIsNone(snapshot.error)
        self.assertEqual(str(cgroup), snapshot.scope)
        self.assertEqual(2, snapshot.counters["oom_kill"])


class ProcessRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_native_workflow_engine_executes_triad_steps_and_gcs_unreferenced_sdk_blobs(self):
        ops = MigrationOperations(handlers=registry(), isolation_mode="thread")
        req = MigrationRequest(
            "demo_mod",
            "https://example.invalid/demo.git",
            "1.21",
            "26.1",
            source_revision="a" * 40,
            workflow_mode="skill_generation",
            skill_kind="platform",
            budget=Budget(max_seconds=60),
        )
        run_dir = self.root / "run"
        run = ops.submit(req, run_dir=run_dir, run_id="process")
        eng = open_modport_workflow_engine(run_dir, enable_dbos=False)
        try:
            orphan_handle = eng.blobs.put_bytes(b"orphan-unreferenced-blob", name="orphan.bin")
            orphan_digest = orphan_handle.sha256
            self.assertTrue(eng.blobs.exists(orphan_digest))
        finally:
            eng.close()
        done = ops.execute(run)
        self.assertEqual("succeeded", done.status)
        self.assertFalse((run_dir / "audit.sqlite3").exists())
        eng2 = open_modport_workflow_engine(run_dir, enable_dbos=False)
        try:
            self.assertFalse(eng2.blobs.exists(orphan_digest))
        finally:
            eng2.close()

    def test_timeout_kills_external_writer_and_keeps_effect_uncertain(self):
        child_pid_file = self.root / "child-pid"
        code = (
            "import os, time; from pathlib import Path; "
            f"Path({str(child_pid_file)!r}).write_text(str(os.getpid())); "
            "time.sleep(30)"
        )
        res = run_supervised_subprocess(
            [sys.executable, "-c", code],
            cwd=self.root,
            timeout_seconds=0.5,
            receipt_dir=self.root / "receipts",
        )
        self.assertTrue(res.timed_out)
        self.assertTrue(res.reaped)
        self.assertEqual("reaped", res.reap_state)
        pid = int(child_pid_file.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        with workspace_lock(self.root, blocking=False):
            pass

    def test_skill_input_validation_fails_closed_on_missing_or_invalid_skill_kind(self):
        for bad_kind in ("", "invalid_kind", None):
            with self.subTest(skill_kind=bad_kind):
                with self.assertRaises(ValueError):
                    resolve_skill_inputs({"workflow_mode": "skill_generation", "skill_kind": bad_kind})


if __name__ == "__main__":
    unittest.main()
