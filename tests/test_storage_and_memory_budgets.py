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

    def test_settlement_preserves_run_limit_during_complete_sample(self):
        with (self.root / "large.bin").open("wb") as stream:
            stream.truncate(self.policy.run_soft_limit_bytes)
        with self.enough_space():
            storage.check_storage_budget(self.root, policy=self.policy, phase="recover",
                settlement=True, record=False)
            with self.assertRaises(storage.StorageBudgetError) as raised:
                storage.check_storage_budget(self.root, policy=self.policy, phase="recover",
                    pending_bytes=1, settlement=True, record=False)
        self.assertEqual(raised.exception.report["violations"], ["run"])

    def test_tick_does_not_scan_run_but_full_phase_does(self):
        artifact = self.root / "artifacts" / "large.bin"
        artifact.parent.mkdir()
        with artifact.open("wb") as stream:
            stream.truncate(self.policy.run_soft_limit_bytes + 1)
        with self.enough_space():
            quick = storage.check_storage_budget(
                self.root, policy=self.policy, phase="tick", record=False)
            self.assertFalse(quick["full_scan"])
            self.assertIsNone(quick["run_bytes"])
            with self.assertRaises(storage.StorageBudgetError) as raised:
                storage.check_storage_budget(
                    self.root, policy=self.policy, phase="submit", record=False)
        self.assertEqual(raised.exception.report["violations"], ["run"])

    def test_qualified_maintenance_phase_gets_complete_sample(self):
        with self.enough_space():
            report = storage.check_storage_budget(
                self.root, policy=self.policy, phase="audit-maintenance:preflight",
                record=False)
        self.assertTrue(report["full_scan"])

    def test_only_leading_entrypoint_selects_full_scan(self):
        for phase in (
            "submit", "submit-final", "continue-final", "recover-reopen",
            "execute", "maintenance", "audit-maintenance:preflight",
        ):
            with self.subTest(phase=phase):
                self.assertTrue(storage._full_scan(phase))
        for phase in (
            "kernel-handler:test_execute:effect-result",
            "kernel-handler:test_execute:execution-result",
            "kernel-recovery:test_execute:effect-result",
            "tick",
        ):
            with self.subTest(phase=phase):
                self.assertFalse(storage._full_scan(phase))

    def test_complete_sample_ignores_only_entries_that_disappear_before_stat(self):
        present = SimpleNamespace(
            name="present.bin",
            path=str(self.root / "artifacts" / "present.bin"),
            stat=lambda **_: SimpleNamespace(st_mode=stat.S_IFREG, st_size=19),
        )
        vanished = SimpleNamespace(name=".modport-gone",
            path=str(self.root / "artifacts" / ".modport-gone"))
        vanished.stat = lambda **_: (_ for _ in ()).throw(FileNotFoundError("gone"))
        entries = MagicMock()
        entries.__iter__.return_value = iter((vanished, present))
        entries.__exit__.return_value = False
        artifacts = SimpleNamespace(name="artifacts", path=str(self.root / "artifacts"),
            stat=lambda **_: SimpleNamespace(st_mode=stat.S_IFDIR, st_size=0))
        root_entries = MagicMock()
        root_entries.__iter__.return_value = iter((artifacts,))
        root_entries.__exit__.return_value = False
        with patch.object(storage.os, "scandir", side_effect=(root_entries, entries)):
            observed = storage.sample_storage_footprint(self.root)
        self.assertEqual(19, observed["total_bytes"])
        self.assertEqual(1, observed["files"])
        self.assertEqual(19, observed["categories"]["artifacts"])

    def test_complete_sample_still_fails_closed_on_permission_error(self):
        denied = SimpleNamespace(name="denied.bin", path=str(self.root / "denied.bin"))
        denied.stat = lambda **_: (_ for _ in ()).throw(PermissionError("denied"))
        entries = MagicMock()
        entries.__iter__.return_value = iter((denied,))
        entries.__exit__.return_value = False
        with patch.object(storage.os, "scandir", return_value=entries):
            with self.assertRaisesRegex(storage.StorageBudgetError, "PermissionError"):
                storage.sample_storage_footprint(self.root)

    def test_complete_sample_ignores_child_directory_removed_after_queueing(self):
        child = SimpleNamespace(
            name="retired",
            path=str(self.root / "retired"),
            stat=lambda **_: SimpleNamespace(st_mode=stat.S_IFDIR, st_size=0),
        )
        root_entries = MagicMock()
        root_entries.__iter__.return_value = iter((child,))
        root_entries.__exit__.return_value = False
        with patch.object(storage.os, "scandir",
                          side_effect=(root_entries, FileNotFoundError("retired"))):
            observed = storage.sample_storage_footprint(self.root)
        self.assertEqual(0, observed["total_bytes"])
        self.assertEqual(0, observed["files"])

    def test_complete_sample_fails_if_root_disappears_before_scandir(self):
        with patch.object(storage.os, "scandir",
                          side_effect=FileNotFoundError("root disappeared")):
            with self.assertRaisesRegex(storage.StorageBudgetError, "FileNotFoundError"):
                storage.sample_storage_footprint(self.root)

    def test_complete_sample_has_disjoint_categories(self):
        files = {
            ".modport/sdk/state.sqlite3": 11,
            "audit-blobs/a.gz": 13,
            "audit-report/report.json": 17,
            "artifacts/result.json": 19,
            "workspaces/one/file.bin": 23,
            "toolchains/cache.bin": 29,
            "other.bin": 31,
        }
        for relative, size in files.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as stream:
                stream.truncate(size)
        observed = storage.sample_storage_footprint(self.root)
        self.assertEqual(observed["total_bytes"], sum(files.values()))
        self.assertEqual(observed["files"], len(files))
        self.assertEqual(observed["categories"], {
            "sdk": 11,
            "audit_blobs": 13,
            "reports": 17,
            "artifacts": 19,
            "workspaces_toolchains": 52,
            "other": 31,
        })

    def test_record_is_single_bounded_json_and_unchanged_observation_is_not_rewritten(self):
        database = self.root / ".modport/sdk/state.sqlite3"
        database.parent.mkdir(parents=True, exist_ok=True)
        database.write_bytes(b"db")
        real_atomic = storage.atomic_json
        with self.enough_space(), patch.object(storage, "atomic_json", wraps=real_atomic) as write:
            first = storage.check_storage_budget(
                self.root, policy=self.policy, phase="tick")
            second = storage.check_storage_budget(
                self.root, policy=self.policy, phase="tick")
            self.assertEqual(first, second)
            self.assertEqual(write.call_count, 1)
            database.write_bytes(b"database grew")
            storage.check_storage_budget(self.root, policy=self.policy, phase="tick")
            self.assertEqual(write.call_count, 2)
        status = self.root / "artifacts/storage/status.json"
        self.assertTrue(status.is_file())
        self.assertLess(status.stat().st_size, 16 * 1024)
        self.assertEqual(list((self.root / "artifacts/storage").iterdir()), [status])

    def test_category_inheritance_preserves_nested_sdk_names_and_exact_diagnostic_exclusions(self):
        included = {
            ".modport/sdk/state.sqlite3-wal": 2,
            ".modport/sdk/state.sqlite3-journal": 3,
            "artifacts/kernel.sqlite3-journal/inside.bin": 5,
            "reports/nested/state.sqlite3": 7,
            "audit-logs/log.txt": 11,
            "artifacts/storage/retained.json": 13,
            "artifacts/storage/nested/status.json": 17,
            "artifacts/elsewhere/status.json": 19,
            "artifacts/elsewhere/.modport-retained": 23,
            "logs/agent/opencode-state/config/opencode/node_modules/zod/index.js": 29,
            ".modport-root": 31,
        }
        excluded = {
            "artifacts/storage/status.json": 37,
            "artifacts/storage/.modport-write": 41,
            "artifacts/storage/.modport-old/ignored.bin": 43,
        }
        for relative, size in {**included, **excluded}.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * size)
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "not-counted.bin").write_bytes(b"x" * 100)
        (self.root / "reports/external-directory").symlink_to(outside, target_is_directory=True)
        (self.root / "reports/external-file").symlink_to(outside / "not-counted.bin")
        observed = storage.sample_storage_footprint(self.root)
        self.assertEqual(sum(included.values()), observed["total_bytes"])
        self.assertEqual(len(included), observed["files"])
        self.assertEqual({"sdk": 5, "audit_blobs": 0, "reports": 18,
                          "artifacts": 77, "workspaces_toolchains": 0,
                          "other": 60}, observed["categories"])

    def test_repeated_same_phase_error_is_deduplicated(self):
        real_atomic = storage.atomic_json
        with self.enough_space(1), patch.object(storage, "atomic_json", wraps=real_atomic) as write:
            for _ in range(2):
                with self.assertRaises(storage.StorageBudgetError):
                    storage.check_storage_budget(
                        self.root, policy=self.policy, phase="recover")
        self.assertEqual(write.call_count, 1)

    def test_check_mutates_only_its_diagnostic(self):
        database = self.root / ".modport/sdk/state.sqlite3"
        database.parent.mkdir(parents=True, exist_ok=True)
        database.write_bytes(b"immutable source")
        before = (database.read_bytes(), database.stat().st_mtime_ns)
        with self.enough_space():
            storage.check_storage_budget(self.root, policy=self.policy, phase="tick")
        after = (database.read_bytes(), database.stat().st_mtime_ns)
        self.assertEqual(after, before)
        files = {path.relative_to(self.root).as_posix()
                 for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(files, {".modport/sdk/state.sqlite3", "artifacts/storage/status.json"})

    def test_missing_root_uses_nearest_existing_parent_without_creating_it(self):
        missing = self.root / "future" / "nested"
        with patch.object(storage.shutil, "disk_usage",
                          return_value=SimpleNamespace(free=100 * GIB)) as usage:
            report = storage.check_storage_budget(
                missing, policy=self.policy, phase="submit", record=True)
        self.assertEqual(report["run_bytes"], 0)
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


# --- Source: test_storage_inventory.py ---
import os

from pathlib import Path

import tempfile

import unittest

from unittest.mock import patch

from modport.storage_inventory import inventory_run_storage

class StorageInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.copy = 'artifacts/host-candidate-views/author-a-old'
        self.goal = 'artifacts/goal-checks/author-b-old'
        self.source = self.write(self.copy + '/workspace/source.java', b'valid source\n')
        self.write(self.goal + '/workspace/source.java', b'other source\n')
        self.write('reports/retained.json', b'retained evidence\n')
        self.write('runtime/target/execution-a/world/data.bin', b'world\n')
        self.facts = {group: {'execution_id': execution,
                             'cleanup_confirmed': True,
                             'source_reconstructable': True,
                             'evidence_preserved': True,
                             'downstream_accounted': True}
                      for group, execution in [(self.copy, 'execution-a'), (self.goal, 'execution-b')]}

    def write(self, relative, data):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def preview(self, **kwargs):
        options = {'settled_execution_ids': ['execution-a', 'execution-b'],
                   'active_execution_ids': [], 'protected_refs': [],
                   'derived_copies': self.facts}
        options.update(kwargs)
        return inventory_run_storage(self.root, **options)

    def test_complete_preview_is_read_only_and_separates_source_runtime_evidence(self):
        original = self.source.read_bytes()
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('no content reads')), \
             patch.object(Path, 'read_text', side_effect=AssertionError('no content reads')):
            report = self.preview(sdk_snapshot={'observation_id': 'host-observation'})
        self.assertTrue(report['complete'])
        self.assertEqual(2, report['copy_status_counts']['reclaimable'])
        self.assertIn('runtime', report['categories'])
        self.assertIn('evidence', report['categories'])
        self.assertIsNone(report['actually_reclaimed_bytes'])
        self.assertEqual(original, self.source.read_bytes())
        self.assertTrue((self.root / 'reports/retained.json').exists())
        self.assertEqual(sum(row['logical_bytes'] for row in report['categories'].values()),
                         report['logical_bytes'])
        if hasattr(self.source.stat(), 'st_blocks'):
            expected = sum((self.root / group / 'workspace/source.java').stat().st_blocks * 512
                           for group in [self.copy, self.goal])
            self.assertEqual(expected, report['estimated_reclaimable_bytes'])

    def test_unknown_or_live_consumption_protects_copies(self):
        report = inventory_run_storage(self.root)
        self.assertEqual(2, report['copy_status_counts']['protected'])
        self.assertEqual(0, report['estimated_reclaimable_bytes'])
        self.assertIn('protected_references_unknown', report['derived_copies'][0]['reasons'])
        self.assertEqual(2, self.preview(active_execution_ids=None)['copy_status_counts']['protected'])
        report = self.preview(protected_refs=[self.copy + '/workspace/source.java'],
                              active_execution_ids=['execution-b'])
        rows = {row['path']: row for row in report['derived_copies']}
        self.assertIn('referenced_or_protected', rows[self.copy]['reasons'])
        self.assertIn('execution_active', rows[self.goal]['reasons'])
        self.facts[self.copy]['downstream_accounted'] = False
        self.facts[self.goal].pop('evidence_preserved')
        report = self.preview()
        self.assertEqual(2, report['copy_status_counts']['protected'])

    def test_shared_hardlinks_are_counted_once_and_protected_alias_prevents_reclaim(self):
        goal_file = self.root / self.goal / 'workspace/source.java'
        goal_file.unlink()
        os.link(self.source, goal_file)
        report = self.preview(protected_refs=[self.goal])
        self.assertEqual(1, report['hardlink_aliases'])
        self.assertEqual(report['logical_bytes'] + self.source.stat().st_size,
                         report['namespace_logical_bytes'])
        self.assertEqual(0, report['estimated_reclaimable_bytes'])
        report = self.preview()
        if hasattr(self.source.stat(), 'st_blocks'):
            self.assertEqual(self.source.stat().st_blocks * 512,
                             report['estimated_reclaimable_bytes'])
        os.link(self.source, self.root / 'retained-source.java')
        self.assertEqual(0, self.preview()['estimated_reclaimable_bytes'])

    def test_unobserved_external_hardlink_does_not_claim_physical_reclamation(self):
        with tempfile.TemporaryDirectory(dir=self.root.parent) as outside:
            os.link(self.source, Path(outside) / 'outside-source.java')
            report = self.preview()
            row = next(row for row in report['derived_copies'] if row['path'] == self.copy)
            self.assertIn('external_or_unobserved_hardlinks', row['reasons'])
            self.assertEqual(0, row['estimated_reclaimable_bytes'])
            self.assertTrue((Path(outside) / 'outside-source.java').exists())

    def test_sparse_allocation_and_unsafe_entries_stay_explicit(self):
        sparse = self.root / self.copy / 'workspace/sparse.bin'
        with sparse.open('wb') as stream:
            stream.truncate(4 * 1024 * 1024)
        report = self.preview()
        if hasattr(sparse.stat(), 'st_blocks') and sparse.stat().st_blocks * 512 < sparse.stat().st_size:
            self.assertLess(report['allocated_bytes'], report['logical_bytes'])
        (self.root / 'linked-copy').symlink_to(self.root / self.copy, target_is_directory=True)
        report = self.preview()
        self.assertFalse(report['complete'])
        self.assertEqual(0, report['estimated_reclaimable_bytes'])
        self.assertEqual(2, report['copy_status_counts']['protected'])
        self.assertIn('symlink_or_special_file', [item['reason'] for item in report['diagnostics']])

    def test_noncopy_lifecycle_claim_cannot_make_evidence_reclaimable(self):
        with self.assertRaisesRegex(ValueError, 'recognized copy'):
            self.preview(derived_copies={'reports': self.facts[self.copy]})
        with self.assertRaisesRegex(ValueError, 'contained relative'):
            self.preview(protected_refs=['../elsewhere'])


