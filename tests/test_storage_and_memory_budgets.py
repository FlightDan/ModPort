"""Storage inventory, lifecycle, maintenance, settlement, memory admission, and lease tests."""
# --- Source: test_storage_budget.py ---
from pathlib import Path

import sqlite3

import stat

import sys

import tempfile

from types import SimpleNamespace

import unittest

from unittest.mock import MagicMock, patch

from modport import storage_budget as storage

MIB = 1024 * 1024

GIB = 1024 * MIB

class StoragePolicyTests(unittest.TestCase):
    def test_defaults_and_serialization(self):
        policy = storage.StoragePolicy()
        self.assertEqual(policy.sdk_limit_bytes, 512 * MIB)
        self.assertEqual(policy.sdk_safety_bytes, 64 * MIB)
        self.assertEqual(policy.run_soft_limit_bytes, 20 * GIB)
        self.assertEqual(policy.min_free_bytes, 2 * GIB)
        self.assertEqual(storage.StoragePolicy(**policy.to_dict()), policy)

    def test_environment_accepts_larger_finite_positive_limits(self):
        policy = storage.StoragePolicy.from_env({
            "MODPORT_SDK_STORAGE_LIMIT_MIB": "2048",
            "MODPORT_SDK_STORAGE_SAFETY_MIB": "128",
            "MODPORT_RUN_STORAGE_LIMIT_MIB": "40960",
            "MODPORT_STORAGE_MIN_FREE_MIB": "4096",
        })
        self.assertEqual(policy.sdk_limit_bytes, 2048 * MIB)
        self.assertEqual(policy.sdk_safety_bytes, 128 * MIB)
        self.assertEqual(policy.run_soft_limit_bytes, 40 * GIB)
        self.assertEqual(policy.min_free_bytes, 4 * GIB)

    def test_environment_cannot_disable_a_limit(self):
        names = (
            "MODPORT_SDK_STORAGE_LIMIT_MIB",
            "MODPORT_SDK_STORAGE_SAFETY_MIB",
            "MODPORT_RUN_STORAGE_LIMIT_MIB",
            "MODPORT_STORAGE_MIN_FREE_MIB",
        )
        for name in names:
            for value in (None, "", "0", "-1", "1.5", "inf", " 1"):
                with self.subTest(name=name, value=value):
                    with self.assertRaises(ValueError):
                        storage.StoragePolicy.from_env({name: value})

    def test_safety_reserve_must_fit_inside_sdk_limit(self):
        with self.assertRaises(ValueError):
            storage.StoragePolicy(sdk_limit_bytes=MIB, sdk_safety_bytes=MIB)

    def test_environment_cannot_weaken_fixed_reserve_floors(self):
        for environment in (
            {"MODPORT_SDK_STORAGE_SAFETY_MIB": "63"},
            {"MODPORT_STORAGE_MIN_FREE_MIB": "2047"},
        ):
            with self.subTest(environment=environment):
                with self.assertRaises(ValueError):
                    storage.StoragePolicy.from_env(environment)

class StorageBudgetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "run"
        self.root.mkdir()
        self.policy = storage.StoragePolicy(
            sdk_limit_bytes=512 * MIB,
            sdk_safety_bytes=64 * MIB,
            run_soft_limit_bytes=16 * MIB,
            min_free_bytes=2 * GIB,
        )

    def enough_space(self, free=100 * GIB):
        return patch.object(storage.shutil, "disk_usage", return_value=SimpleNamespace(free=free))

    def test_real_sparse_sdk_file_is_rejected_without_importing_sdk(self):
        database = self.root / ".modport/sdk/state.sqlite3"
        database.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE facts (value TEXT)")
        with database.open("r+b") as stream:
            stream.truncate(448 * MIB + 1)
        before = (database.stat().st_size, database.stat().st_mtime_ns)
        with self.enough_space(), patch.dict(sys.modules, {"dispatcher_sdk": None}):
            with self.assertRaisesRegex(storage.StorageBudgetError, "sdk current=.*limit=.*safety_reserve"):
                storage.check_storage_budget(
                    self.root, policy=self.policy, phase="tick", record=False)
        self.assertEqual((database.stat().st_size, database.stat().st_mtime_ns), before)
        self.assertFalse((self.root / "artifacts").exists())

    def test_low_space_is_rejected_with_clear_metrics(self):
        with self.enough_space(2 * GIB - 1):
            with self.assertRaises(storage.StorageBudgetError) as raised:
                storage.check_storage_budget(
                    self.root, policy=self.policy, phase="recover", record=False)
        self.assertIn("filesystem free=", str(raised.exception))
        self.assertIn("reserve=", str(raised.exception))
        self.assertEqual(raised.exception.report["violations"], ["free_space"])

    def test_pending_bytes_reserve_sdk_and_free_space(self):
        database = self.root / ".modport/sdk/state.sqlite3"
        database.parent.mkdir(parents=True, exist_ok=True)
        with database.open("wb") as stream:
            stream.truncate(447 * MIB)
        with self.enough_space():
            accepted = storage.check_storage_budget(
                self.root, policy=self.policy, phase="tick", pending_bytes=MIB,
                record=False)
            self.assertEqual(accepted["sdk_projected_bytes"], 448 * MIB)
            with self.assertRaises(storage.StorageBudgetError) as raised:
                storage.check_storage_budget(
                    self.root, policy=self.policy, phase="tick", pending_bytes=MIB + 1,
                    record=False)
        self.assertEqual(raised.exception.report["violations"], ["sdk"])

        with self.enough_space(2 * GIB + MIB):
            storage.check_storage_budget(
                self.root, policy=self.policy, phase="tick", pending_bytes=MIB,
                record=False)
            with self.assertRaises(storage.StorageBudgetError) as raised:
                storage.check_storage_budget(
                    self.root, policy=self.policy, phase="tick", pending_bytes=MIB + 1,
                    record=False)
        self.assertIn("free_space", raised.exception.report["violations"])

    def test_settlement_can_spend_sdk_reserve_but_does_not_admit_new_work(self):
        database = self.root / ".modport/sdk/state.sqlite3"
        database.parent.mkdir(parents=True, exist_ok=True)
        with database.open("wb") as stream:
            stream.truncate(480 * MIB)
        with self.enough_space():
            # A stage name is not settlement authority.
            with self.assertRaises(storage.StorageBudgetError) as raised:
                storage.check_storage_budget(self.root, policy=self.policy,
                    phase="kernel-recovery:coder:effect-result", record=False)
            self.assertEqual(raised.exception.report["purpose"], "admission")
            self.assertEqual(raised.exception.report["violations"], ["sdk"])
            report = storage.check_storage_budget(self.root, policy=self.policy,
                phase="tick", pending_bytes=MIB, settlement=True, record=False)
        self.assertEqual(report["purpose"], "settlement")
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["sdk_admission_limit_bytes"], 448 * MIB)
        self.assertEqual(report["sdk_remaining_bytes"], 31 * MIB)
        self.assertEqual(report["sdk_safety_available_bytes"], 31 * MIB)
        self.assertEqual(report["sdk_safety_used_bytes"], 33 * MIB)

    def test_settlement_absolute_sdk_boundary_includes_pending_bytes(self):
        db = self.root / ".modport/sdk/state.sqlite3"
        db.parent.mkdir(parents=True, exist_ok=True)
        with db.open("wb") as stream:
            stream.truncate(511 * MIB)
        with self.enough_space():
            report = storage.check_storage_budget(self.root, policy=self.policy,
                phase="tick", pending_bytes=MIB, settlement=True, record=False)
            self.assertEqual(report["sdk_remaining_bytes"], 0)
            self.assertEqual(report["sdk_safety_available_bytes"], 0)
            with self.assertRaises(storage.StorageBudgetError) as raised:
                storage.check_storage_budget(self.root, policy=self.policy,
                    phase="tick", pending_bytes=MIB + 1, settlement=True, record=False)
        self.assertEqual(raised.exception.report["violations"], ["sdk"])
        self.assertIn("purpose=settlement", str(raised.exception))

    def test_settlement_preserves_filesystem_reserve_including_pending_bytes(self):
        with self.enough_space(2 * GIB + MIB):
            storage.check_storage_budget(self.root, policy=self.policy, phase="tick",
                pending_bytes=MIB, settlement=True, record=False)
            with self.assertRaises(storage.StorageBudgetError) as raised:
                storage.check_storage_budget(self.root, policy=self.policy, phase="tick",
                    pending_bytes=MIB + 1, settlement=True, record=False)
        self.assertEqual(raised.exception.report["violations"], ["free_space"])


    def test_missing_root_uses_nearest_existing_parent_without_creating_it(self):
        missing = self.root / "future" / "nested"
        with patch.object(storage.shutil, "disk_usage",
                          return_value=SimpleNamespace(free=100 * GIB)) as usage:
            report = storage.check_storage_budget(
                missing, policy=self.policy, phase="submit", record=True)
        usage.assert_called_once_with(self.root)
        self.assertFalse(missing.exists())

    def test_nonregular_sdk_sidecar_fails_closed(self):
        sidecar = self.root / ".modport/sdk/state.sqlite3-wal"
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.symlink_to(self.root / "outside")
        with self.enough_space():
            with self.assertRaisesRegex(storage.StorageBudgetError, "not a regular file"):
                storage.check_storage_budget(
                    self.root, policy=self.policy, phase="tick", record=False)



