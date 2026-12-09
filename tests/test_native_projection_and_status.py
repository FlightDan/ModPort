"""Native read-only snapshot projection, status indexing, and supervision context tests."""
# --- Source: test_status_readonly.py ---
from copy import deepcopy

from hashlib import sha256

from pathlib import Path

import tempfile

import unittest

from unittest.mock import patch

from modport import MigrationOperations, MigrationRequest

from modport.evidence import atomic_json, read_json

from modport.sdk_compat import SDKCompatibilityError, sdk_state_db_path

from tests.support.stage_fakes import registry

class ReadOnlyStatusTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "run"
        self.operations = MigrationOperations(handlers=registry(), isolation_mode="thread")
        request = MigrationRequest("example", "https://example.invalid/mod.git", "1.20.1", "26.1.2",
                                   source_revision="a" * 40)
        self.run = self.operations.submit(request, run_dir=self.root, run_id="status-test")

    def files(self):
        # SQLite read-only connections may create SHM and empty WAL coordination
        # files. They must not change persisted database/evidence/audit contents.
        return {str(path.relative_to(self.root)): (sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
                for path in self.root.rglob("*") if path.is_file()
                and not path.name.endswith("-shm")
                and not (path.name.endswith("-wal") and path.stat().st_size == 0)}

    def test_changed_deployment_reads_running_state_without_writers_or_audit(self):
        before = self.files()
        changed = MigrationOperations(handlers=registry(fail_stage="source"), isolation_mode="thread")
        with patch("modport.operations.open_modport_workflow_engine", side_effect=AssertionError("live writer")), \
                patch("modport.operations.compile_migration_workflow", side_effect=AssertionError("new rules")), \
                patch.object(changed, "_audit_action", side_effect=AssertionError("audit write")):
            result = changed.status(self.root, self.run.run_id)
        self.assertEqual(result.status, "running")
        self.assertEqual(result.snapshot["run_id"], self.run.run_id)
        self.assertEqual(result.snapshot["state"], self.run.snapshot["state"])
        self.assertEqual(result.snapshot["status_summary"]["source"],
                         "dispatcher-sdk public summary and work-availability APIs")
        self.assertNotIn("tasks", result.snapshot)
        self.assertEqual(before, self.files())

    def test_status_reads_committed_state_while_runtime_is_open(self):
        from modport.sdk_workflows import open_modport_workflow_engine

        eng = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            eng.store.register_or_invalidate_ticket(
                run_id=self.run.run_id,
                ticket_id="root/source",
                scope_path="root",
                role="source",
                instance_key=None,
                kind="role",
                reworkable=False,
                owner_loop_key=None,
                input_digest="dig-1",
                input_lineage=[],
                payload={"args": [], "kwargs": {}},
            )
            result = self.operations.status(self.root, self.run.run_id)
            self.assertGreaterEqual(result.snapshot["status_summary"]["revision"], 0)
            self.assertGreater(result.snapshot["status_summary"]["task_count"], 0)
            self.assertNotIn("tasks", result.snapshot)
            self.assertIn("source", result.snapshot["status_summary"]["current_wait"]["planned_task_ids"])
        finally:
            eng.close()

    def test_modified_header_is_rejected_without_source_writes(self):
        header = read_json(self.root / "run.json")
        header["request"]["budget"]["max_rework_rounds"] += 1
        atomic_json(self.root / "run.json", header)
        before = self.files()
        with self.assertRaisesRegex(ValueError, "authoritative SDK Run disagrees"):
            self.operations.status(self.root, self.run.run_id, detail=True)
        self.assertEqual(before, self.files())

    def test_definition_mismatch_is_rejected(self):
        state = deepcopy(self.run.snapshot)
        state["definition"] = {"changed": True}
        with patch("modport.operations.read_run_snapshot_readonly", return_value=state):
            with self.assertRaisesRegex(ValueError, "authoritative SDK Run disagrees"):
                self.operations.status(self.root, self.run.run_id, detail=True)

    def test_detailed_status_reads_single_db_without_mutations(self):
        before = self.files()
        observed = self.operations.status(self.root, self.run.run_id, detail=True)
        self.assertEqual(observed.snapshot["tasks"], self.run.snapshot["tasks"])
        self.assertEqual(before, self.files())
        db_path = sdk_state_db_path(self.root)
        db_path.rename(self.root / "absent-state.sqlite3")
        with self.assertRaisesRegex(ValueError, "Run storage is incomplete"):
            self.operations.status(self.root, self.run.run_id, detail=True)

    def test_missing_initial_evidence_is_rejected(self):
        header = read_json(self.root / "run.json")
        evidence = self.root / header["initial_refs"]["acceptance_rubric"]["path"]
        evidence.unlink()
        with self.assertRaises(ValueError):
            self.operations.status(self.root, self.run.run_id)

    def test_unrecognized_storage_is_rejected_before_sdk_constructor(self):
        import sqlite3
        db_path = sdk_state_db_path(self.root)
        original = db_path.read_bytes()
        try:
            db_path.unlink()
            connection = sqlite3.connect(db_path)
            connection.execute("CREATE TABLE unrelated (value TEXT)")
            connection.close()
            before = self.files()
            with patch("modport.operations.open_modport_workflow_engine", side_effect=AssertionError("unchecked store")):
                with self.assertRaises(SDKCompatibilityError):
                    self.operations.status(self.root, self.run.run_id)
            self.assertEqual(before, self.files())
        finally:
            db_path.write_bytes(original)

    def test_missing_frozen_sdk_identity_is_rejected(self):
        header = read_json(self.root / "run.json")
        del header["sdk_identity"]
        atomic_json(self.root / "run.json", header)
        with self.assertRaisesRegex(ValueError, "supported SDK identity"):
            self.operations.status(self.root, self.run.run_id)


# --- Source: test_run_index.py ---
import unittest

from modport.native_projection import (
    canonical_task_id,
    inspect_work_availability_readonly,
    make_execution_id,
)
from modport.sdk_workflows import open_modport_workflow_engine


class RunIndexTests(unittest.TestCase):
    def test_canonical_task_and_execution_ids_isolate_units_without_slashes(self):
        self.assertEqual(canonical_task_id('coder', 'HB26-10'), 'coder.HB26-10')
        self.assertEqual(canonical_task_id('goal_prepare', 'A'), 'goal_prepare.A')
        self.assertEqual(canonical_task_id('development_integrate'), 'development_integrate')
        self.assertEqual(canonical_task_id('code_review'), 'code_review')
        self.assertEqual(make_execution_id('run-1', 'coder.HB26-10', 2), 'run-1:coder.HB26-10:2')

    def test_work_availability_prioritizes_active_and_rework_queued_before_sample_limit(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / 'run'
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.create_or_get_run('r-idx', 'modport_migration_workflow', {'run_id': 'r-idx'})
                for idx in range(10):
                    tid = f'root/coder[u{idx}]'
                    eng.store.register_or_invalidate_ticket(
                        run_id='r-idx', ticket_id=tid, scope_path='root', role='coder',
                        instance_key=f'u{idx}', kind='role', reworkable=True, owner_loop_key=None,
                        input_digest=tid, input_lineage=[], payload={'args': [], 'kwargs': {}},
                    )
                eng.store.claim_ticket_for_execution('r-idx', 'root/coder[u9]', 1)
            finally:
                eng.close()
            avail = inspect_work_availability_readonly(root, 'r-idx', sample_limit=3)
            self.assertEqual(1, avail.active_leases)
            self.assertEqual(9, avail.queued_ready)
            self.assertTrue(avail.summaries_truncated)
            self.assertEqual('coder.u9', avail.summaries[0].task_id)


# --- Source: test_supervision_context.py ---
from types import SimpleNamespace

import unittest

from modport.supervision_context import artifact_navigation, causal_context, incident_navigation

class SupervisionContextTests(unittest.TestCase):
    def test_explicit_current_rework_bindings_precede_unrelated_failed_history(self):
        upstream = {str(n): {'command_id': f'historical-{n}', 'status': 'failed'}
                    for n in range(40)}
        upstream['selected-author'] = {'command_id': 'current-author', 'status': 'completed'}
        upstream['reviewer'] = {'command_id': 'current-reviewer', 'status': 'failed'}
        command = SimpleNamespace(run_id='current', task_id='planner', stage_id='rework_plan',
            command_id='current-plan', options={}, upstream_results=upstream,
            payload={'rework_plan_request': {'reviewer_execution_id': 'current-reviewer',
                     'author_failure': {'command_id': 'current-author'}}})
        packet, actual = causal_context(command)
        self.assertEqual({'current-reviewer', 'current-author'},
                         {row['command_id'] for row in packet['upstream_results'][:2]})
        self.assertEqual(upstream, actual)

    def test_target_and_retained_author_evidence_survive_long_upstream_history(self):
        upstream = {str(index): {'command_id': f'old-{index}', 'status': 'completed'}
                    for index in range(40)}
        ref = {'path': 'artifacts/executions/author/independent-test-diagnostics/index.json'}
        upstream['author'] = {'command_id': 'author', 'status': 'failed',
                              'outputs': {'artifact_refs': {'independent_test_diagnostics': ref}}}
        upstream['review'] = {'command_id': 'review', 'status': 'failed'}
        command = SimpleNamespace(run_id='current', task_id='review', stage_id='test_review',
                                  command_id='review', options={'workspace': 'workspaces/review'},
                                  upstream_results=upstream)

        packet, actual = causal_context(command)

        self.assertEqual(['review', 'author'],
                         [row['command_id'] for row in packet['upstream_results'][:2]])
        self.assertEqual([ref], packet['evidence_refs'])
        self.assertEqual(8, len(packet['upstream_results']))
        self.assertEqual(34, packet['omitted_upstream_count'])
        self.assertEqual(upstream, actual)

    def test_navigation_selects_actual_target_error_not_alphabetical_history(self):
        refs = {f'old-{n}': {'path': f'artifacts/old-{n}',
                'metadata': {'execution_id': f'old:{n}'}} for n in range(1000)}
        error = {'path': 'artifacts/current/raw-error.txt',
                 'metadata': {'execution_id': 'current'}}
        refs['agent_execution_log'] = error
        refs['behavior_requirements'] = {'path': 'artifacts/requirements.json'}
        selected = artifact_navigation(refs, 'current')
        self.assertEqual({'agent_execution_log': error,
                          'behavior_requirements': refs['behavior_requirements']}, selected)
        self.assertEqual(1002, len(refs))

    def test_incident_projection_preserves_errors_authority_and_archive_references(self):
        refs = {f'old-{n}': {'path': f'artifacts/old-{n}',
                'metadata': {'execution_id': f'old:{n}'}} for n in range(1000)}
        raw_error = {'path': 'artifacts/executions/current/raw-error.txt',
                     'metadata': {'execution_id': 'current', 'original_execution_id': 'source'}}
        refs['agent_execution_log'] = raw_error
        full_attempt = {'path': 'artifacts/watchdog/diagnosis/target-attempt.json'}
        detail = 'SDK authentication denied\n' + 'raw error detail ' * 400
        request = {'target_execution_id': 'current', 'known_task_ids': ['author', 'diagnosis'],
            'target_input': {'artifact_refs': refs, 'full_attempt_ref': full_attempt},
            'target_result': {'command_id': 'current', 'error_code': 'authentication_error',
                'detail': detail, 'outputs': {'artifact_refs': refs,
                    'native_goal': {'status': 'failed', 'detail': 'goal failed', 'history': refs},
                    'inherited_history': refs}},
            'causal_context': {'upstream_results': [
                {'command_id': 'current', 'artifact_refs': refs} for _ in range(32)]}}

        compact = incident_navigation(request)

        self.assertEqual(['author', 'diagnosis'], compact['known_task_ids'])
        self.assertEqual(full_attempt, compact['target_input']['full_attempt_ref'])
        self.assertEqual({'agent_execution_log': raw_error}, compact['target_input']['artifact_refs'])
        self.assertEqual(1000, compact['target_input']['omitted_artifact_ref_count'])
        result = compact['target_result']
        self.assertEqual('authentication_error', result['error_code'])
        self.assertEqual(detail, result['detail'])
        self.assertEqual({'agent_execution_log': raw_error}, result['outputs']['artifact_refs'])
        self.assertEqual({'status': 'failed', 'detail': 'goal failed'}, result['outputs']['native_goal'])
        self.assertNotIn('inherited_history', result['outputs'])
        self.assertEqual(8, len(compact['causal_context']['upstream_results']))
        self.assertEqual(24, compact['causal_context']['omitted_upstream_count'])
        self.assertEqual(compact, incident_navigation(compact))
        self.assertEqual(1001, len(request['target_input']['artifact_refs']))
        self.assertIn('inherited_history', request['target_result']['outputs'])

if __name__ == '__main__':
    unittest.main()