# --- Source: test_storage_lifecycle.py ---
from pathlib import Path

import tempfile

import unittest

from unittest.mock import patch

from modport.evidence import atomic_json, digest, read_json

from modport.storage_lifecycle import (
    automatic_retention,
    record_settled_segment,
    retention_checkpoint,
    settled_segments,
)

class StorageLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / 'run'
        self.archive = self.base / 'archive'
        self.root.mkdir()
        device = patch('modport.artifact_retention._device',
            side_effect=lambda path: 1 if Path(path).resolve() == self.root.resolve() else 2)
        device.start()
        self.addCleanup(device.stop)

    def header(self, segment, previous=None):
        value = {'run_id': segment, 'run_dir': str(self.root),
                 'logical_run_id': 'logical'}
        if previous is not None:
            value['continuation'] = {'previous_run_id': previous}
        value['header_sha256'] = digest(value)
        return value

    def install_chain(self, *segments):
        headers = []
        for position, segment in enumerate(segments):
            header = self.header(segment, segments[position - 1] if position else None)
            headers.append(header)
            if position < len(segments) - 1:
                atomic_json(self.root / f'artifacts/continuations/{segment}/run.json', header)
        atomic_json(self.root / 'run.json', headers[-1])
        return headers

    @staticmethod
    def snapshot(header, revision=7, state='failed'):
        return {'run_id': header['run_id'], 'state': state, 'generation': 0,
                'revision': revision, 'input': header,
                'tasks': {'task': {'attempts': [{'state': 'succeeded'}]}}}

    def test_real_chain_records_frozen_settlements_and_keeps_three_hot(self):
        headers = self.install_chain('one', 'two', 'three', 'four')
        old = self.root / 'artifacts/continuations/one'
        (old / 'prepared.json').write_bytes(b'old prepared payload')
        (old / 'rework-sources.json').write_bytes(b'old source catalog')
        atomic_json(old / 'successor.json', {'next_run_id': 'two'})
        for header in headers:
            self.assertTrue(record_settled_segment(self.root, self.snapshot(header)))

        self.assertEqual({'one', 'two', 'three', 'four'}, set(settled_segments(self.root)))
        plan = retention_checkpoint(self.root, archive_root=self.archive, apply=False)
        self.assertEqual(['four', 'three', 'two'], plan['retained_segments'])
        self.assertEqual(2, len([row for row in plan['candidates']
                                if row['status'] == 'eligible']))

        report = retention_checkpoint(self.root, archive_root=self.archive)
        self.assertEqual([], report['errors'])
        self.assertFalse((old / 'prepared.json').exists())
        self.assertFalse((old / 'rework-sources.json').exists())
        self.assertTrue((old / 'run.json').is_file())
        self.assertTrue((old / 'successor.json').is_file())
        for segment in ('two', 'three'):
            self.assertTrue((self.root / f'artifacts/continuations/{segment}/run.json').is_file())
        self.assertEqual('four', read_json(self.root / 'run.json')['run_id'])
        self.assertFalse(any(self.root.glob('*.sqlite3')))

    def test_snapshot_must_equal_the_frozen_local_header(self):
        header = self.install_chain('current')[0]
        changed = dict(header)
        changed['logical_run_id'] = 'forged'
        changed.pop('header_sha256')
        changed['header_sha256'] = digest(changed)
        with self.assertRaisesRegex(ValueError, 'frozen local header'):
            record_settled_segment(self.root, self.snapshot(changed))
        self.assertFalse((self.root / 'artifacts/storage/settled-segments.json').exists())

    def test_unsettled_attempt_and_stale_observation_do_not_grant_authority(self):
        header = self.install_chain('current')[0]
        snapshot = self.snapshot(header, revision=9)
        self.assertTrue(record_settled_segment(self.root, snapshot))
        self.assertFalse(record_settled_segment(self.root,
            self.snapshot(header, revision=8)))
        running = self.snapshot(header, revision=10)
        running['tasks']['task']['attempts'][0]['state'] = 'running'
        self.assertFalse(record_settled_segment(self.root, running))
        record = read_json(self.root / 'artifacts/storage/settled-segments.json')
        self.assertEqual(9, record['segments']['current']['revision'])

        recovered = self.snapshot(header, revision=1, state='succeeded')
        recovered['generation'] = 1
        self.assertTrue(record_settled_segment(self.root, recovered))
        record = read_json(self.root / 'artifacts/storage/settled-segments.json')
        self.assertEqual('succeeded', record['segments']['current']['state'])

    def test_missing_historical_header_revokes_only_that_local_authority(self):
        headers = self.install_chain('one', 'two')
        for header in headers:
            self.assertTrue(record_settled_segment(self.root, self.snapshot(header)))
        (self.root / 'artifacts/continuations/one/run.json').unlink()
        self.assertEqual(['two'], settled_segments(self.root))

    def test_automatic_failure_is_diagnostic_and_does_not_open_sdk_storage(self):
        header = self.install_chain('current')[0]
        malformed = self.snapshot(header)
        malformed['input'] = {'run_id': 'current'}
        report = automatic_retention(self.root, malformed)
        self.assertEqual('maintenance_required', report['status'])
        self.assertIn('header is invalid', report['error'])
        self.assertEqual(report,
            read_json(self.root / 'artifacts/storage/retention-status.json'))
        self.assertFalse(any(self.root.glob('*.sqlite3')))

    def test_no_candidates_report_names_the_three_protected_segments(self):
        self.install_chain('one', 'two', 'three')
        report = retention_checkpoint(self.root, archive_root=self.archive)
        self.assertEqual('no_eligible_artifacts', report['status'])
        self.assertEqual(['three', 'two', 'one'], report['protected_segments'])

    def test_storage_metadata_symlink_never_redirects_registry_or_report(self):
        header = self.install_chain('current')[0]
        outside = self.base / 'outside'
        outside.mkdir()
        (self.root / 'artifacts').mkdir()
        (self.root / 'artifacts/storage').symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'unsafe'):
            record_settled_segment(self.root, self.snapshot(header))
        self.assertFalse((outside / 'settled-segments.json').exists())
        report = automatic_retention(self.root)
        self.assertEqual('maintenance_required', report['status'])
        self.assertIn('report_write_error', report)
        self.assertFalse((outside / 'retention-status.json').exists())

    def test_sdk_retention_prunes_closed_stores_and_settled_sidecars(self):
        from modport.sdk_workflows import open_modport_workflow_engine
        from modport.storage_lifecycle import sdk_retention

        header = self.install_chain('run-ret-1')[0]
        engine = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            engine.store.create_or_get_run(
                header['run_id'],
                'modport_migration_workflow',
                {'run_id': header['run_id']},
            )
            for idx in range(5):
                engine.store.register_or_invalidate_ticket(
                    run_id=header['run_id'],
                    ticket_id=f'root/stage_{idx}',
                    scope_path='root',
                    role=f'stage_{idx}',
                    instance_key=None,
                    kind='stage',
                    reworkable=False,
                    owner_loop_key=None,
                    input_digest=f'd-{idx}',
                    input_lineage=[],
                    payload={},
                )
        finally:
            engine.close()
        report = sdk_retention(self.root, apply=True)
        self.assertEqual([], report['errors'])
        self.assertEqual('applied', report['status'])
        self.assertIn('run-ret-1', report['plans'])
        self.assertIn('sidecars', report)