# --- Source: test_storage_settlement.py ---
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from tests.support.stage_fakes import Clock, registry
from modport import Budget, MigrationOperations, MigrationRequest, storage_budget
from modport.memory_admission import MemorySnapshot
from modport.native_projection import read_run_snapshot_readonly
from modport.sdk_workflows import open_modport_workflow_engine
from modport.storage_budget import StorageBudgetError, check_storage_budget
from modport.workflow import WORKFLOW_VERSION
_src4_MIB = 1024 * 1024


class StorageSettlementTests(unittest.TestCase):

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'run'
        self.pressure = {'sdk_bytes': 0}
        self.calls = []
        self.fill_reserve = False
        self.clock = Clock()
        self.handlers = registry()
        self.operations = MigrationOperations(
            memory_probe=lambda: MemorySnapshot(64 * 1024 ** 3, 64 * 1024 ** 3, 'fixture'),
            handlers=self.handlers,
            isolation_mode='thread',
            clock=self.clock,
        )
        request = MigrationRequest(
            'mod', 'https://example.invalid/mod.git', '1.20.1', '26.1.2',
            source_revision='a' * 40, budget=Budget(max_seconds=1200),
            validation_scope='compile_package',
        )
        self.run = self.operations.submit(request, run_dir=self.root, run_id='storage-settlement')
        self.header = self.run.snapshot['input']
        self.assertEqual(WORKFLOW_VERSION, self.run.snapshot['definition']['workflow_version'])

    def measured_pressure(self):
        return patch.object(storage_budget, '_sdk_bytes', side_effect=lambda root: self.pressure['sdk_bytes'])

    def _run_stage(self, engine, stage_id: str, attempt: int = 1, *, admit: bool = True, is_agent: bool | None = None):
        if admit:
            check_storage_budget(self.root, phase='execute')
        exec_id = f'{self.run.run_id}:{stage_id}:{attempt}'
        self.calls.append(exec_id)
        if self.fill_reserve:
            self.pressure['sdk_bytes'] = 480 * _src4_MIB
        tid = f'root/{stage_id}'
        kind = 'role' if (is_agent if is_agent is not None else stage_id == 'research_cleanup') else 'stage'
        engine.store.register_or_invalidate_ticket(
            run_id=self.run.run_id, ticket_id=tid, scope_path='root', role=stage_id,
            instance_key=None, kind=kind, reworkable=False, owner_loop_key=None,
            input_digest=f'd-{stage_id}-{attempt}', input_lineage=[], payload={},
        )
        inv_id = f'inv-{exec_id}' if kind == 'role' else None
        engine.store.settle_ticket(
            run_id=self.run.run_id, ticket_id=tid, rev=attempt, role=stage_id,
            instance_key=None, input_digest=f'd-{stage_id}-{attempt}', input_lineage=(),
            data={'command_id': exec_id, 'status': 'completed', 'stage_id': stage_id, 'task_id': stage_id},
            artifacts={}, git_commit=None, session_id=None, invocation_id=inv_id,
        )
        return exec_id, {'status': 'completed', 'command_id': exec_id}

    def test_public_cancel_can_settle_inside_admission_reserve(self):
        with self.measured_pressure():
            engine = open_modport_workflow_engine(self.root, enable_dbos=False)
            try:
                self._run_stage(engine, 'source')
                before = read_run_snapshot_readonly(self.root, self.run.run_id)
                assignments = before['application_state']['agent_assignments']
                self.pressure['sdk_bytes'] = 480 * _src4_MIB
                with self.assertRaises(StorageBudgetError):
                    self._run_stage(engine, 'research_cleanup')
            finally:
                engine.close()
            cancelled = self.operations.cancel(self.root, self.run.run_id).snapshot
            self.assertEqual('cancelled', cancelled['state'])
            self.assertEqual(assignments, cancelled['application_state']['agent_assignments'])

    def test_new_agent_dispatch_waits_without_charges_or_revision_churn_then_resumes(self):
        engine = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            with self.measured_pressure():
                self._run_stage(engine, 'source')
                before = read_run_snapshot_readonly(self.root, self.run.run_id)
                assignments = before['application_state']['agent_assignments']
                revision = before['revision']
                self.pressure['sdk_bytes'] = 480 * _src4_MIB
                for _ in range(3):
                    with self.assertRaises(StorageBudgetError):
                        self._run_stage(engine, 'research_cleanup')
                    snap_mid = read_run_snapshot_readonly(self.root, self.run.run_id)
                    self.assertEqual(revision, snap_mid['revision'])
                    self.assertEqual(assignments, snap_mid['application_state']['agent_assignments'])
                self.pressure['sdk_bytes'] = 0
                self._run_stage(engine, 'research_cleanup')
                after = read_run_snapshot_readonly(self.root, self.run.run_id)
                self.assertEqual(before['input'], after['input'])
                self.assertEqual(before['definition'], after['definition'])
                self.assertGreater(after['application_state']['agent_assignments'], assignments)
        finally:
            engine.close()

    def test_started_handler_commits_receipt_and_execution_while_using_reserve(self):
        engine = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            with self.measured_pressure():
                self.fill_reserve = True
                exec_id, _ = self._run_stage(engine, 'research_cleanup')
                self.assertEqual([exec_id], self.calls)
                attempt = read_run_snapshot_readonly(self.root, self.run.run_id)['tasks']['research_cleanup']['attempts'][0]
                self.assertEqual('succeeded', attempt['state'])
                self.assertEqual('completed', attempt['result']['value']['status'])
        finally:
            engine.close()

    def test_user_stop_releases_storage_wait_and_finishes_while_pressure_remains(self):
        with self.measured_pressure():
            engine = open_modport_workflow_engine(self.root, enable_dbos=False)
            try:
                self._run_stage(engine, 'source')
                before = read_run_snapshot_readonly(self.root, self.run.run_id)
                assignments = before['application_state']['agent_assignments']
                self.pressure['sdk_bytes'] = 480 * _src4_MIB
            finally:
                engine.close()
            stopped = self.operations.cancel(self.root, self.run.run_id).snapshot
            self.assertEqual('cancelled', stopped['state'])
            self.assertTrue(stopped['application_state']['user_cancelled'])
            self.assertEqual(assignments, stopped['application_state']['agent_assignments'])
            self.assertEqual(before['input'], stopped['input'])
            self.assertEqual(before['definition'], stopped['definition'])

    def test_dispatched_work_can_start_after_pressure_uses_settlement_reserve(self):
        engine = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            with self.measured_pressure():
                self.pressure['sdk_bytes'] = 480 * _src4_MIB
                check_storage_budget(self.root, phase='cancel', settlement=True)
                exec_id, res = self._run_stage(engine, 'source', admit=False)
                self.assertEqual('completed', res['status'])
                self.assertEqual([exec_id], self.calls)
        finally:
            engine.close()

    def test_completed_effect_replay_under_pressure_skips_new_business_admission(self):
        engine = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            with self.measured_pressure():
                exec_id, first_res = self._run_stage(engine, 'research_cleanup', attempt=1)
                self.assertEqual('completed', first_res['status'])
                self.assertEqual([exec_id], self.calls)
                self.pressure['sdk_bytes'] = 480 * _src4_MIB
                settled = engine.store.get_snapshot(self.run.run_id, 'root/research_cleanup', rev=1)
                self.assertIsNotNone(settled)
                self.assertEqual('completed', settled['data']['status'])
                self.assertEqual([exec_id], self.calls)
        finally:
            engine.close()



# --- Source: test_target_runtime_storage.py ---
from dataclasses import replace

import json

import os

from pathlib import Path

import subprocess

import sys

import tempfile

import unittest

from unittest.mock import patch

from urllib.parse import quote

from types import SimpleNamespace

from modport.client_harness import client_harness_support_files, preflight_command

from modport.target_runtime import prepare_target_runtime, TARGET_RUNTIME_ENV

from modport.workflow import WORKFLOW_VERSION

class TargetRuntimeStorageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = self.root / 'worktree'
        self.workspace.mkdir()
        self.command = SimpleNamespace(
            run_id='run', task_id='target', stage_id='target_build', command_id='author-child:attempt',
            run_dir=str(self.root), payload={}, options={'workflow_version': WORKFLOW_VERSION},
        )

    def test_each_invocation_is_empty_private_run_owned_and_has_host_environment(self):
        with patch.dict(os.environ, {'PRIVATE_CREDENTIAL': 'must not be inherited'}):
            first, environment = prepare_target_runtime(self.root, self.command,
                environment={'MODPORT_EXECUTION_ID': self.command.command_id})
            second, _ = prepare_target_runtime(self.root, self.command)
        self.assertNotEqual(first, second)
        self.assertEqual(self.root / 'runtime/target' / quote(self.command.command_id, safe=''), first.parent)
        self.assertEqual([], list(first.iterdir()))
        self.assertFalse(first.is_relative_to(self.workspace))
        self.assertEqual('/modport-runtime', environment[TARGET_RUNTIME_ENV])
        self.assertNotIn('PRIVATE_CREDENTIAL', environment)
        if os.name != 'nt':
            self.assertEqual(0o700, first.stat().st_mode & 0o777)
        self.assertFalse((self.workspace / '.modport').exists())

    def test_caller_cannot_override_grant_and_predecessor_keeps_frozen_layout(self):
        for key in [TARGET_RUNTIME_ENV, TARGET_RUNTIME_ENV.lower()]:
            with self.assertRaisesRegex(ValueError, 'host-owned'):
                prepare_target_runtime(self.root, self.command, environment={key: '/arbitrary'})
        directory, environment = prepare_target_runtime(self.root,
            None, environment={'MODPORT_EXECUTION_ID': 'old'})
        self.assertIsNone(directory)
        self.assertEqual({'MODPORT_EXECUTION_ID': 'old'}, environment)
        self.assertFalse((self.root / 'runtime').exists())

    def test_runtime_ancestor_link_rejected_without_writes_outside_run(self):
        with tempfile.TemporaryDirectory() as external:
            (self.root / 'runtime').symlink_to(Path(external), target_is_directory=True)
            with self.assertRaises((OSError, ValueError)):
                prepare_target_runtime(self.root, self.command)
            self.assertEqual([], list(Path(external).iterdir()))

    def test_windows_producer_serializes_native_environment_and_writable_grant(self):
        self.exercise_windows_runtime_grant(self.command, readonly=False)

    def test_windows_recovery_producer_serializes_readonly_runtime_grant(self):
        rec_op = SimpleNamespace(**{**self.command.__dict__, 'stage_id': 'test_recover'})
        self.exercise_windows_runtime_grant(rec_op, readonly=True)

    def exercise_windows_runtime_grant(self, operation, *, readonly):
        from modport.windows_build import build_command
        from modport.windows_sandbox import SandboxMount, WindowsSandboxSpec, translate_sandbox_paths
        java = self.root / 'toolchains/native-jdk'
        (java / 'bin').mkdir(parents=True)
        (java / 'bin/java.exe').write_bytes(b'fixture executable; never launched')
        with patch('modport.windows_build._materialize_runtime', return_value=java):
            argv = build_command(self.root, self.workspace,
                ['java', '/modport-runtime/server/fixture.jar'], cache_name='target-cache',
                java_home=java, operation=operation, timeout_seconds=10)
        value = json.loads(Path(argv[argv.index('--spec') + 1]).read_text())
        mounts = [SandboxMount(Path(item['source']), item['target'], item['readonly'],
                               item['credential_filtered']) for item in value['mounts']]
        runtime = next(mount for mount in mounts if mount.target == '/modport-runtime')
        self.assertEqual(readonly, runtime.readonly)
        self.assertEqual(str(runtime.source), value['environment'][TARGET_RUNTIME_ENV])
        self.assertFalse(runtime.source.is_relative_to(self.workspace))
        spec = WindowsSandboxSpec(value['argv'], Path(value['cwd']), Path(value['private_root']),
            mounts, environment=value['environment'], java_home=Path(value['java_home']))
        self.assertEqual(str(runtime.source) + '/server/fixture.jar',
                         translate_sandbox_paths(spec.argv, spec.mounts)[1])
        with self.assertRaisesRegex(ValueError, 'host-owned'):
            build_command(self.root, self.workspace, ['java'], cache_name='target-cache',
                environment={TARGET_RUNTIME_ENV: '/arbitrary'}, operation=self.command)

    def write_support(self):
        for name in ['launch.py', 'preflight.py']:
            (self.workspace / name).write_text(client_harness_support_files()[name])

    def preflight(self, environment, *args):
        completed = subprocess.run([sys.executable, str(self.workspace / 'preflight.py'), *args],
            cwd=self.workspace, env={'PATH': '', **environment}, text=True, capture_output=True, timeout=10)
        self.assertEqual(0, completed.returncode, completed.stderr)
        return json.loads(completed.stdout.removeprefix('MODPORT_CLIENT_PREFLIGHT '))

    def test_generated_preflight_uses_runtime_default_and_respects_explicit_directory(self):
        self.write_support()
        runtime, environment = prepare_target_runtime(self.root, self.command, native=True)
        client = runtime / 'games' / 'client'
        client.mkdir(parents=True)
        (client / 'options.txt').write_text('isolated fixture options\n')
        self.assertEqual(('python3', './preflight.py'), preflight_command('preflight.py'))
        report = self.preflight(environment)
        self.assertEqual(str(client), report['game_directory']['path'])
        self.assertTrue(report['game_directory']['options_present'])
        explicit = self.workspace / 'declared-game-directory'
        report = self.preflight(environment, '--game-directory', str(explicit))
        self.assertEqual(str(explicit), report['game_directory']['path'])
        fallback = self.preflight({})
        self.assertEqual('.modport/run-client', fallback['game_directory']['path'])
        self.assertFalse((self.workspace / '.modport/run-client').exists())

    def test_current_author_prompt_preserves_sources_and_routes_runtime_to_host_environment(self):
        from modport.prompts import role_prompt_text
        prompt_text = role_prompt_text('coder')
        self.assertIn(TARGET_RUNTIME_ENV, prompt_text)
        self.assertIn('Reuse existing worlds by default', prompt_text)
        self.assertIn('MODPORT_GRADLE_LAUNCHER', prompt_text)
        self.assertIn('shared by prerequisite versions across migrations', prompt_text)
        self.assertIn('preserve observable behavior, public APIs, registrations, resources, persistence, networking, frozen IDs and assertions', prompt_text)
        self.assertIn('Host runs deterministic manifest alignment and generic NeoForge probes; sandbox execution only', prompt_text)
        self.assertNotIn('Keep game fixtures under .modport/run-client', prompt_text)
        self.assertFalse((self.root / 'artifacts/executions').exists())

    @unittest.skipIf(os.name == 'nt', 'Linux support fixture; native Windows execution is separate')
    def test_generated_launcher_consumes_runtime_environment_without_source_output(self):
        self.write_support()
        runtime, environment = prepare_target_runtime(self.root, self.command, native=True)
        tools = self.root / 'fixture-tools'
        tools.mkdir()
        display = tools / 'xdpyinfo'
        display.write_text('#!' + sys.executable + '\nraise SystemExit(0)\n')
        display.chmod(0o755)
        workload = "import os; from pathlib import Path; d=Path(os.environ['MODPORT_TARGET_RUNTIME_DIR'])/'games'/'client'; d.mkdir(parents=True); (d/'world.dat').write_text('new world')"
        completed = subprocess.run([sys.executable, str(self.workspace / 'launch.py'),
            '--timeout', '10', '--', sys.executable, '-c', workload], cwd=self.workspace,
            env={**environment, 'PATH': str(tools), 'DISPLAY': ':fixture'},
            text=True, capture_output=True, timeout=15)
        self.assertEqual(0, completed.returncode, completed.stderr)
        report = json.loads(next(line.removeprefix('MODPORT_CLIENT_PREFLIGHT ')
            for line in completed.stdout.splitlines() if line.startswith('MODPORT_CLIENT_PREFLIGHT ')))
        self.assertEqual(str(runtime / 'games' / 'client'), report['game_directory']['path'])
        self.assertEqual('new world', (runtime / 'games/client/world.dat').read_text())
        self.assertFalse((self.workspace / '.modport').exists())