# --- Source: test_storage_maintenance.py ---
import importlib.util

import json

import os

import sqlite3

from pathlib import Path

import tempfile

from types import SimpleNamespace

import unittest

from unittest.mock import patch

from modport import storage_maintenance as module

from modport.sdk_compat import sdk_state_db_path

from modport.sdk_workflows import open_modport_workflow_engine

def fact(status='confirmed'):
    return SimpleNamespace(status=status, details={})

class StorageMaintenanceReviewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.loader = module.ReclamationLifecycle.__new__(module.ReclamationLifecycle)
        self.loader.root = self.root
        self.loader.protected = set()
        self.loader.live_protected = set()
        self.loader.storage_observations = {}
        self.addCleanup(self.loader.close)
        self.loader.cleanup = {}
        self.loader.cleanup_confirmations = {}
        self.loader.cleanup_diagnostics = {}
        self.loader.availability_diagnostics = {}
        self.loader.header = {'run_id': 'run'}
        self.loader.revisions = {'run': 3}
        self.loader.writers_excluded = True

    def write(self, relative, content=b'x'):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def proof(self, fence=7):
        return SimpleNamespace(run_revision=3, truncated=False, executions=[SimpleNamespace(
            execution_id='author', kernel_attempt=2, fence=fence, execution_state='succeeded',
            task_state='succeeded', execution_authority_revoked=fact(), local_process_tree_reaped=fact(),
            cleanup=fact(), external_outcome=fact('not_applicable'), effects_truncated=False,
            receipts_truncated=False)])

    def attempt(self, *, state='succeeded'):
        return {'state': state, 'attempt': 2, 'fence': 7, 'kernel_snapshot': {
            'command': {'execution_id': 'author'}, 'state': state, 'attempt': 2, 'fence': 7}}

    def _seed_state_db(self, *, with_cleanup=False):
        eng = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            eng.store.create_or_get_run('run', 'modport_migration_workflow', {'run_id': 'run'})
            if with_cleanup:
                eng.store.record_trace(
                    'run',
                    'process_cleanup',
                    rev=1,
                    payload={'execution_id': 'author', 'attempt': 2, 'fence': 7, 'state': 'confirmed'},
                )
        finally:
            eng.close()
        self.loader._state_db = sdk_state_db_path(self.root)
        return self.loader._state_db

    def test_cleanup_requires_exact_sdk_attempt_and_fence(self):
        self._seed_state_db(with_cleanup=False)
        self.assertFalse(self.loader._cleanup_confirmed('author', 'run', self.attempt(state='cancelled')))
        self.loader.cleanup_confirmations.clear()
        self._seed_state_db(with_cleanup=True)
        self.assertTrue(self.loader._cleanup_confirmed('author', 'run', self.attempt(state='cancelled')))
        self.assertEqual((2, 1), self.loader.cleanup['author'])

    def test_phase_publication_does_not_ignore_unknown_possible_writers(self):
        build = self.attempt()
        build['command'] = {'handler_id': 'modport.target_build'}
        unknown = self.attempt()
        unknown['command'] = {'handler_id': 'modport.agent_rework'}
        self.loader.attempts = {'build': ('run', build, {}),
                                'unknown': ('run', unknown, {})}
        with patch.object(self.loader, '_cleanup_confirmed',
                          side_effect=lambda execution, *args, **kwargs: execution == 'build'):
            sources = self.loader.phase_sources()
        source = sources['toolchains/target-gradle-cache']
        self.assertEqual(['build', 'unknown'], source['writers'])
        self.assertFalse(source['cleanup_confirmed'])
        self.assertTrue(source['writer_scan_complete'])

    def test_new_phase_seed_skips_unconfirmed_sources_without_blocking_business(self):
        self.write('worktree/gradle/wrapper/gradle-wrapper.properties',
            b'distributionUrl=https://services.gradle.org/distributions/gradle-9.2.1-bin.zip\n')
        self.write('toolchains/target-gradle-cache/caches/modules-2/uncertain', b'keep')
        with patch('modport.phase_toolchain_cache.publish_phase_jdk_seed') as java_publish, \
                patch('modport.phase_dependency_cache.publish_phase_dependency_seed') as dependency_publish:
            reports = module.publish_reusable_phase_caches(self.root,
                lifecycle_loader=lambda: {'writers_excluded': True}, maintenance=object())
        self.assertEqual('optional_cache_miss', reports['java']['status'])
        self.assertEqual('optional_cache_miss', reports['dependencies']['status'])
        java_publish.assert_not_called()
        dependency_publish.assert_not_called()
        self.assertEqual(b'keep', (self.root /
            'toolchains/target-gradle-cache/caches/modules-2/uncertain').read_bytes())

    def test_early_compile_fallback_protects_default_gradle_cache(self):
        attempt = self.attempt()
        attempt['command'] = {'handler_id': 'modport.early_compile'}
        self.loader.attempts = {'early': ('run', attempt, {})}
        with patch.object(self.loader, '_cleanup_confirmed', return_value=False):
            sources = self.loader.phase_sources()
        self.assertEqual(['early'], sources['toolchains/gradle-cache']['writers'])
        self.assertFalse(sources['toolchains/gradle-cache']['cleanup_confirmed'])

    def test_unknown_availability_never_claims_excluded_writers(self):
        values = {key: 0 for key in ('active_leases', 'expired_leases', 'pending_commands',
            'pending_result_sync', 'pending_result_delivery', 'recovery_required', 'unknown_effects',
            'missing_executions')}
        observation = SimpleNamespace(run_revision=3, complete=True, kernel_event_sequence=12, **values)
        observation.pending_result_sync = None
        with patch.object(module, 'read_run_availability', return_value=observation):
            with self.assertRaisesRegex(ValueError, 'active or unknown'):
                self.loader._availability('run', 3)

    def test_local_cache_proof_preserves_unknown_external_outcome_without_weakening_copies(self):
        self._seed_state_db(with_cleanup=True)
        att = self.attempt(state='cancelled')
        self.assertTrue(self.loader._cleanup_confirmed('author', 'run', att, local_cache=False))
        self.assertTrue(self.loader.cleanup_confirmations[('author', True)])
        self.assertEqual('not_applicable', self.loader.cleanup_diagnostics['author']['external_outcome']['status'])

    def test_local_cache_still_requires_exact_cleanup_and_complete_evidence(self):
        self._seed_state_db(with_cleanup=False)
        for bad_state in ('running', 'leased', 'queued', 'recovery_required'):
            with self.subTest(state=bad_state):
                self.loader.cleanup_confirmations.clear()
                self.loader.cleanup.clear()
                att = self.attempt(state=bad_state)
                self.assertFalse(self.loader._cleanup_confirmed('author', 'run', att, local_cache=True))

    def test_retired_recovery_and_effect_uncertainty_do_not_mask_active_work(self):
        values = {key: 0 for key in ('active_leases', 'expired_leases', 'pending_commands',
            'pending_result_sync', 'pending_result_delivery', 'missing_executions')}
        observation = SimpleNamespace(run_revision=3, complete=True, kernel_event_sequence=12,
            recovery_required=1, unknown_effects=2, queued_ready=3, future_retries=4, **values)
        with patch.object(module, 'read_run_availability', return_value=observation):
            self.assertIs(observation, self.loader._availability('retired', 3))
            self.assertEqual(2, self.loader.availability_diagnostics['retired']['unknown_effects'])
            with self.assertRaisesRegex(ValueError, 'active or unknown'):
                self.loader._availability('run', 3)
            for field in values:
                with self.subTest(active_indicator=field):
                    setattr(observation, field, 1)
                    with self.assertRaisesRegex(ValueError, 'active or unknown'):
                        self.loader._availability('retired', 3)
                    setattr(observation, field, 0)

    def test_state_of_recoverable_execution_keeps_its_installation_protected(self):
        state = 'logs/author.opencode-state'
        self.write(state + '/config/nonce/opencode/node_modules/plugin.js')
        self._seed_state_db(with_cleanup=False)
        attempt = self.attempt(state='recovery_required')
        self.loader.attempts = {'author': ('run', attempt, {'outputs': {
            'artifact_refs': {'agent_execution_log': {'path': 'logs/author.log'}}}})}
        row = self.loader._opencode_states()[state]
        self.assertFalse(row['cleanup_confirmed'])
        self.assertEqual('unused_local_generated_package_code', row['cleanup_scope'])

    def test_same_size_changed_cache_is_preserved(self):
        group = 'artifacts/host-candidate-views/author-old'
        copied = self.write(group + '/workspace/.gradle/caches/cache.bin', b'old')
        original = self.write('workspaces/author/.gradle/caches/cache.bin', b'new')
        os.utime(copied, ns=(1000000000, 1000000000))
        os.utime(original, ns=(2000000000, 2000000000))
        self.write('artifacts/goal-checks/placeholder/workspace/src/Source.java', b'source')
        native = {'worktree': str(self.root / 'workspaces/author'), 'producer_stopped': True,
                  'cleanup_state': 'confirmed'}
        self.loader.attempts = {'author': ('run', self.attempt(), {'outputs': {'native_goal': native}})}
        with patch.object(self.loader, '_cleanup_confirmed', return_value=True):
            self.loader._copies()
        self.assertIn(copied.relative_to(self.root).as_posix(), self.loader.protected)

    def test_ambiguous_creator_prefix_is_protected(self):
        self.write('artifacts/host-candidate-views/author-extra-old/workspace/.gradle/cache.bin')
        self.write('workspaces/first/.gradle/cache.bin')
        self.write('workspaces/second/.gradle/cache.bin')
        self.loader.attempts = {
            execution: ('run', self.attempt(), {'outputs': {'native_goal': {'worktree': str(self.root / original)}}})
            for execution, original in [('author', 'workspaces/first'), ('author-extra', 'workspaces/second')]}
        self.assertEqual({}, self.loader._copies()['artifacts/host-candidate-views/author-extra-old'])

    def test_opencode_state_mapping_retains_identity_and_protects_continuations(self):
        state = 'artifacts/executions/author/session.opencode-state'
        self.write(state + '/cache/node_modules/package/file.js')
        self.loader.cleanup['author'] = (2, 7)
        self.loader.attempts = {'author': ('run', self.attempt(), {'outputs': {'native_goal': {
            'opencode_state_path': state}, 'dialogue': {'execution_log': str(self.root / state).replace('.opencode-state', '.jsonl')}}})}
        with patch.object(self.loader, '_cleanup_confirmed', return_value=True):
            row = self.loader._opencode_states()[state]
        self.assertTrue(row['cleanup_confirmed'])
        self.assertFalse(row['protected'])
        self.assertEqual({'execution_id': 'author', 'attempt': 2, 'fence': 7}, row['sdk_identity'])
        self.loader._protect_references({'options': {'session_continuation': {'xdg_root': state}}})
        with patch.object(self.loader, '_cleanup_confirmed', return_value=True):
            self.assertTrue(self.loader._opencode_states()[state]['protected'])

    def test_historical_formal_cache_evidence_is_protected_without_pinning_unrelated_state(self):
        state = 'logs/historical.opencode-state'
        package = state + '/config/nonce/opencode/node_modules/observed.js'
        self.write(package, b'formal historical evidence')
        self.loader._protect_formal_references({'outputs': {'artifact_refs': {'witness': {'path': package}}}})
        self.assertIn(package, self.loader.protected)
        self.loader.cleanup['author'] = (2, 7)
        self.loader.attempts = {'author': ('run', self.attempt(), {'outputs': {
            'artifact_refs': {'agent_execution_log': {'path': 'logs/historical.log'}}}})}
        with patch.object(self.loader, '_cleanup_confirmed', return_value=True):
            states = self.loader._opencode_states()
        self.assertIn(state, states)
        self.assertFalse(states[state]['protected'])
        self.assertTrue(states[state]['cleanup_confirmed'])

    def test_sqlite_wal_commit_changes_retained_public_data_version(self):
        database = self.root / 'authority.sqlite3'
        writer = sqlite3.connect(database)
        self.addCleanup(writer.close)
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('CREATE TABLE observations(value)')
        writer.commit()
        self.loader._observe_storage(database)
        self.loader._check_storage_observations()
        writer.execute('INSERT INTO observations VALUES (1)')
        writer.commit()
        with self.assertRaisesRegex(ValueError, 'storage changed'):
            self.loader._check_storage_observations()

    def test_real_readonly_adapter_uses_original_stores_with_closed_copy_codecs(self):
        eng = open_modport_workflow_engine(self.root, enable_dbos=False)
        try:
            eng.store.create_or_get_run('run', 'modport_migration_workflow', {'run_id': 'run'})
            eng.store.register_or_invalidate_ticket(
                run_id='run',
                ticket_id='root/source',
                scope_path='root',
                role='source',
                instance_key=None,
                kind='role',
                reworkable=False,
                owner_loop_key=None,
                input_digest='dig-1',
                input_lineage=[],
                payload={'args': [], 'kwargs': {}},
            )
        finally:
            eng.close()
        (self.root / 'run.json').write_text(json.dumps({'run_id': 'run', 'definition': {'workflow_version': 1}, 'initial_refs': {}}))
        state_db = sdk_state_db_path(self.root)
        before = state_db.stat().st_mtime_ns
        loader = module.ReclamationLifecycle(self.root, writers_excluded=True)
        self.addCleanup(loader.close)
        self.assertEqual(state_db, loader._state_db)
        self.assertEqual('queued', loader.attempts['run:source:1'][1]['state'])
        self.assertFalse(loader._cleanup_confirmed('run:source:1', 'run', loader.attempts['run:source:1'][1]))
        self.assertEqual(before, state_db.stat().st_mtime_ns)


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