# --- Source: test_memory_admission.py ---
import tempfile

import unittest

from pathlib import Path

from unittest.mock import patch

from modport.memory_admission import MemoryPolicy, MemorySnapshot, MIB, host_memory_snapshot

class HostMemoryProbeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.proc = self.root / "proc"
        (self.proc / "self").mkdir(parents=True)

    def meminfo(self, total_mib=16_384, available_mib=12_288):
        (self.proc / "meminfo").write_text(
            f"MemTotal: {total_mib * 1024} kB\nMemAvailable: {available_mib * 1024} kB\n"
            "SwapTotal: 999999999 kB\nSwapFree: 999999999 kB\n")

    def cgroup(self, membership="/parent/leaf", mount_root="/"):
        mount = self.root / "cgroup"
        mount.mkdir()
        (self.proc / "self" / "cgroup").write_text(f"0::{membership}\n")
        (self.proc / "self" / "mountinfo").write_text(
            f"36 25 0:32 {mount_root} {mount} rw - cgroup2 cgroup rw\n")
        return mount

    @staticmethod
    def values(path, *, current, maximum="max", high="max"):
        path.mkdir(parents=True, exist_ok=True)
        (path / "memory.current").write_text(str(current))
        (path / "memory.max").write_text(str(maximum))
        (path / "memory.high").write_text(str(high))

    def test_every_model_and_bootstrap_build_stage_has_a_reservation(self):
        from modport.workflow import AGENT_STAGES, SUPERVISOR_STAGE
        policy = MemoryPolicy()
        for stage in AGENT_STAGES | {SUPERVISOR_STAGE, "environment", "development_prepare",
                                     "independent_fixture_smoke", "target_fixture_smoke"}:
            with self.subTest(stage=stage):
                self.assertIsNotNone(policy.for_stage(stage))
        self.assertEqual(policy, policy.for_stage("environment"))
        self.assertEqual(policy, policy.for_stage("development_prepare"))
        self.assertEqual(policy, policy.for_stage("early_compile"))
        self.assertEqual(policy, policy.for_stage("independent_fixture_smoke"))
        self.assertEqual(policy, policy.for_stage("target_fixture_smoke"))
        self.assertIsNone(policy.for_stage("delivery"))

    def test_proc_meminfo_uses_available_ram_and_never_swap(self):
        self.meminfo(total_mib=4096, available_mib=1536)
        observed = host_memory_snapshot(proc_root=self.proc)
        self.assertEqual(observed.ceiling_bytes, 4096 * MIB)
        self.assertEqual(observed.available_bytes, 1536 * MIB)
        self.assertEqual(observed.source, "proc_meminfo")

    def test_nested_cgroup_ancestors_constrain_ceiling_and_headroom(self):
        self.meminfo()
        mount = self.cgroup()
        self.values(mount, current=0)
        self.values(mount / "parent", current=2 * 1024 * MIB, maximum=8 * 1024 * MIB)
        self.values(mount / "parent" / "leaf", current=1 * 1024 * MIB,
                    maximum=6 * 1024 * MIB, high=5 * 1024 * MIB)
        observed = host_memory_snapshot(proc_root=self.proc)
        self.assertEqual(observed.ceiling_bytes, 5 * 1024 * MIB)
        self.assertEqual(observed.available_bytes, 4 * 1024 * MIB)
        self.assertEqual(observed.source, "proc_meminfo+cgroup2")

    def test_mount_root_is_applied_to_membership(self):
        self.meminfo()
        mount = self.cgroup(membership="/parent/leaf", mount_root="/parent")
        self.values(mount, current=512 * MIB, maximum=4 * 1024 * MIB)
        self.values(mount / "leaf", current=256 * MIB, maximum=3 * 1024 * MIB)
        observed = host_memory_snapshot(proc_root=self.proc)
        self.assertEqual(observed.ceiling_bytes, 3 * 1024 * MIB)
        self.assertEqual(observed.available_bytes, 2816 * MIB)

    def test_unlimited_cgroup_root_leaves_proc_values_in_force(self):
        self.meminfo(total_mib=4096, available_mib=2048)
        mount = self.cgroup(membership="/")
        self.values(mount, current=3 * 1024 * MIB)
        observed = host_memory_snapshot(proc_root=self.proc)
        self.assertEqual(observed.ceiling_bytes, 4096 * MIB)
        self.assertEqual(observed.available_bytes, 2048 * MIB)
        self.assertEqual(observed.source, "proc_meminfo+cgroup2")

    def test_malformed_cgroup_limit_fails_closed(self):
        self.meminfo()
        mount = self.cgroup(membership="/")
        self.values(mount, current=0, maximum="invalid")
        observed = host_memory_snapshot(proc_root=self.proc)
        self.assertIsNone(observed.ceiling_bytes)
        self.assertIsNone(observed.available_bytes)
        self.assertEqual(observed.source, "cgroup2_metrics_malformed")

    def test_permission_error_reading_cgroup_limit_fails_closed(self):
        self.meminfo()
        mount = self.cgroup(membership="/")
        self.values(mount, current=0, maximum=4096 * MIB)
        denied = mount / "memory.max"
        original = Path.read_text

        def read_text(path, *args, **kwargs):
            if path == denied:
                raise PermissionError("denied")
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", read_text):
            observed = host_memory_snapshot(proc_root=self.proc)
        self.assertIsNone(observed.ceiling_bytes)
        self.assertIsNone(observed.available_bytes)
        self.assertEqual(observed.source, "cgroup2_metrics_malformed")

    def test_known_v2_membership_without_resolvable_mount_fails_closed(self):
        self.meminfo()
        (self.proc / "self" / "cgroup").write_text("0::/limited\n")
        (self.proc / "self" / "mountinfo").write_text("")
        observed = host_memory_snapshot(proc_root=self.proc)
        self.assertIsNone(observed.ceiling_bytes)
        self.assertEqual(observed.source, "cgroup2_mount_unresolved")

    def test_detected_v1_memory_controller_fails_closed_explicitly(self):
        self.meminfo()
        (self.proc / "self" / "cgroup").write_text("5:cpu,memory:/limited\n")
        observed = host_memory_snapshot(proc_root=self.proc)
        self.assertIsNone(observed.ceiling_bytes)
        self.assertEqual(observed.source, "cgroup1_memory_unsupported")

    def test_finite_cgroup_still_works_when_proc_meminfo_is_malformed(self):
        (self.proc / "meminfo").write_text("MemTotal: unknown kB\n")
        mount = self.cgroup(membership="/")
        self.values(mount, current=1024 * MIB, maximum=4096 * MIB)
        observed = host_memory_snapshot(proc_root=self.proc)
        self.assertEqual(observed.ceiling_bytes, 4096 * MIB)
        self.assertEqual(observed.available_bytes, 3072 * MIB)
        self.assertEqual(observed.source, "cgroup2")