# --- Source: test_derived_storage_reclamation.py ---
import json

import multiprocessing

import os

from pathlib import Path

import tempfile

import unittest

from unittest.mock import patch

from modport.derived_storage_reclamation import (
    apply_derived_reclamation, maintenance_ownership, preview_derived_reclamation)

from modport.storage_inventory import inventory_run_storage

def hold_producer(root, ready, finish):
    with maintenance_ownership(root):
        ready.set()
        finish.wait(10)

class DerivedStorageReclamationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.group = 'artifacts/host-candidate-views/author-old'
        self.workspace = self.group + '/workspace/'
        self.runtime = self.write(self.workspace + '.modport/target-sessions/old/.gradle/caches/data.bin', b'x' * 16384)
        self.source = self.write(self.workspace + 'src/main/java/Product.java', b'product source')
        self.harness = self.write(self.workspace + '.modport/target-sessions/old/src/main/java/GameTest.java', b'test source')
        self.log = self.write(self.workspace + '.modport/target-sessions/old/logs/latest.log', b'raw failure')
        self.git = self.write(self.workspace + '.git/objects/original', b'original repository object')
        self.manifest = self.write(self.group + '/candidate-files.json', b'{"original": "host provenance"}\n')
        self.write('worktree/.modport/target-sessions/current/world/data.bin', b'current runtime')
        self.write('runtime/current/world/data.bin', b'live world')
        self.write('toolchains/shared-cache/cached.jar', b'reusable dependency')
        self.lifecycle = {'settled_execution_ids': ['author'], 'active_execution_ids': [],
            'protected_refs': [], 'reference_scan_complete': True, 'writers_excluded': True,
            'derived_copies': {self.group: {'execution_id': 'author', 'cleanup_confirmed': True,
                'downstream_accounted': True, 'evidence_preserved': True,
                'redundant_runtime_confirmed': True,
                'retained_original_refs': ['runtime/current/world/data.bin',
                                           'toolchains/shared-cache/cached.jar']}},
            'sdk_snapshot': {'source': 'public SDK', 'generation': 2}}

    def write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def preview(self):
        return preview_derived_reclamation(self.root, lifecycle_loader=lambda: self.lifecycle)

    def apply(self, preview):
        with maintenance_ownership(self.root, exclusive=True) as maintenance:
            return apply_derived_reclamation(self.root, preview, lifecycle_loader=lambda: self.lifecycle,
                                             maintenance=maintenance)

    def test_prunes_actual_generated_blocks_preserves_source_git_harness_and_evidence(self):
        retained = [self.source, self.harness, self.log, self.git, self.manifest]
        before = {path: path.read_bytes() for path in retained}
        expected = self.runtime.stat().st_blocks * 512
        preview = self.preview()
        self.assertEqual(expected, preview['estimated_reclaimable_bytes'])
        self.assertTrue(self.runtime.exists())
        report = self.apply(preview)
        self.assertEqual('completed', report['status'])
        self.assertEqual(expected, report['removed_allocated_bytes'])
        self.assertFalse(self.runtime.exists())
        for path, content in before.items():
            self.assertEqual(content, path.read_bytes())
        self.assertTrue((self.root / 'runtime/current/world/data.bin').exists())
        self.assertTrue((self.root / 'toolchains/shared-cache/cached.jar').exists())
        receipt = json.loads(Path(report['receipt_path']).read_text())
        self.assertEqual(expected, receipt['removed_allocated_bytes'])
        self.assertTrue(Path(receipt['entries'][0]['namespace_record']).is_file())
        self.assertTrue(Path(receipt['entries'][0]['removed_paths_record']).is_file())
        self.assertTrue(receipt['entries'][0]['removed_paths_complete'])
        self.assertIsNone(receipt['actually_reclaimed_bytes'])
        self.assertFalse(receipt['entries'][0]['original_capture_complete'])
        self.assertEqual(self.lifecycle['derived_copies'][self.group]['retained_original_refs'],
                         receipt['entries'][0]['retained_original_refs'])
        self.assertEqual([], self.preview()['candidates'])

    def test_unknown_cleanup_and_downstream_state_protect_payload(self):
        self.lifecycle['derived_copies'][self.group].pop('cleanup_confirmed')
        self.assertEqual([], self.preview()['candidates'])
        self.assertIn('cleanup_confirmed_not_proven', self.preview()['groups'][0]['reasons'])
        self.lifecycle['derived_copies'][self.group]['cleanup_confirmed'] = True
        self.lifecycle['reference_scan_complete'] = False
        self.assertEqual([], self.preview()['candidates'])

    def test_no_redundancy_or_retained_original_proof_keeps_snapshot(self):
        self.lifecycle['derived_copies'][self.group].pop('redundant_runtime_confirmed')
        self.assertEqual([], self.preview()['candidates'])
        self.lifecycle['derived_copies'][self.group]['redundant_runtime_confirmed'] = True
        self.lifecycle['derived_copies'][self.group]['retained_original_refs'] = ['missing/runtime']
        self.assertEqual([], self.preview()['candidates'])

    def test_late_reference_or_live_attempt_prevents_apply(self):
        preview = self.preview()
        self.lifecycle['protected_refs'] = [self.runtime.relative_to(self.root).as_posix()]
        report = self.apply(preview)
        self.assertEqual(0, report['removed_allocated_bytes'])
        self.assertEqual('protected_after_recheck', report['entries'][0]['status'])
        self.assertTrue(self.runtime.exists())
        self.lifecycle['protected_refs'] = []
        self.lifecycle['active_execution_ids'] = ['author']
        self.assertEqual([], self.preview()['candidates'])

    def test_whole_snapshot_reference_is_protected_and_referenced_source_does_not_block_other_runtime(self):
        self.lifecycle['protected_refs'] = [self.group + '/workspace']
        self.assertEqual([], self.preview()['candidates'])
        self.lifecycle['protected_refs'] = [self.source.relative_to(self.root).as_posix()]
        self.assertTrue(self.preview()['candidates'])

    def test_retained_original_reference_cannot_be_pruned_through_another_snapshot(self):
        other = 'artifacts/goal-checks/other'
        original = self.write(other + '/workspace/.modport/target-sessions/original/world/data.bin', b'original runtime')
        self.lifecycle['derived_copies'][other] = {**self.lifecycle['derived_copies'][self.group],
            'retained_original_refs': ['runtime/current/world/data.bin']}
        self.lifecycle['derived_copies'][self.group]['retained_original_refs'] = [original.relative_to(self.root).as_posix()]
        paths = [row['path'] for row in self.preview()['candidates']]
        self.assertTrue(paths)
        self.assertFalse(any(path.startswith(other + '/') for path in paths))

    def test_late_retained_original_reference_from_other_copy_blocks_apply(self):
        preview = self.preview()
        other = 'artifacts/goal-checks/other'
        self.write(other + '/workspace/src/Other.java', b'source')
        self.lifecycle['derived_copies'][other] = {**self.lifecycle['derived_copies'][self.group],
            'retained_original_refs': [self.runtime.relative_to(self.root).as_posix()]}
        report = self.apply(preview)
        self.assertEqual(0, report['removed_allocated_bytes'])
        self.assertTrue(self.runtime.exists())

    def test_shared_allocation_symlinks_and_wrong_scope_are_never_removed(self):
        os.link(self.runtime, self.root / 'required-runtime-evidence.bin')
        self.assertEqual([], self.preview()['candidates'])
        (self.root / 'required-runtime-evidence.bin').unlink()
        (self.runtime.parent / 'redirect').symlink_to(self.source)
        self.assertEqual([], self.preview()['candidates'])
        self.lifecycle['derived_copies'] = {'worktree': {'execution_id': 'author'}}
        with self.assertRaisesRegex(ValueError, 'recognized snapshot'):
            self.preview()

    def test_live_producer_process_excludes_maintenance_and_expired_lock_cannot_apply(self):
        context = multiprocessing.get_context('fork')
        ready, finish = context.Event(), context.Event()
        process = context.Process(target=hold_producer, args=(str(self.root), ready, finish))
        process.start()
        try:
            self.assertTrue(ready.wait(5))
            with self.assertRaises(BlockingIOError):
                with maintenance_ownership(self.root, exclusive=True):
                    self.fail('maintenance acquired while producer still owns scope')
        finally:
            finish.set()
            process.join(5)
            if process.is_alive():
                process.terminate(); process.join()
        self.assertEqual(0, process.exitcode)
        with maintenance_ownership(self.root, exclusive=True) as expired:
            pass
        with self.assertRaisesRegex(ValueError, 'live exclusive'):
            apply_derived_reclamation(self.root, self.preview(), lifecycle_loader=lambda: self.lifecycle,
                                      maintenance=expired)

    def test_namespace_change_between_checks_retains_payload_and_failure_receipt(self):
        from modport import derived_storage_reclamation as module
        preview = self.preview()
        original = module._scan
        calls = 0
        def changed(path, device):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.runtime.write_bytes(b'late writer bytes')
            return original(path, device)
        with patch.object(module, '_scan', side_effect=changed):
            report = self.apply(preview)
        self.assertEqual('partial_failure', report['status'])
        self.assertTrue(self.runtime.exists())
        self.assertEqual(0, report['removed_allocated_bytes'])
        self.assertIn('changed before detach', report['entries'][-1]['error'])

    def test_extensionless_resources_config_and_declarations_are_retained(self):
        retained = [self.write(self.workspace + '.modport/target-sessions/old/src/main/resources/template.snbt', b'resource'),
                    self.write(self.workspace + '.modport/target-sessions/old/config/server.snbt', b'configuration'),
                    self.write(self.workspace + '.modport/target-sessions/old/gradlew', b'project launcher'),
                    self.write(self.workspace + 'assets/raw.bin', b'authored asset'),
                    self.write(self.workspace + 'data/raw.bin', b'authored data'),
                    self.write(self.workspace + 'gradle/wrapper/gradle-wrapper.jar', b'authored wrapper'),
                    self.write(self.workspace + '.modport/target-sessions/old/world/region/preserved.mca', b'world evidence'),
                    self.write(self.workspace + '.modport/target-sessions/old/build/test-results/raw.bin', b'test evidence')]
        report = self.apply(self.preview())
        self.assertEqual('completed', report['status'])
        for path in retained:
            self.assertTrue(path.is_file(), path)
        self.assertFalse(self.runtime.exists())

    def test_partial_unlink_failure_preserves_quarantine_and_precise_removed_records(self):
        second = self.write(self.runtime.parent.relative_to(self.root).as_posix() + '/second.bin', b'other payload')
        preview = self.preview()
        original_unlink = os.unlink
        removed_blocks = self.runtime.stat().st_blocks * 512
        def fail_second(name, *args, **kwargs):
            if name == 'second.bin':
                raise PermissionError('injected unlink failure')
            return original_unlink(name, *args, **kwargs)
        with patch('modport.derived_storage_reclamation.os.unlink', side_effect=fail_second):
            report = self.apply(preview)
        self.assertEqual('partial_failure', report['status'])
        self.assertEqual(removed_blocks, report['removed_allocated_bytes'])
        self.assertIsNone(report['actually_reclaimed_bytes'])
        entry = report['entries'][-1]
        self.assertTrue((self.root / entry['quarantine']).exists())
        remaining = list((self.root / entry['quarantine']).rglob('second.bin'))
        self.assertEqual(1, len(remaining))
        removed = [json.loads(line) for line in Path(entry['removed_paths_record']).read_text().splitlines()]
        self.assertTrue(any(name.endswith('data.bin') for name in removed))
        self.assertFalse(any(name.endswith('second.bin') for name in removed))
        self.assertFalse(entry['removed_paths_complete'])

    def test_open_reader_does_not_create_physical_freed_space_claim(self):
        original = self.runtime.read_bytes()
        with self.runtime.open('rb') as reader:
            report = self.apply(self.preview())
            self.assertEqual(original, reader.read())
        self.assertGreater(report['removed_allocated_bytes'], 0)
        self.assertIsNone(report['actually_reclaimed_bytes'])
        self.assertIn('filesystem_free_delta_bytes', report)

    def test_apply_scans_each_payload_without_repeated_full_group_scans(self):
        from modport import derived_storage_reclamation as module
        # Retained declarations split generated files into separate candidates.
        for number in range(12):
            self.write(self.workspace + f'.modport/target-sessions/old/case-{number}/src/main/java/Case.java', b'source')
            self.write(self.workspace + f'.modport/target-sessions/old/case-{number}/run/data.bin', b'payload')
        preview = self.preview()
        original_scan = module._scan
        scanned = []
        def recording(path, device):
            scanned.append(path)
            return original_scan(path, device)
        with patch.object(module, '_scan', side_effect=recording):
            report = self.apply(preview)
        self.assertEqual('completed', report['status'])
        self.assertEqual(3 * len(preview['candidates']), len(scanned))
        self.assertNotIn(self.root / self.group / 'workspace', scanned)
        for entry in report['entries']:
            self.assertNotIn('removed_namespace', entry)
            self.assertNotIn('removed_paths', entry)

    def test_many_unrelated_references_are_filtered_once_per_group(self):
        from modport import derived_storage_reclamation as module
        self.lifecycle['protected_refs'] = [f'reports/unrelated-{number}.json' for number in range(2000)]
        for number in range(100):
            self.write(self.runtime.parent.relative_to(self.root).as_posix() + f'/cache-{number}.bin', b'cache')
        original_overlap = module._overlap
        with patch.object(module, '_overlap', wraps=original_overlap) as overlap:
            preview = self.preview()
        self.assertTrue(preview['candidates'])
        self.assertLessEqual(overlap.call_count, 2010)
        # Exact retained references still protect their own file and every parent.
        self.lifecycle['protected_refs'].append(self.runtime.relative_to(self.root).as_posix())
        protected_preview = self.preview()
        paths = [row['path'] for row in protected_preview['candidates']]
        self.assertFalse(any(original_overlap(path, self.runtime.relative_to(self.root).as_posix()) for path in paths))
        self.assertTrue(paths)

    def test_downloaded_assets_data_and_gradle_inside_generated_cache_can_be_removed(self):
        repeated = [self.write(self.workspace + '.gradle/caches/assets/objects/opaque', b'asset cache'),
                    self.write(self.workspace + '.gradle/caches/data/archive.bin', b'data cache'),
                    self.write(self.workspace + '.gradle/wrapper/dists/gradle/lib/cache.jar', b'distribution')]
        preview = self.preview()
        report = self.apply(preview)
        self.assertEqual('completed', report['status'])
        for path in repeated:
            self.assertFalse(path.exists(), path)
        self.assertTrue(self.source.exists())
        self.assertTrue(self.harness.exists())

    def test_inventory_exposes_generated_pruning_separately_from_whole_copy_reclamation(self):
        report = inventory_run_storage(self.root, lifecycle_loader=lambda: self.lifecycle)
        self.assertEqual(0, report['estimated_reclaimable_bytes'])
        self.assertGreater(report['generated_reclamation']['estimated_reclaimable_bytes'], 0)
        self.assertIsNone(report['actually_reclaimed_bytes'])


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

    def test_early_compile_worker_cannot_bypass_heavy_memory_admission(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        import time
        from modport import memory_leases

        command = SimpleNamespace(
            run_id="memory", task_id="early_compile", stage_id="early_compile",
            command_id="memory:early_compile:1", run_dir=str(self.proc.parent / "mem_run1"),
            options={"deadline_epoch": time.time() + 300},
        )
        handler = Mock()
        policy = MemoryPolicy()
        stage_policy = policy.for_stage(command.stage_id)
        self.assertIsNotNone(stage_policy)
        with patch.object(memory_leases, "memory_permit", side_effect=RuntimeError("heavy memory denied")) as admission:
            with self.assertRaisesRegex(RuntimeError, "heavy memory denied"):
                with memory_leases.memory_permit(command, policy=stage_policy):
                    handler(command)
        self.assertEqual(policy, admission.call_args.kwargs["policy"])
        handler.assert_not_called()

    def test_worker_reservation_matches_the_requested_business_stage(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        import time
        from modport import memory_leases

        policy = MemoryPolicy()
        for stage in ("migration_plan", "contract_verify"):
            with self.subTest(stage=stage):
                command = SimpleNamespace(
                    run_id="memory", task_id=stage, stage_id=stage,
                    command_id="memory:" + stage + ":1", run_dir=str(self.proc.parent / f"mem_{stage}"),
                    options={"deadline_epoch": time.time() + 300},
                )
                handler = Mock()
                stage_policy = policy.for_stage(stage)
                self.assertIsNotNone(stage_policy)
                with patch.object(memory_leases, "memory_permit", side_effect=RuntimeError("stage reservation checked")) as admission:
                    with self.assertRaisesRegex(RuntimeError, "stage reservation checked"):
                        with memory_leases.memory_permit(command, policy=stage_policy):
                            handler(command)
                self.assertEqual(policy.for_stage(stage), admission.call_args.kwargs["policy"])
                handler.assert_not_called()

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


# --- Source: test_memory_leases.py ---
import fcntl

import os

from pathlib import Path

import signal

import tempfile

import time

import unittest

from modport.memory_admission import MemoryPolicy, MemorySnapshot

from modport.memory_leases import MemoryLeaseError, memory_permit

class MemoryLeaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.directory = self.root / 'leases'
        self.policy = MemoryPolicy(heavy_slot_bytes=100, host_guard_bytes=0)
        self.snapshot = MemorySnapshot(available_bytes=100, ceiling_bytes=100,
                                       source='test')

    def operation(self, *, deadline=None):
        options = {} if deadline is None else {'deadline_epoch': deadline}
        return SimpleNamespace(
            run_id='run', task_id='task', stage_id='coder', command_id='command',
            run_dir=str(self.root), options=options,
        )

    @unittest.skipUnless(hasattr(os, 'fork'), 'requires POSIX flock process semantics')
    def test_crashed_lease_reserves_capacity_through_cleanup_grace(self):
        reader, writer = os.pipe()
        child = os.fork()
        if child == 0:
            os.close(reader)
            try:
                with memory_permit(self.operation(), probe=lambda: self.snapshot,
                        policy=self.policy, directory=self.directory,
                        wait_seconds=.01, stale_grace_seconds=.2):
                    os.write(writer, b'1')
                    os.kill(os.getpid(), signal.SIGKILL)
            finally:
                os._exit(2)

        os.close(writer)
        try:
            self.assertEqual(os.read(reader, 1), b'1')
            _, status = os.waitpid(child, 0)
            self.assertEqual(os.WTERMSIG(status), signal.SIGKILL)
            started = time.monotonic()
            with memory_permit(self.operation(), probe=lambda: self.snapshot,
                    policy=self.policy, directory=self.directory,
                    wait_seconds=.01, stale_grace_seconds=.2):
                elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, .15)
            self.assertEqual(list(self.directory.glob('*.lease')), [])
            self.assertEqual(list(self.directory.glob('*.stale-*')), [])
        finally:
            os.close(reader)
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                os.waitpid(child, 0)
            except ChildProcessError:
                pass

    def test_blocked_manager_lock_still_observes_operation_deadline(self):
        self.directory.mkdir(mode=0o700)
        manager_path = self.directory / 'manager.lock'
        manager = os.open(manager_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(manager, fcntl.LOCK_EX)
        started = time.monotonic()
        try:
            with self.assertRaisesRegex(MemoryLeaseError, 'deadline expired'):
                with memory_permit(self.operation(deadline=time.time() + .12),
                        probe=lambda: self.snapshot, policy=self.policy,
                        directory=self.directory, wait_seconds=.02):
                    self.fail('blocked manager must not admit')
        finally:
            fcntl.flock(manager, fcntl.LOCK_UN)
            os.close(manager)
        self.assertLess(time.monotonic() - started, .75)

    def test_blocked_manager_lock_observes_explicit_maximum_wait(self):
        self.directory.mkdir(mode=0o700)
        manager_path = self.directory / 'manager.lock'
        manager = os.open(manager_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(manager, fcntl.LOCK_EX)
        started = time.monotonic()
        try:
            with self.assertRaisesRegex(MemoryLeaseError, 'maximum wait expired'):
                with memory_permit(self.operation(), probe=lambda: self.snapshot,
                        policy=self.policy, directory=self.directory,
                        wait_seconds=.02, max_wait_seconds=.1):
                    self.fail('blocked manager must not admit')
        finally:
            fcntl.flock(manager, fcntl.LOCK_UN)
            os.close(manager)
        self.assertLess(time.monotonic() - started, .75)

    def test_zero_maximum_wait_allows_one_immediate_attempt(self):
        with memory_permit(self.operation(), probe=lambda: self.snapshot,
                policy=self.policy, directory=self.directory,
                wait_seconds=.02, max_wait_seconds=0):
            self.assertTrue(list(self.directory.glob('*.lease')))

    def test_malformed_unlocked_lease_fails_closed(self):
        self.directory.mkdir(mode=0o700)
        for suffix in ('.lease', '.stale-0'):
            with self.subTest(suffix=suffix):
                lease = self.directory / ('a' * 32 + suffix)
                lease.write_bytes(b'not-json')
                lease.chmod(0o600)

                with self.assertRaisesRegex(MemoryLeaseError, 'invalid memory reservation'):
                    with memory_permit(self.operation(), probe=lambda: self.snapshot,
                            policy=self.policy, directory=self.directory,
                            stale_grace_seconds=0):
                        self.fail('malformed lease must not be discarded or admitted')
                self.assertTrue(lease.exists())
                lease.unlink()


# --- Source: test_worker_memory_budget.py ---
from contextlib import contextmanager

from pathlib import Path

import tempfile

from types import SimpleNamespace

import unittest

from unittest.mock import patch

from modport.evidence import workspace_lock

from modport.execution_budget import (
    BudgetEnvelope, ClockCheckpoint, DeadlineConstraint,
    current_deadline_budget, current_sdk_context, execution_budget,
)

from modport.memory_admission import MemoryPolicy, MemorySnapshot

from modport.memory_leases import MemoryLeaseError, memory_permit

from modport import memory_leases

from modport.workflow import WORKFLOW_VERSION

class ControlledClock:
    def __init__(self):
        self.elapsed = 0.0

    def time(self):
        return 1_000_000.0 + self.elapsed

    def monotonic(self):
        return 10_000.0 + self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds

    def sample(self):
        return ClockCheckpoint(self.time(), self.monotonic(), "worker-memory-budget", "boot")

class WorkerBudgetContext:
    def __init__(self, operation, clock, *, sdk_seconds=1000, sdk_reserve=0):
        payload = operation.to_dict()
        cmd = SimpleNamespace(
            execution_id=operation.command_id, correlation_id=operation.run_id,
            handler_id="modport." + operation.stage_id, timeout_seconds=sdk_seconds,
            payload=payload, registry_revision="worker-memory-test",
        )
        cmd.to_dict = lambda: {
            "execution_id": cmd.execution_id,
            "correlation_id": cmd.correlation_id,
            "payload": payload,
            "registry_revision": cmd.registry_revision,
        }
        self.command = cmd
        self.clock = clock
        self.envelope = BudgetEnvelope((DeadlineConstraint(
            "worker", "execution", clock.time() + sdk_seconds, sdk_reserve),), clock.sample())
        self.active = True
        self.effects = SimpleNamespace(
            is_active=lambda: self.active,
            execute_once=lambda key, kind, request, effect: effect(),
        )
        self.lease = SimpleNamespace(attempt=1, fence=1)

    @property
    def budget(self):
        self.envelope = self.envelope.recheckpoint(sample=self.clock.sample())
        return self.envelope.view(sample=self.clock.sample())

class WorkerMemoryBudgetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.directory = self.root / "memory-ledger"
        self.clock = ControlledClock()
        self.policy = MemoryPolicy(heavy_slot_bytes=100, host_guard_bytes=0)
        self.entered = []
        self.grants = []
        self.waits = []
        self._permit_fn = memory_permit
        self._lock_fn = workspace_lock

    def operation(self, *, run_seconds=2000):
        op = SimpleNamespace(
            run_id="memory-run", task_id="early_compile", stage_id="early_compile",
            command_id="memory-run:early_compile:1", run_dir=str(self.root),
            payload={}, options={"deadline_epoch": self.clock.time() + run_seconds,
                                 "workflow_version": WORKFLOW_VERSION},
        )
        op.to_dict = lambda: {
            "run_id": op.run_id, "task_id": op.task_id, "stage_id": op.stage_id,
            "command_id": op.command_id, "run_dir": op.run_dir,
            "payload": dict(op.payload), "options": dict(op.options),
        }
        return op

    @staticmethod
    def snapshot(available):
        return MemorySnapshot(available, available, "controlled-capacity")

    def handler(self, operation):
        self.entered.append((self.clock.elapsed, len(list(self.directory.glob("*.lease")))))
        return {"status": "completed", "run_id": operation.run_id, "task_id": operation.task_id,
                "stage_id": operation.stage_id, "command_id": operation.command_id}

    @contextmanager
    def controlled_admission(self, probe):
        original_open = memory_leases._open_file

        def open_file(root, name, flags, *args, **kwargs):
            if name.endswith(".lease") and flags & memory_leases.os.O_CREAT:
                self.grants.append(self.clock.elapsed)
            return original_open(root, name, flags, *args, **kwargs)

        def permit(operation, **kwargs):
            observe = kwargs.get("observer")

            def observer(sample):
                self.waits.append(sample)
                if observe is not None:
                    observe(sample)

            return memory_permit(operation, **{**kwargs, "observer": observer},
                                 probe=probe, directory=self.directory)

        self._permit_fn = permit
        try:
            with patch("modport.memory_leases.time.time", self.clock.time), \
                    patch("modport.memory_leases.time.monotonic", self.clock.monotonic), \
                    patch("modport.memory_leases.time.sleep", self.clock.sleep), \
                    patch("modport.execution_budget.time.time", self.clock.time), \
                    patch("modport.execution_budget.time.monotonic", self.clock.monotonic), \
                    patch("modport.memory_leases._open_file", open_file):
                yield
        finally:
            self._permit_fn = memory_permit

    def run_operation(self, operation, context):
        active_ctx = current_sdk_context()
        if active_ctx is not None and getattr(active_ctx.command, "execution_id", None) != operation.command_id:
            raise ValueError("SDK execution budget does not match operation identity")
        if getattr(context.command, "execution_id", None) != operation.command_id:
            raise ValueError("SDK execution and ModPort operation identity disagree")
        with execution_budget(context):
            budget = current_deadline_budget(operation)
            if self.clock.time() >= budget.work_deadline:
                raise TimeoutError("no remaining model time before memory admission")
            try:
                with self._permit_fn(
                    operation,
                    deadline_epoch=budget.work_deadline,
                    policy=self.policy,
                    is_active=context.effects.is_active,
                    wait_seconds=5.0,
                ):
                    with self._lock_fn(self.root):
                        if self.clock.time() >= budget.work_deadline:
                            raise TimeoutError("no remaining model time after memory grant")
                        return self.handler(operation)
            except MemoryLeaseError as exc:
                if "deadline expired" in str(exc):
                    raise TimeoutError("no remaining model time while waiting for memory") from exc
                raise

    def assert_no_business_or_grant(self):
        self.assertEqual([], self.entered)
        self.assertEqual([], self.grants)
        self.assertEqual([], list(self.directory.glob("*.lease")))

    def test_pressure_beyond_120_seconds_preserves_parent_lease_then_runs(self):
        operation = self.operation()
        frozen = operation.to_dict()
        context = WorkerBudgetContext(operation, self.clock)

        def child_capacity():
            return self.snapshot(150 if self.clock.elapsed < 130 else 250)

        with self.controlled_admission(child_capacity):
            with memory_permit(operation, probe=lambda: self.snapshot(250),
                               policy=self.policy, directory=self.directory):
                self.grants.clear()
                response = self.run_operation(operation, context)
                self.assertEqual("completed", response["status"])
                self.assertEqual([(130, 2)], self.entered)
                self.assertEqual([130], self.grants)
                self.assertEqual(1, len(list(self.directory.glob("*.lease"))))
        self.assertEqual([], list(self.directory.glob("*.lease")))
        self.assertTrue(self.waits)
        self.assertTrue(all(sample["reserved_bytes"] == 100 for sample in self.waits))
        self.assertEqual(frozen, operation.to_dict())

    def test_run_deadline_preserves_settlement_reserve_while_waiting(self):
        operation = self.operation(run_seconds=160)
        context = WorkerBudgetContext(operation, self.clock)
        with self.controlled_admission(lambda: self.snapshot(0)):
            with self.assertRaisesRegex(TimeoutError, "no remaining model time"):
                self.run_operation(operation, context)
        self.assertEqual(100, self.clock.elapsed)
        self.assert_no_business_or_grant()

    def test_sdk_work_deadline_inherits_sdk_and_host_reserves_once(self):
        operation = self.operation()
        context = WorkerBudgetContext(operation, self.clock, sdk_seconds=170, sdk_reserve=10)
        with self.controlled_admission(lambda: self.snapshot(0)):
            with self.assertRaisesRegex(TimeoutError, "no remaining model time"):
                self.run_operation(operation, context)
        # SDK work cutoff 160, then host reserve min(60, 170 * .2) = 34 -> exact cutoff 126.
        self.assertEqual(126, self.clock.elapsed)
        self.assert_no_business_or_grant()

    def test_capacity_probe_crossing_exact_sdk_cutoff_never_grants(self):
        operation = self.operation()
        context = WorkerBudgetContext(operation, self.clock, sdk_seconds=1000)

        def probe():
            self.clock.elapsed = 940  # SDK work deadline minus the host reserve.
            return self.snapshot(100)

        with self.controlled_admission(probe):
            with self.assertRaisesRegex(TimeoutError, "no remaining model time"):
                self.run_operation(operation, context)
        self.assert_no_business_or_grant()

    def test_authority_lost_during_capacity_probe_never_grants(self):
        operation = self.operation()
        context = WorkerBudgetContext(operation, self.clock)

        def probe():
            context.active = False
            return self.snapshot(100)

        with self.controlled_admission(probe):
            with self.assertRaisesRegex(MemoryLeaseError, "authority expired before memory admission"):
                self.run_operation(operation, context)
        self.assert_no_business_or_grant()

    def test_mismatched_sdk_operation_identity_remains_explicit(self):
        operation = self.operation()
        context = WorkerBudgetContext(operation, self.clock)
        context.command.execution_id = "another-execution"
        with self.controlled_admission(lambda: self.snapshot(100)):
            with self.assertRaisesRegex(ValueError, "execution and ModPort operation identity disagree"):
                self.run_operation(operation, context)
        self.assert_no_business_or_grant()

    def test_admission_cannot_borrow_another_active_sdk_execution_budget(self):
        operation = self.operation()
        context = WorkerBudgetContext(operation, self.clock)
        foreign_context = WorkerBudgetContext(operation, self.clock)
        foreign_context.command.execution_id = "another-execution"
        with self.controlled_admission(lambda: self.snapshot(100)):
            with execution_budget(foreign_context, now=self.clock.time):
                with self.assertRaisesRegex(ValueError, "SDK execution budget does not match operation identity"):
                    self.run_operation(operation, context)
        self.assert_no_business_or_grant()

    def test_work_cutoff_crossed_after_memory_grant_still_blocks_handler_entry(self):
        operation = self.operation()
        context = WorkerBudgetContext(operation, self.clock)

        @contextmanager
        def delayed_lock(*args, **kwargs):
            self.clock.elapsed = 940
            yield

        with self.controlled_admission(lambda: self.snapshot(100)):
            self._lock_fn = delayed_lock
            try:
                with self.assertRaisesRegex(TimeoutError, "no remaining model time"):
                    self.run_operation(operation, context)
            finally:
                self._lock_fn = workspace_lock
        self.assertEqual([], self.entered)
        self.assertEqual([0], self.grants)
        self.assertEqual([], list(self.directory.glob("*.lease")))

if __name__ == '__main__':
    unittest.main()