class MemoryPolicyTests(unittest.TestCase):
    def test_defaults_reserve_two_gib_per_heavy_worker_and_half_gib_for_host(self):
        policy = MemoryPolicy()
        self.assertEqual(policy.heavy_slot_bytes, 2048 * MIB)
        self.assertEqual(policy.host_guard_bytes, 512 * MIB)

    def test_environment_policy_uses_decimal_mib_without_persisted_inputs(self):
        policy = MemoryPolicy.from_env({
            "MODPORT_CODER_MEMORY_MIB": "3072",
            "MODPORT_MEMORY_RESERVE_MIB": "0",
        })
        self.assertEqual(policy.heavy_slot_bytes, 3072 * MIB)
        self.assertEqual(policy.host_guard_bytes, 0)

    def test_environment_policy_rejects_unsafe_or_zero_slot_values(self):
        for environment in (
            {"MODPORT_CODER_MEMORY_MIB": "0"},
            {"MODPORT_CODER_MEMORY_MIB": "-1"},
            {"MODPORT_CODER_MEMORY_MIB": "1.5"},
            {"MODPORT_MEMORY_RESERVE_MIB": " 1"},
        ):
            with self.subTest(environment=environment):
                with self.assertRaises(ValueError):
                    MemoryPolicy.from_env(environment)

    def test_active_reservations_reduce_total_and_available_capacity(self):
        policy = MemoryPolicy()
        snapshot = MemorySnapshot(10 * 1024 * MIB, 12 * 1024 * MIB, "fixture")
        decision = policy.decide(snapshot, hard_cap=5, active=2)
        self.assertEqual(decision.ceiling_capacity, 5)
        self.assertEqual(decision.available_capacity, 4)
        # Live availability already reflects active workers, so only the
        # static ceiling is reduced by their reservations.
        self.assertEqual(decision.starts, 3)
        self.assertEqual(decision.reason, "admitted")

    def test_hard_cap_remains_an_upper_bound(self):
        policy = MemoryPolicy(heavy_slot_bytes=MIB, host_guard_bytes=0)
        decision = policy.decide(
            MemorySnapshot(100 * MIB, 100 * MIB, "fixture"), hard_cap=3, active=2)
        self.assertEqual(decision.starts, 1)

    def test_unknown_metrics_fail_closed(self):
        decision = MemoryPolicy().decide(
            MemorySnapshot(None, None, "unavailable"), hard_cap=3, active=0)
        self.assertEqual(decision.starts, 0)
        self.assertEqual(decision.reason, "memory_metrics_unavailable")

    def test_live_availability_is_not_reduced_twice_by_active_reservations(self):
        policy = MemoryPolicy()
        snapshot = MemorySnapshot(5 * 1024 * MIB, 16 * 1024 * MIB, "fixture")
        decision = policy.decide(snapshot, hard_cap=8, active=2)
        self.assertEqual(decision.available_capacity, 2)
        self.assertEqual(decision.starts, 2)
        low = policy.decide(MemorySnapshot(2 * 1024 * MIB, 16 * 1024 * MIB, "fixture"),
                            hard_cap=8, active=2)
        self.assertEqual(low.starts, 0)
        self.assertEqual(low.reason, "memory_pressure")



if __name__ == '__main__':
    unittest.main()
