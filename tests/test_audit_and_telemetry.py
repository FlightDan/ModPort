"""Audit export/storage, telemetry redaction, and process diagnostics/runtime tests."""
# --- Source: test_audit_export.py ---
import json

import csv

from pathlib import Path

import sqlite3

import tempfile

import unittest

from unittest.mock import patch

from modport.audit_export import AuditExportError, export_isolated

from modport.operations import MigrationOperations

from modport.telemetry import record_event

class AuditExportTests(unittest.TestCase):
    def test_separate_export_preserves_complete_small_event(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            record_event(root, "one", "usage", {"input_tokens": 7})
            paths = export_isolated(root, memory_mib=256)
            report = json.loads(paths["json"].read_text())
            self.assertEqual("one", report["events"][0]["event_id"])
            self.assertEqual(7, report["events"][0]["payload"]["input_tokens"])
            self.assertTrue(all(path.is_file() for path in paths.values()))

    def test_large_inline_event_exports_complete_csv_with_small_child_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            payload = 'x,"\n' * (8 * 1024 * 1024)
            with sqlite3.connect(root / "audit.sqlite3") as connection:
                connection.execute("CREATE TABLE events (event_id TEXT PRIMARY KEY, "
                                   "timestamp TEXT, kind TEXT, data TEXT)")
                connection.execute("INSERT INTO events VALUES ('large','now','sdk.event',?)",
                                   (json.dumps({"payload": {"text": payload}}),))
            paths = export_isolated(root, memory_mib=256, timeout=60)
            previous = csv.field_size_limit(128 * 1024 * 1024)
            try:
                with paths["csv"].open(newline="") as file:
                    row = next(csv.DictReader(file))
                self.assertEqual(payload, json.loads(row["payload"])["text"])
            finally:
                csv.field_size_limit(previous)

    def test_report_memory_failure_is_contained_in_child(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # SQLite allocates this on disk, without constructing it in Python.
            with sqlite3.connect(root / "audit.sqlite3") as connection:
                connection.execute("CREATE TABLE events (event_id TEXT PRIMARY KEY, "
                                   "timestamp TEXT, kind TEXT, data TEXT)")
                connection.execute("INSERT INTO events VALUES ('huge','now','sdk.event',?)",
                                   ("{}",))
                connection.execute("UPDATE events SET data=zeroblob(?)", (160 * 1024 * 1024,))
            with self.assertRaises(AuditExportError):
                export_isolated(root, memory_mib=128, timeout=30)
            # The parent remains usable and original evidence stays present.
            with sqlite3.connect(root / "audit.sqlite3") as connection:
                self.assertEqual(160 * 1024 * 1024,
                                 connection.execute("SELECT length(data) FROM events").fetchone()[0])

    def test_export_failure_is_reported_without_raising_into_run(self):
        with patch("modport.operations.export_isolated",
                   side_effect=AuditExportError("memory limit reached")):
            with self.assertWarnsRegex(RuntimeWarning, "memory limit reached"):
                MigrationOperations._export_audit("unused")


# --- Source: test_audit_maintenance.py ---
import gzip

import hashlib

import json

from pathlib import Path

import sqlite3

import tempfile

import threading

import time

import unittest

from unittest.mock import patch

from modport import audit_maintenance

from modport.audit_maintenance import (
    AuditCompactionError,
    apply_compaction,
    prepare_compaction,
)

from modport.audit_storage import INLINE_LIMIT, inspect_data_reference, load_data, store_data

from modport.cli import main, parser

class AuditMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database = self.root / "audit.sqlite3"
        connection = sqlite3.connect(self.database)
        connection.execute(
            "CREATE TABLE events (event_id TEXT PRIMARY KEY, timestamp TEXT NOT NULL, "
            "kind TEXT NOT NULL, data TEXT NOT NULL)"
        )
        connection.close()

    def insert(self, event_id, kind, data, timestamp=None):
        serialized = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        timestamp = timestamp or f"2026-09-13T00:00:{event_id[-2:].zfill(2)}Z"
        connection = sqlite3.connect(self.database, timeout=10)
        try:
            connection.execute(
                "INSERT INTO events VALUES (?,?,?,?)",
                (event_id, timestamp, kind, serialized),
            )
            connection.commit()
        finally:
            connection.close()
        return serialized

    def rows(self):
        connection = sqlite3.connect(self.database)
        try:
            return connection.execute(
                "SELECT event_id,timestamp,kind,data FROM events ORDER BY event_id"
            ).fetchall()
        finally:
            connection.close()

    def fixture(self):
        small = self.insert("01", "sdk.event", {"payload": {"body": "small"}})
        first = self.insert(
            "02", "sdk.event",
            '{  "run_id" : "run", "payload" : {"body":"'
            + "x" * INLINE_LIMIT + '"} }\n',
        )
        duplicate = self.insert("03", "sdk.event", first)
        other = self.insert(
            "04", "model.event", {"payload": {"body": "y" * INLINE_LIMIT}}
        )
        already_data = {"run_id": "run", "payload": {"body": "z" * INLINE_LIMIT}}
        already = self.insert("05", "sdk.event", store_data(self.root, already_data))
        return {"01": small, "02": first, "03": duplicate, "04": other, "05": already}

    def test_prepare_keeps_database_unchanged_and_publishes_verified_plan_last(self):
        original = self.fixture()
        before = self.database.read_bytes()
        before_rows = self.rows()
        manifest_path = prepare_compaction(self.root, self.root / "plan")

        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(self.rows(), before_rows)
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual(manifest["stats"]["source_count"], 5)
        self.assertEqual(manifest["stats"]["selected_count"], 2)
        self.assertEqual(manifest["stats"]["original_bytes"],
                         2 * len(original["02"].encode()))
        self.assertLess(manifest["stats"]["new_inline_bytes"],
                        manifest["stats"]["original_bytes"])
        self.assertEqual(manifest["stats"]["blob_physical_bytes"],
                         inspect_data_reference(
                             json.loads((self.root / manifest["updates"]["path"])
                                        .read_text().splitlines()[0])["new_data"]
                         )["gzip_size"])
        self.assertEqual(manifest["stats"]["archive_bytes"],
                         (self.root / manifest["backup"]["path"]).stat().st_size)
        self.assertEqual(manifest["updates"]["count"], 2)
        with gzip.open(self.root / manifest["backup"]["path"], "rb") as archive:
            backup_raw = archive.read()
        self.assertEqual(hashlib.sha256(backup_raw).hexdigest(),
                         manifest["backup"]["raw_sha256"])
        self.assertEqual(len(backup_raw), manifest["backup"]["raw_size"])
        self.assertFalse(any((self.root / "plan").glob(".audit-snapshot-*")))

    def test_prepare_selects_exactly_at_64_kib_boundary(self):
        prefix = '{"payload":"'
        suffix = '"}'
        overhead = len((prefix + suffix).encode())
        below = prefix + "x" * (INLINE_LIMIT - overhead - 1) + suffix
        boundary = prefix + "x" * (INLINE_LIMIT - overhead) + suffix
        self.assertEqual(len(below.encode()), INLINE_LIMIT - 1)
        self.assertEqual(len(boundary.encode()), INLINE_LIMIT)
        self.insert("01", "sdk.event", below)
        self.insert("02", "sdk.event", boundary)

        manifest_path = prepare_compaction(self.root, self.root / "plan")
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual(manifest["stats"]["source_count"], 2)
        self.assertEqual(manifest["stats"]["selected_count"], 1)
        update = json.loads((self.root / manifest["updates"]["path"]).read_text())
        self.assertEqual(update["event_id"], "02")

    def test_manifest_is_published_after_plaintext_snapshot_removal(self):
        self.fixture()
        original_atomic_json = audit_maintenance.atomic_json

        def assert_snapshot_gone(path, document):
            self.assertEqual(list(path.parent.glob(".audit-snapshot-*")), [])
            return original_atomic_json(path, document)

        with patch.object(audit_maintenance, "atomic_json", new=assert_snapshot_gone):
            manifest = prepare_compaction(self.root, self.root / "plan")
        self.assertTrue(manifest.is_file())

    def test_apply_round_trips_exact_old_values_and_preserves_row_identity(self):
        original = self.fixture()
        identities = [(row[0], row[1], row[2]) for row in self.rows()]
        inode = self.database.stat().st_ino
        manifest_path = prepare_compaction(self.root, self.root / "plan")
        report = apply_compaction(self.root, manifest_path)

        self.assertEqual(report["status"], "applied")
        self.assertEqual(report["applied_count"], 2)
        self.assertEqual(report["selected_count"], 2)
        self.assertTrue(report["backup_retained"])
        self.assertTrue(Path(report["backup_path"]).is_file())
        self.assertEqual(self.database.stat().st_ino, inode)
        rows = self.rows()
        self.assertEqual([(row[0], row[1], row[2]) for row in rows], identities)
        for event_id, _, _, serialized in rows:
            if event_id in {"02", "03"}:
                self.assertIsNotNone(inspect_data_reference(serialized))
                restored = load_data(self.root, serialized)
                self.assertEqual(restored, json.loads(original[event_id]))
                reference = inspect_data_reference(serialized)
                with gzip.open(self.root / reference["path"], "rb") as blob:
                    self.assertEqual(blob.read(), original[event_id].encode())
            else:
                self.assertEqual(serialized, original[event_id])

    def test_second_apply_is_idempotently_recognized(self):
        self.fixture()
        manifest = prepare_compaction(self.root, self.root / "plan")
        first = apply_compaction(self.root, manifest)
        rows = self.rows()
        second = apply_compaction(self.root, manifest)
        self.assertEqual(first["status"], "applied")
        self.assertEqual(second["status"], "already_applied")
        self.assertEqual(second["applied_count"], 0)
        self.assertEqual(self.rows(), rows)

    def test_retry_after_vacuum_failure_finishes_physical_compaction(self):
        self.fixture()
        manifest = prepare_compaction(self.root, self.root / "plan")
        real_connect = sqlite3.connect

        class VacuumFailure:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, statement, *args, **kwargs):
                if statement == "VACUUM":
                    raise sqlite3.OperationalError("simulated vacuum failure")
                return self.connection.execute(statement, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self.connection, name)

        with patch.object(
                audit_maintenance.sqlite3, "connect",
                side_effect=lambda *args, **kwargs: VacuumFailure(
                    real_connect(*args, **kwargs))):
            first = apply_compaction(self.root, manifest)
        self.assertEqual(first["status"], "applied")
        self.assertEqual(first["vacuum"]["status"], "failed")
        self.assertEqual(len(self.rows()), 5)

        retry = apply_compaction(self.root, manifest)
        self.assertEqual(retry["status"], "already_applied")
        self.assertEqual(retry["vacuum"]["status"], "completed")
        self.assertEqual(len(self.rows()), 5)

    def test_source_change_aborts_without_mutation(self):
        self.fixture()
        manifest = prepare_compaction(self.root, self.root / "plan")
        self.insert("06", "sdk.event", {"payload": {"body": "late"}})
        before = self.rows()
        with self.assertRaisesRegex(AuditCompactionError, "changed after preparation"):
            apply_compaction(self.root, manifest)
        self.assertEqual(self.rows(), before)

    def test_missing_or_corrupt_backup_aborts_before_database_write(self):
        for mode in ("missing", "compressed", "raw"):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as directory:
                    case = AuditMaintenanceTests(methodName="runTest")
                    case.root = Path(directory)
                    case.database = case.root / "audit.sqlite3"
                    connection = sqlite3.connect(case.database)
                    connection.execute(
                        "CREATE TABLE events (event_id TEXT PRIMARY KEY, timestamp TEXT NOT NULL, "
                        "kind TEXT NOT NULL, data TEXT NOT NULL)"
                    )
                    connection.execute("INSERT INTO events VALUES (?,?,?,?)", (
                        "01", "time", "sdk.event",
                        json.dumps({"payload": {"body": "x" * INLINE_LIMIT}}),
                    ))
                    connection.commit()
                    connection.close()
                    manifest_path = prepare_compaction(case.root, case.root / "plan")
                    manifest = json.loads(manifest_path.read_text())
                    backup = case.root / manifest["backup"]["path"]
                    if mode == "missing":
                        backup.unlink()
                    elif mode == "compressed":
                        backup.write_bytes(backup.read_bytes()[:-1] + b"0")
                    else:
                        manifest["backup"]["raw_sha256"] = "0" * 64
                        manifest_path.write_text(json.dumps(manifest))
                    before = case.rows()
                    with self.assertRaises(AuditCompactionError):
                        apply_compaction(case.root, manifest_path)
                    self.assertEqual(case.rows(), before)

    def test_corrupt_or_missing_blob_aborts_before_database_write(self):
        for mode in ("missing", "corrupt"):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    database = root / "audit.sqlite3"
                    connection = sqlite3.connect(database)
                    connection.execute(
                        "CREATE TABLE events (event_id TEXT PRIMARY KEY, timestamp TEXT NOT NULL, "
                        "kind TEXT NOT NULL, data TEXT NOT NULL)"
                    )
                    original = json.dumps({"payload": {"body": "x" * INLINE_LIMIT}})
                    connection.execute("INSERT INTO events VALUES (?,?,?,?)",
                                       ("01", "time", "sdk.event", original))
                    connection.commit()
                    connection.close()
                    manifest_path = prepare_compaction(root, root / "plan")
                    update = json.loads((root / "plan" / "updates.jsonl").read_text())
                    reference = inspect_data_reference(update["new_data"])
                    blob = root / reference["path"]
                    if mode == "missing":
                        blob.unlink()
                    else:
                        content = blob.read_bytes()
                        blob.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
                    before = database.read_bytes()
                    with self.assertRaises(ValueError):
                        apply_compaction(root, manifest_path)
                    self.assertEqual(database.read_bytes(), before)

    def test_blob_removed_after_preflight_rolls_back_without_updates(self):
        original = self.fixture()
        manifest = prepare_compaction(self.root, self.root / "plan")
        original_preflight = audit_maintenance._preflight_updates

        def remove_after_preflight(root, path, count):
            original_preflight(root, path, count)
            update = json.loads(path.read_text().splitlines()[0])
            reference = inspect_data_reference(update["new_data"])
            (root / reference["path"]).unlink()

        with patch.object(audit_maintenance, "_preflight_updates", new=remove_after_preflight):
            with self.assertRaises(ValueError):
                apply_compaction(self.root, manifest)
        rows = {row[0]: row[3] for row in self.rows()}
        self.assertEqual(rows, original)

    def test_oversized_update_line_is_rejected_before_transaction(self):
        self.fixture()
        manifest_path = prepare_compaction(self.root, self.root / "plan")
        manifest = json.loads(manifest_path.read_text())
        updates = self.root / manifest["updates"]["path"]
        content = b"x" * 1025 + b"\n"
        updates.write_bytes(content)
        manifest["updates"]["size"] = len(content)
        manifest["updates"]["sha256"] = hashlib.sha256(content).hexdigest()
        manifest_path.write_text(json.dumps(manifest))
        before = self.rows()
        with patch.object(audit_maintenance, "_MAX_UPDATE_LINE_BYTES", 1024):
            with self.assertRaisesRegex(AuditCompactionError, "oversized or incomplete"):
                apply_compaction(self.root, manifest_path)
        self.assertEqual(self.rows(), before)

    def test_prepare_never_publishes_a_plan_it_cannot_parse(self):
        self.fixture()
        plan = self.root / "plan"
        with patch.object(audit_maintenance, "_MAX_UPDATE_LINE_BYTES", 256):
            with self.assertRaisesRegex(AuditCompactionError, "generated update entry"):
                prepare_compaction(self.root, plan)
        self.assertFalse((plan / "manifest.json").exists())

    def test_manifest_and_artifact_paths_cannot_escape_root_or_use_symlinks(self):
        self.fixture()
        manifest_path = prepare_compaction(self.root, self.root / "plan")
        outside = Path(self.temporary.name).parent / ("outside-" + next(tempfile._get_candidate_names()))
        try:
            outside.write_text(manifest_path.read_text())
            with self.assertRaises(AuditCompactionError):
                apply_compaction(self.root, outside)

            manifest = json.loads(manifest_path.read_text())
            manifest["updates"]["path"] = "../outside.jsonl"
            manifest_path.write_text(json.dumps(manifest))
            with self.assertRaises(AuditCompactionError):
                apply_compaction(self.root, manifest_path)

            manifest_path.unlink()
            manifest_path.symlink_to(outside)
            with self.assertRaises(AuditCompactionError):
                apply_compaction(self.root, manifest_path)
        finally:
            outside.unlink(missing_ok=True)

    def test_backup_updates_and_blob_symlinks_are_rejected(self):
        self.fixture()
        manifest_path = prepare_compaction(self.root, self.root / "plan")
        manifest = json.loads(manifest_path.read_text())
        update = json.loads(
            (self.root / manifest["updates"]["path"]).read_text().splitlines()[0]
        )
        reference = inspect_data_reference(update["new_data"])
        paths = {
            "backup": self.root / manifest["backup"]["path"],
            "updates": self.root / manifest["updates"]["path"],
            "blob": self.root / reference["path"],
        }
        before = self.rows()
        for name, path in paths.items():
            with self.subTest(name=name):
                real = path.with_name(path.name + ".real")
                path.rename(real)
                path.symlink_to(real.name)
                try:
                    with self.assertRaises(ValueError):
                        apply_compaction(self.root, manifest_path)
                    self.assertEqual(self.rows(), before)
                finally:
                    path.unlink()
                    real.rename(path)

    def test_prepare_rejects_output_through_symlinked_parent(self):
        self.fixture()
        outside = Path(self.temporary.name).parent / ("outside-" + next(tempfile._get_candidate_names()))
        outside.mkdir()
        try:
            (self.root / "linked").symlink_to(outside, target_is_directory=True)
            with self.assertRaises(AuditCompactionError):
                prepare_compaction(self.root, self.root / "linked" / "plan")
            self.assertFalse((outside / "plan").exists())
        finally:
            outside.rmdir()

    def test_replaced_database_inode_aborts(self):
        self.fixture()
        manifest = prepare_compaction(self.root, self.root / "plan")
        rows = self.rows()
        replacement = self.root / "replacement.sqlite3"
        replacement.write_bytes(self.database.read_bytes())
        replacement.replace(self.database)
        with self.assertRaisesRegex(AuditCompactionError, "inode differs"):
            apply_compaction(self.root, manifest)
        self.assertEqual(self.rows(), rows)

    def test_incomplete_prepare_without_manifest_cannot_apply(self):
        self.fixture()
        plan = self.root / "partial"
        plan.mkdir()
        (plan / "updates.jsonl").write_text("partial")
        with self.assertRaises(AuditCompactionError):
            apply_compaction(self.root, plan / "manifest.json")

    def test_failed_snapshot_removes_plaintext_temporary_database(self):
        self.fixture()
        plan = self.root / "plan"
        with patch.object(
                audit_maintenance, "_validate_events_table",
                side_effect=AuditCompactionError("invalid schema")):
            with self.assertRaises(AuditCompactionError):
                prepare_compaction(self.root, plan)
        self.assertEqual(list(plan.glob(".audit-snapshot-*")), [])
        self.assertFalse((plan / "manifest.json").exists())

    def test_failed_update_preparation_removes_sensitive_temporaries(self):
        self.fixture()
        plan = self.root / "plan"
        with patch.object(audit_maintenance, "store_raw", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                prepare_compaction(self.root, plan)
        self.assertEqual(list(plan.glob(".audit-snapshot-*")), [])
        self.assertEqual(list(plan.glob(".audit-updates-*")), [])
        self.assertEqual(list(plan.glob(".audit-blob-stats-*")), [])
        self.assertFalse((plan / "manifest.json").exists())

    def test_append_after_apply_uses_same_live_database_file(self):
        self.fixture()
        manifest = prepare_compaction(self.root, self.root / "plan")
        inode = self.database.stat().st_ino
        apply_compaction(self.root, manifest)

        errors = []
        thread = threading.Thread(
            target=lambda: self._append_from_thread(errors), daemon=True
        )
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.database.stat().st_ino, inode)
        self.assertEqual(self.rows()[-1][0], "99")

    def test_concurrent_append_waits_for_transaction_then_resumes_on_same_file(self):
        self.fixture()
        manifest = prepare_compaction(self.root, self.root / "plan")
        inode = self.database.stat().st_ino
        transaction_open = threading.Event()
        release_transaction = threading.Event()
        apply_errors = []
        writer_errors = []
        original_apply = audit_maintenance._apply_updates

        def paused_apply(*args, **kwargs):
            transaction_open.set()
            if not release_transaction.wait(5):
                raise AssertionError("test did not release compaction transaction")
            return original_apply(*args, **kwargs)

        def compact():
            try:
                apply_compaction(self.root, manifest)
            except Exception as exc:
                apply_errors.append(exc)

        with patch.object(audit_maintenance, "_apply_updates", new=paused_apply):
            compactor = threading.Thread(target=compact, daemon=True)
            compactor.start()
            self.assertTrue(transaction_open.wait(5))
            writer = threading.Thread(
                target=lambda: self._append_from_thread(writer_errors), daemon=True
            )
            writer.start()
            time.sleep(0.1)
            self.assertTrue(writer.is_alive())
            release_transaction.set()
            compactor.join(10)
            writer.join(10)

        self.assertFalse(compactor.is_alive())
        self.assertFalse(writer.is_alive())
        self.assertEqual(apply_errors, [])
        self.assertEqual(writer_errors, [])
        self.assertEqual(self.database.stat().st_ino, inode)
        self.assertEqual(self.rows()[-1][0], "99")

    def _append_from_thread(self, errors):
        try:
            from modport.telemetry import record_event
            if not record_event(
                    self.root, "99", "sdk.event", {"body": "new"}, strict=True):
                raise AssertionError("telemetry writer did not insert its event")
        except Exception as exc:
            errors.append(exc)

class AuditMaintenanceCliTests(unittest.TestCase):
    def test_parser_exposes_separate_prepare_and_apply_commands(self):
        prepare = parser().parse_args([
            "audit-compact-prepare", "--run-dir", "/run", "--output-dir", "/run/plan",
        ])
        apply = parser().parse_args([
            "audit-compact-apply", "--run-dir", "/run", "--manifest", "/run/plan/manifest.json",
        ])
        self.assertEqual(prepare.command, "audit-compact-prepare")
        self.assertEqual(prepare.output_dir, "/run/plan")
        self.assertEqual(apply.command, "audit-compact-apply")
        self.assertEqual(apply.manifest, "/run/plan/manifest.json")

    def test_prepare_command_prints_reviewable_paths_and_stats(self):
        manifest = {
            "backup": {"path": "plan/backup.gz"},
            "updates": {"path": "plan/updates.jsonl"},
            "source": {"logical_sha256": "a" * 64, "row_count": 2},
            "result": {"logical_sha256": "b" * 64, "row_count": 2},
            "stats": {"source_count": 2, "selected_count": 1},
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plan = root / "plan"
            plan.mkdir()
            manifest_path = plan / "manifest.json"
            manifest_path.write_text(json.dumps(manifest))
            with patch(
                    "modport.audit_maintenance.prepare_compaction",
                    return_value=manifest_path) as prepare, patch("builtins.print") as output:
                self.assertEqual(main([
                    "audit-compact-prepare", "--run-dir", str(root),
                    "--output-dir", str(plan),
                ]), 0)
            prepare.assert_called_once_with(str(root), str(plan))
            printed = json.loads(output.call_args.args[0])
            self.assertEqual(printed["status"], "prepared")
            self.assertEqual(printed["manifest_path"], str(manifest_path))
            self.assertEqual(printed["backup_path"], str(root / "plan/backup.gz"))
            self.assertEqual(printed["stats"], manifest["stats"])

    def test_apply_command_prints_maintenance_report(self):
        report = {
            "status": "already_applied", "applied_count": 0,
            "backup_path": "/run/plan/backup.gz",
        }
        with patch(
                "modport.audit_maintenance.apply_compaction",
                return_value=report) as apply, patch("builtins.print") as output:
            self.assertEqual(main([
                "audit-compact-apply", "--run-dir", "/run",
                "--manifest", "/run/plan/manifest.json",
            ]), 0)
        apply.assert_called_once_with("/run", "/run/plan/manifest.json")
        self.assertEqual(json.loads(output.call_args.args[0]), report)


# --- Source: test_audit_storage.py ---
import concurrent.futures

import gzip

import hashlib

import json

import os

from pathlib import Path

import stat

import tempfile

import unittest

from unittest.mock import patch

from modport.audit_storage import (
    AuditStorageError,
    INLINE_LIMIT,
    MAX_COMPRESSED_BYTES,
    MAX_RAW_BYTES,
    inspect_data_reference,
    load_data,
    store_data,
    store_raw,
)

class AuditStorageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_small_data_stays_inline_unchanged(self):
        data = {"run_id": "run-1", "payload": {"message": "完整记录", "value": 3}}
        serialized = store_data(self.root, data)
        self.assertEqual(serialized, json.dumps(data, ensure_ascii=False, default=str))
        self.assertIsNone(inspect_data_reference(serialized))
        self.assertEqual(load_data(self.root, serialized), data)
        self.assertFalse((self.root / "audit-blobs").exists())

    def test_large_data_round_trips_and_keeps_only_safe_identity_inline(self):
        secret_body = "full-redacted-event-body:" + "x" * INLINE_LIMIT
        data = {
            "run_id": "run-1", "task_id": "task-2", "attempt": 4,
            "payload": {"body": secret_body, "nested": [1, 2, 3]},
        }
        serialized = store_data(self.root, data)
        reference = inspect_data_reference(serialized)
        self.assertIsNotNone(reference)
        self.assertEqual(reference["identity"], {
            "run_id": "run-1", "task_id": "task-2", "attempt": 4,
        })
        self.assertNotIn(secret_body, serialized)
        self.assertNotIn("payload", reference)
        blob = self.root / reference["path"]
        self.assertTrue(blob.is_file())
        self.assertEqual(blob.stat().st_size, reference["gzip_size"])
        self.assertEqual(load_data(self.root, serialized), data)

    def test_exact_inline_limit_is_externalized(self):
        empty = json.dumps({"payload": {"body": ""}}, ensure_ascii=False, default=str)
        body_size = INLINE_LIMIT - len(empty.encode("utf-8"))
        inline = {"payload": {"body": "x" * (body_size - 1)}}
        external = {"payload": {"body": "x" * body_size}}
        self.assertIsNone(inspect_data_reference(store_data(self.root, inline)))
        self.assertIsNotNone(inspect_data_reference(store_data(self.root, external)))

    def test_store_raw_preserves_exact_bytes(self):
        raw = (b'{  "run_id" : "historical", "payload" : {"body":"'
               + b"x" * 100_000 + b'"} }\n')
        serialized = store_raw(self.root, raw)
        reference = inspect_data_reference(serialized)
        self.assertEqual(reference["raw_size"], len(raw))
        self.assertEqual(reference["sha256"], hashlib.sha256(raw).hexdigest())
        with gzip.open(self.root / reference["path"], "rb") as stream:
            self.assertEqual(stream.read(), raw)
        self.assertEqual(load_data(self.root, serialized), json.loads(raw))

    def test_concurrent_duplicate_writes_share_one_verified_blob(self):
        data = {"run_id": "same", "payload": {"body": "z" * 200_000}}
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: store_data(self.root, data), range(24)))
        self.assertEqual(len(set(results)), 1)
        blobs = list((self.root / "audit-blobs").glob("*.json.gz"))
        self.assertEqual(len(blobs), 1)
        self.assertEqual(load_data(self.root, results[0]), data)
        self.assertEqual(list((self.root / "audit-blobs").glob("*.tmp")), [])

    def test_blob_is_fsynced_before_reference_is_returned(self):
        observed = []
        original_fsync = os.fsync

        def recording_fsync(descriptor):
            mode = os.fstat(descriptor).st_mode
            observed.append("file" if stat.S_ISREG(mode) else "directory")
            return original_fsync(descriptor)

        with patch("modport.audit_storage.os.fsync", side_effect=recording_fsync):
            serialized = store_data(self.root, {"payload": {"body": "x" * 100_000}})
        self.assertIsNotNone(inspect_data_reference(serialized))
        file_sync = observed.index("file")
        self.assertIn("directory", observed[file_sync + 1:])

    def test_corruption_missing_file_and_symlink_fail_closed(self):
        data = {"payload": {"body": "x" * 100_000}}
        serialized = store_data(self.root, data)
        reference = inspect_data_reference(serialized)
        blob = self.root / reference["path"]

        original = blob.read_bytes()
        blob.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        with self.assertRaises(AuditStorageError):
            load_data(self.root, serialized)

        blob.unlink()
        with self.assertRaises(AuditStorageError):
            load_data(self.root, serialized)

        target = self.root / "outside.gz"
        target.write_bytes(original)
        blob.symlink_to(target)
        with self.assertRaises(AuditStorageError):
            load_data(self.root, serialized)

    def test_outside_and_noncanonical_paths_are_rejected_before_read(self):
        serialized = store_data(self.root, {"payload": {"body": "x" * 100_000}})
        envelope = json.loads(serialized)
        marker = envelope["__modport_audit_blob__"]
        for unsafe in ("../outside.json.gz", "/tmp/outside.json.gz",
                       "audit-blobs/../outside.json.gz"):
            with self.subTest(path=unsafe):
                marker["path"] = unsafe
                with self.assertRaises(AuditStorageError):
                    load_data(self.root, json.dumps(envelope))

    def test_symlinked_blob_directory_is_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "audit-blobs").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(AuditStorageError):
            store_data(self.root, {"payload": {"body": "x" * 100_000}})

    def test_malformed_or_oversized_reference_sizes_are_rejected(self):
        serialized = store_data(self.root, {"payload": {"body": "x" * 100_000}})
        original = json.loads(serialized)
        for field, value in (
            ("raw_size", 0), ("raw_size", -1), ("raw_size", True),
            ("raw_size", MAX_RAW_BYTES + 1),
            ("gzip_size", 0), ("gzip_size", True),
            ("gzip_size", MAX_COMPRESSED_BYTES + 1),
        ):
            with self.subTest(field=field, value=value):
                envelope = json.loads(json.dumps(original))
                envelope["__modport_audit_blob__"][field] = value
                with self.assertRaises(AuditStorageError):
                    load_data(self.root, json.dumps(envelope))

    def test_reserved_marker_inside_original_data_is_not_a_reference(self):
        data = {
            "run_id": "run",
            "payload": {"__modport_audit_blob__": {"path": "../../attack"}},
            "__modport_audit_blob__": {"also": "ordinary when root has other keys"},
        }
        serialized = store_data(self.root, data)
        self.assertIsNone(inspect_data_reference(serialized))
        self.assertEqual(load_data(self.root, serialized), data)

    def test_exact_marker_with_malformed_shape_fails_closed(self):
        malformed = json.dumps({"__modport_audit_blob__": {"path": "missing-fields"}})
        with self.assertRaises(AuditStorageError):
            inspect_data_reference(malformed)
        with self.assertRaises(AuditStorageError):
            load_data(self.root, malformed)

    def test_declared_sizes_and_digest_are_verified(self):
        serialized = store_data(self.root, {"payload": {"body": "x" * 100_000}})
        for field, replacement in (("raw_size", 10), ("gzip_size", 10),
                                   ("sha256", "0" * 64)):
            with self.subTest(field=field):
                envelope = json.loads(serialized)
                envelope["__modport_audit_blob__"][field] = replacement
                if field == "sha256":
                    envelope["__modport_audit_blob__"]["path"] = (
                        "audit-blobs/" + replacement + ".json.gz"
                    )
                with self.assertRaises(AuditStorageError):
                    load_data(self.root, json.dumps(envelope))

    def test_raw_requires_one_non_reference_json_object(self):
        for value in (b"[]", b"not-json"):
            with self.subTest(value=value), self.assertRaises(AuditStorageError):
                store_raw(self.root, value)
        reference = store_raw(self.root, b'{"payload":{"body":"value"}}')
        with self.assertRaises(AuditStorageError):
            store_raw(self.root, reference.encode())


# --- Source: test_telemetry.py ---
import concurrent.futures

import csv

import errno

import hashlib

import json

import os

from pathlib import Path

import signal

import sqlite3

import subprocess

import sys

import tempfile

import time

import tracemalloc

import unittest

from unittest.mock import patch

from modport import telemetry

from modport.audit_storage import store_data

from modport.telemetry import ProcessAudit, probe_process, export_report, operation_context, record_event, record_sdk_events, redact, run_process, public_last_message

class TelemetryTests(unittest.TestCase):
    def test_process_exit_records_scoped_evidence_without_claiming_shared_oom(self):
        from modport.process_diagnostics import CgroupMemoryEvents
        before = CgroupMemoryEvents('/test-scope', {'oom_kill': 0}, 1)
        after = CgroupMemoryEvents('/test-scope', {'oom_kill': 1}, 2)
        with patch('modport.process_diagnostics.read_process_memory_events', return_value=before), \
                patch('modport.process_diagnostics.read_memory_events', return_value=after), \
                operation_context(self.operation()):
            result = run_process([sys.executable, '-c',
                'import os,signal;os.kill(os.getpid(),signal.SIGKILL)'],
                cwd=self.root, log=self.root / 'killed.log')
        self.assertEqual(-signal.SIGKILL, result.returncode)
        report, _ = self.report()
        finished = next(event for event in report['events'] if event['kind'] == 'process.finished')
        evidence = finished['payload']
        self.assertEqual('/test-scope', evidence['memory_before']['scope'])
        self.assertEqual(1, evidence['memory_after']['counters']['oom_kill'])
        self.assertEqual('cgroup_oom_observed', evidence['process_diagnostic']['classification'])
        self.assertEqual('unknown', evidence['process_diagnostic']['attribution'])

    def test_large_prompt_uses_stdin_without_truncation_or_deadlock(self):
        import hashlib
        content = '完整失败上下文\n' * 30000 + 'test-stdin-secret-value'
        code = ('import hashlib,sys; '
                'sys.stdout.write("ready" * 40000 + "\\n"); sys.stdout.flush(); '
                'sys.stderr.write("error" * 40000 + "\\n"); sys.stderr.flush(); '
                'print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())')
        result = run_process([sys.executable, '-c', code], cwd=self.root,
            log=self.root / 'large-input.log', input_text=content,
            env={'TEST_API_KEY': 'test-stdin-secret-value'}, timeout=10)
        self.assertEqual(0, result.returncode)
        self.assertIn(hashlib.sha256(content.encode()).hexdigest(), result.stdout)
        saved, = (self.root / 'audit-logs').glob('*/stdin.log')
        self.assertNotIn('test-stdin-secret-value', saved.read_text())
        self.assertIn('完整失败上下文', saved.read_text())

    def test_large_input_timeout_and_spawn_failure_keep_redacted_audit(self):
        content = '完整历史' * 100000 + 'test-stdin-secret-value'
        for name, args, error in (
            ('timeout', [sys.executable, '-c', 'import time;time.sleep(10)'], subprocess.TimeoutExpired),
            ('spawn', ['/does-not-exist'], FileNotFoundError),
        ):
            with self.subTest(name=name), self.assertRaises(error):
                run_process(args, cwd=self.root, log=self.root / (name + '.log'),
                    input_text=content, env={'TEST_API_KEY': 'test-stdin-secret-value'}, timeout=.2)
            saved = (self.root / (name + '.log.stdin.txt')).read_text()
            self.assertNotIn('test-stdin-secret-value', saved)
            self.assertIn('完整历史', saved)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def operation(self, **options):
        return {
            'run_id': 'run', 'task_id': 'task', 'stage_id': 'stage',
            'command_id': 'command', 'run_dir': str(self.root), 'options': options,
        }

    def report(self):
        paths = export_report(self.root)
        return json.loads(paths['json'].read_text()), paths

    def test_stream_usage_attempts_and_redaction(self):
        code = 'import json,sys;print(json.dumps({"type":"turn.completed","usage":{"input_tokens":100,"cached_input_tokens":60,"output_tokens":8}}));print("Authorization: Bearer abcsecret",file=sys.stderr)'
        for _ in range(2):
            with operation_context(self.operation(model='requested', reasoning_effort='high')):
                result = run_process([sys.executable, '-c', code], cwd=self.root, log=self.root / 'stage.log')
                self.assertEqual(result.returncode, 0)
                self.assertIn('abcsecret', result.stdout)
        report, _ = self.report()
        self.assertEqual(len(list((self.root / 'audit-logs').iterdir())), 2)
        group = report['usage_summary'][0]
        self.assertEqual(group['input_tokens'], 200)
        self.assertEqual(group['cached_input_tokens'], 120)
        self.assertEqual(group['output_tokens'], 16)
        self.assertIsNone(group['reasoning_output_tokens'])
        self.assertIsNone(group['reported_model'])
        self.assertEqual(group['requested_model'], 'requested')
        for path in self.root.rglob('*.log'):
            self.assertNotIn('abcsecret', path.read_text())

    def test_timeout_retains_already_reported_usage(self):
        code = 'import json,time;print(json.dumps({"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":2}}),flush=True);time.sleep(10)'
        with operation_context(self.operation()):
            with self.assertRaises(subprocess.TimeoutExpired):
                run_process([sys.executable, '-c', code], cwd=self.root, log=self.root / 'a.log', timeout=.3)
        report, _ = self.report()
        self.assertEqual(report['usage_summary'][0]['input_tokens'], 10)
        self.assertIsNone(report['usage_summary'][0]['cached_input_tokens'])
        self.assertTrue(any(e.get('status') == 'timeout' for e in report['events']))

    def test_timeout_still_applies_after_both_output_streams_close(self):
        import time
        code = 'import os,time;os.close(1);os.close(2);time.sleep(5)'
        started = time.monotonic()
        with operation_context(self.operation()), self.assertRaises(subprocess.TimeoutExpired):
            run_process([sys.executable, '-c', code], cwd=self.root, log=self.root / 'closed.log', timeout=.2)
        self.assertLess(time.monotonic() - started, 3)
        report, _ = self.report()
        self.assertTrue(any(event.get('status') == 'timeout' for event in report['events']))

    @unittest.skipUnless(hasattr(os, 'fork') and hasattr(os, 'setsid'), 'requires POSIX detached processes')
    def test_timeout_bounds_detached_pipe_drain_and_preserves_pending_logs(self):
        code = '''import os, sys, time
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
'''
        secret = 'test-detached-secret'
        for leader in ('running', 'exit'):
            with self.subTest(leader=leader):
                marker = self.root / (leader + '.pid')
                log = self.root / (leader + '.log')
                started = time.monotonic()
                try:
                    with self.assertRaises(subprocess.TimeoutExpired) as caught:
                        run_process([sys.executable, '-c', code, str(marker), leader],
                            cwd=self.root, log=log, timeout=.3, combine_output=False,
                            input_text='original prompt ' + secret, env={'TEST_API_KEY': secret})
                    self.assertLess(time.monotonic() - started, 3)
                    self.assertEqual(caught.exception.output, 'pending stdout ' + secret)
                    self.assertEqual(caught.exception.stderr, 'pending stderr ' + secret)
                    saved = log.read_text()
                    self.assertIn('pending stdout [REDACTED]', saved)
                    self.assertIn('pending stderr [REDACTED]', saved)
                    self.assertIn('descendant pipes remained open', saved)
                    self.assertNotIn(secret, saved)
                    self.assertEqual(Path(str(log) + '.stdin.txt').read_text(),
                                     'original prompt [REDACTED]')
                finally:
                    # The SDK normally contains this descendant. This direct
                    # subprocess test must clean up its own detached fixture.
                    if marker.exists():
                        try:
                            os.kill(int(marker.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass
        report, _ = self.report()
        finals = [event for event in report['events'] if event['kind'] == 'process.finished']
        self.assertEqual(len(finals), 2)
        self.assertTrue(all(event['status'] == 'timeout' and
                            event['payload']['output_drain_incomplete'] for event in finals))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'uses Linux environment size rejection')
    def test_e2big_reports_os_rejection_without_dumping_environment_or_prompt(self):
        log = self.root / 'oversized.log'
        # This is an actual OS rejection, not an application-side size cap.
        environment_value = 'private-environment-' + 'x' * (2 * 1024 * 1024)
        prompt = 'original prompt must stay in the stdin audit'
        with self.assertRaises(OSError) as caught:
            run_process([sys.executable, '-c', 'pass'], cwd=self.root, log=log,
                env={'MODPORT_TEST_LARGE_ENV': environment_value}, input_text=prompt, timeout=2)
        self.assertEqual(caught.exception.errno, errno.E2BIG)
        self.assertIn('arguments or environment', str(caught.exception))
        self.assertIsNone(caught.exception.filename)
        report, _ = self.report()
        final, = [event for event in report['events'] if event['kind'] == 'process.finished']
        self.assertEqual(final['status'], 'failed')
        self.assertIsNone(final['payload']['returncode'])
        self.assertIn('E2BIG', final['payload']['launch_error'])
        for diagnostic in (str(caught.exception), json.dumps(report), log.read_text()):
            self.assertNotIn('private-environment-', diagnostic)
            self.assertNotIn(prompt, diagnostic)
        self.assertEqual(Path(str(log) + '.stdin.txt').read_text(), prompt)

    def test_last_message_uses_public_json_event_and_existing_redaction(self):
        from unittest.mock import patch
        from modport.telemetry import extract_agent_message
        events = [
            {"type": "item.completed", "item": {"type": "reasoning", "text": "not a public message"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "API_KEY=example-value; actual-sample-value"}},
        ]
        with patch.dict('os.environ', {'TEST_API_KEY': 'actual-sample-value'}):
            message = public_last_message('\n'.join(json.dumps(event) for event in events))
            mounted = extract_agent_message('plain text output', ['Summary API_KEY=example-value; actual-sample-value'])
        self.assertNotIn('actual-sample-value', message)
        self.assertNotIn('example-value', message)
        self.assertNotIn('not a public message', message)
        self.assertIn('No final', public_last_message('not json'))
        self.assertIn('Summary', mounted)
        self.assertNotIn('actual-sample-value', mounted)
        self.assertNotIn('example-value', mounted)
        self.assertIsNone(extract_agent_message('plain text without jsonl', []))

    def test_parallel_and_replay(self):
        def write(i):
            return record_event(self.root, str(i % 25), 'test', {'n': i % 25})
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(write, range(100))), 25)
        events = [{'event_id': '1', 'type': 'start'}, {'event_id': '2', 'type': 'stop'}]
        self.assertEqual(record_sdk_events(self.root, events), 2)
        self.assertEqual(record_sdk_events(self.root, events), 0)
        self.assertEqual(len(self.report()[0]['events']), 27)

    def test_unfinished_start_unknown_and_html_safe(self):
        attack = '</script><script>alert(1)</script>'
        record_event(self.root, 'start', 'process.started', {'output': attack}, invocation_id='missing', agent_id=attack, requested_model='x')
        report, paths = self.report()
        self.assertEqual(report['events'][0]['status'], 'interrupted_or_unknown')
        self.assertEqual(report['usage_summary'], [])
        self.assertNotIn(attack, paths['html'].read_text())
        self.assertIn('\\u003c/script', paths['html'].read_text())

    def test_complete_streamed_outputs_have_bounded_hashed_html_summary(self):
        attack = '</script><script>alert(1)</script>'
        for index in range(130):
            record_event(self.root, f'large-{index:03}', 'sdk.event',
                         {'attack': attack, 'body': str(index) + ':' + 'x' * 2048},
                         agent_id='=spreadsheet_formula')

        paths = export_report(self.root)
        report = json.loads(paths['json'].read_text())
        with paths['csv'].open(newline='', encoding='utf-8') as file:
            rows = list(csv.DictReader(file))
        html = paths['html'].read_text()

        self.assertEqual(len(report['events']), 130)
        self.assertEqual(len(rows), 130)
        self.assertTrue(all(row['agent_id'].startswith("'=") for row in rows))
        self.assertLess(len(html.encode()), 200_000)
        self.assertIn('"event_count": 130', html)
        self.assertIn('"omitted_events": 30', html)
        self.assertIn('href="audit.json"', html)
        self.assertIn('href="audit.csv"', html)
        self.assertIn(hashlib.sha256(paths['json'].read_bytes()).hexdigest(), html)
        self.assertIn(hashlib.sha256(paths['csv'].read_bytes()).hexdigest(), html)
        self.assertNotIn(attack, html)
        self.assertIn('\\u003c/script', html)

    def test_export_peak_memory_does_not_scale_with_all_event_payloads(self):
        for index in range(24):
            record_event(self.root, f'memory-{index:03}', 'sdk.event',
                         {'body': str(index) + ':' + 'x' * 200_000})

        tracemalloc.start()
        try:
            paths = export_report(self.root)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertLess(peak, 6_000_000)
        self.assertEqual(len(json.loads(paths['json'].read_text())['events']), 24)

    def test_html_bounds_oversized_top_level_metadata(self):
        oversized = 'metadata-' * 100_000
        record_event(self.root, 'metadata', 'usage',
                     {'input_tokens': 1, 'cached_input_tokens': None,
                      'output_tokens': 1, 'reasoning_output_tokens': None,
                      'granularity': 'turn_aggregate'},
                     agent_id=oversized, unexpected_metadata=oversized)

        paths = export_report(self.root)
        event, = json.loads(paths['json'].read_text())['events']
        html = paths['html'].read_text()

        self.assertEqual(event['agent_id'], oversized)
        self.assertEqual(event['unexpected_metadata'], oversized)
        self.assertLess(len(html.encode()), 30_000)
        self.assertNotIn(oversized, html)
        self.assertIn('metadata-metadata-', html)
        self.assertNotIn('unexpected_metadata', html)

    def test_export_resolves_and_verifies_external_event_data(self):
        data = {'agent_id': 'external', 'payload': {'body': '完整证据' * 30_000}}
        serialized = store_data(self.root, data)
        with telemetry._connect(self.root) as connection:
            connection.execute('INSERT INTO events VALUES (?,?,?,?)',
                               ('external', '2026-01-01T00:00:00+00:00',
                                'sdk.event', serialized))

        paths = export_report(self.root)
        event, = json.loads(paths['json'].read_text())['events']
        with paths['csv'].open(newline='', encoding='utf-8') as file:
            row, = list(csv.DictReader(file))

        self.assertEqual(event['payload'], data['payload'])
        self.assertEqual(json.loads(row['payload']), data['payload'])
        self.assertIn(hashlib.sha256(paths['json'].read_bytes()).hexdigest(),
                      paths['html'].read_text())

    def test_export_uses_one_snapshot_when_writer_commits_during_iteration(self):
        record_event(self.root, 'first', 'test', {'n': 1})
        connection = sqlite3.connect(self.root / 'audit.sqlite3')
        try:
            connection.execute('PRAGMA journal_mode=WAL').fetchone()
        finally:
            connection.close()
        original = telemetry._iter_snapshot_events

        def insert_while_exporting(connection, root, usage_invocations, finished):
            for index, event in enumerate(original(connection, root, usage_invocations, finished)):
                if index == 0:
                    self.assertTrue(record_event(self.root, 'late', 'test', {'n': 2}))
                yield event

        with patch.object(telemetry, '_iter_snapshot_events', new=insert_while_exporting):
            paths = export_report(self.root)
        report = json.loads(paths['json'].read_text())
        with paths['csv'].open(newline='', encoding='utf-8') as file:
            rows = list(csv.DictReader(file))

        self.assertEqual([event['event_id'] for event in report['events']], ['first'])
        self.assertEqual([row['event_id'] for row in rows], ['first'])
        self.assertIn('"event_count": 1', paths['html'].read_text())
        self.assertIn('"omitted_events": 0', paths['html'].read_text())
        second = json.loads(export_report(self.root)['json'].read_text())
        self.assertEqual(len(second['events']), 2)

    def test_concurrent_exports_leave_complete_current_and_previous_generations(self):
        record_event(self.root, 'one', 'test', {'n': 1})
        destination = self.root / 'concurrent-report'
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            reports = list(pool.map(lambda _: export_report(self.root, destination), range(8)))
        self.assertEqual(8, len(reports))
        current = destination / os.readlink(destination / '.audit-current')
        generations = list((destination / '.audit-generations').glob('generation-*'))
        self.assertEqual(2, len(generations))
        self.assertIn(current, generations)
        for generation in generations:
            document = json.loads((generation / 'audit.json').read_text())
            self.assertEqual(['one'], [item['event_id'] for item in document['events']])
            manifest = json.loads((generation / 'manifest.json').read_text())
            self.assertTrue(manifest['artifacts'])
        self.assertTrue(all(path.is_file() for path in reports[-1].values()))

    def test_generation_failure_does_not_publish_partial_report(self):
        destination = self.root / 'existing-report'
        destination.mkdir()
        originals = {}
        for extension in ('json', 'csv', 'md', 'html'):
            path = destination / ('audit.' + extension)
            originals[extension] = ('existing-' + extension).encode()
            path.write_bytes(originals[extension])
        record_event(self.root, 'event', 'test', {'n': 1})

        with patch.object(telemetry, '_html', side_effect=RuntimeError('render failed')):
            with self.assertRaises(RuntimeError):
                export_report(self.root, destination)

        for extension, content in originals.items():
            self.assertEqual((destination / ('audit.' + extension)).read_bytes(), content)
        self.assertEqual(list(destination.glob('.audit-export-*')), [])

    def test_interrupted_generation_commit_keeps_previous_report_complete(self):
        destination = self.root / 'report'
        record_event(self.root, 'first', 'test', {'n': 1})
        first_paths = export_report(self.root, destination)
        previous_target = os.readlink(destination / '.audit-current')
        previous_bytes = {
            extension: first_paths[extension].read_bytes()
            for extension in ('json', 'csv', 'md', 'html')
        }

        record_event(self.root, 'second', 'test', {'n': 2})
        replace_symlink = telemetry._replace_symlink

        def interrupt_current_pointer(path, target):
            if path.name == '.audit-current':
                raise OSError('simulated interruption before commit')
            return replace_symlink(path, target)

        with patch.object(telemetry, '_replace_symlink', new=interrupt_current_pointer):
            with self.assertRaisesRegex(OSError, 'simulated interruption'):
                export_report(self.root, destination)

        self.assertEqual(os.readlink(destination / '.audit-current'), previous_target)
        for extension, content in previous_bytes.items():
            alias = destination / ('audit.' + extension)
            self.assertTrue(alias.is_symlink())
            self.assertEqual(os.readlink(alias), '.audit-current/' + alias.name)
            self.assertEqual(alias.read_bytes(), content)
        generations = sorted((destination / '.audit-generations').glob('generation-*'))
        self.assertEqual(len(generations), 2)
        self.assertTrue(all((path / 'manifest.json').is_file() for path in generations))

        completed_paths = export_report(self.root, destination)
        completed = json.loads(completed_paths['json'].read_text())
        self.assertEqual([event['event_id'] for event in completed['events']],
                         ['first', 'second'])
        generations = sorted((destination / '.audit-generations').glob('generation-*'))
        self.assertEqual(len(generations), 2)
        self.assertTrue((destination / previous_target / 'manifest.json').is_file())

    def test_generation_directory_fsync_failure_is_not_ignored(self):
        destination = self.root / 'report'
        record_event(self.root, 'first', 'test', {'n': 1})
        paths = export_report(self.root, destination)
        previous_target = os.readlink(destination / '.audit-current')
        previous_json = paths['json'].read_bytes()
        record_event(self.root, 'second', 'test', {'n': 2})
        fsync_directory = telemetry._fsync_directory

        def fail_generation_store(path):
            if Path(path).name == '.audit-generations':
                raise OSError('simulated directory fsync failure')
            return fsync_directory(path)

        with patch.object(telemetry, '_fsync_directory', new=fail_generation_store):
            with self.assertRaisesRegex(OSError, 'directory fsync failure'):
                export_report(self.root, destination)

        self.assertEqual(os.readlink(destination / '.audit-current'), previous_target)
        self.assertEqual(paths['json'].read_bytes(), previous_json)

    def test_responses_details_granularity_model(self):
        code = 'import json; print(json.dumps({"type":"response.completed","response":{"id":"response1","model":"actual","usage":{"input_tokens":50,"input_tokens_details":{"cached_tokens":40},"output_tokens":5,"output_tokens_details":{"reasoning_tokens":2}}}}))'
        with operation_context(self.operation(model='requested')):
            run_process([sys.executable, '-c', code], cwd=self.root, log=self.root / 'a.log')
        group = self.report()[0]['usage_summary'][0]
        self.assertEqual(group['granularity'], 'api_response')
        self.assertEqual(group['reported_model'], 'actual')
        self.assertEqual(group['reasoning_output_tokens'], 2)

    def test_response_replay_and_failed_process(self):
        event = {'type': 'response.completed', 'response': {'id': 'stable', 'model': 'model', 'usage': {'input_tokens': 3, 'output_tokens': 1}}}
        script = self.root / 'fake.py'
        script.write_text('import json,sys\nevent=' + repr(event) + '\nprint(json.dumps(event));print(json.dumps(event));sys.exit(7)')
        with operation_context(self.operation()):
            result = run_process([sys.executable, str(script)], cwd=self.root, log=self.root / 'failed.log')
        self.assertEqual(result.returncode, 7)
        report, _ = self.report()
        self.assertEqual(report['usage_summary'][0]['observations'], 1)
        self.assertEqual(report['usage_summary'][0]['input_tokens'], 3)
        self.assertTrue(any(e.get('status') == 'failed' for e in report['events']))

    def test_launch_failure_recorded_and_unknown_usage(self):
        with operation_context(self.operation()):
            with self.assertRaises(FileNotFoundError):
                run_process(['/does-not-exist'], cwd=self.root, log=self.root / 'failed.log')
        report, _ = self.report()
        started = next(e for e in report['events'] if e['kind'] == 'process.started')
        self.assertEqual(started['usage_availability'], 'unavailable')
        self.assertEqual(report['usage_summary'], [])

    def test_probe_keeps_stderr_out_of_stdout(self):
        with operation_context(self.operation()):
            result = probe_process([sys.executable, '-c', 'import sys;print("out");print("err",file=sys.stderr)'], cwd=self.root, stderr=subprocess.DEVNULL)
        self.assertEqual(result.stdout, 'out\n')
        self.assertIsNone(result.stderr)
        self.assertTrue(any('err' in p.read_text() for p in (self.root / 'audit-logs').rglob('stderr.log')))

    def test_manual_process_audit_stream_and_timeout(self):
        with operation_context(self.operation()):
            audit = ProcessAudit(self.root, ['fake-client'], cwd=self.root, log=self.root / 'client.log', env={'GITHUB_TOKEN': 'secret-value'})
            audit.write(b'healthy marker\nAuthorization: Bearer secret-')
            self.assertIn('healthy marker', (audit.folder / 'combined.log').read_text())
            audit.write(b'value\nlast partial')
            audit.finish('timeout', -9)
            audit.finish('completed', 0)
        report, _ = self.report()
        self.assertNotIn('secret-value', (self.root / 'client.log').read_text())
        self.assertIn('last partial', (self.root / 'client.log').read_text())
        finals = [e for e in report['events'] if e['kind'] == 'process.finished']
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]['status'], 'timeout')

    def test_known_secret_and_private_reasoning(self):
        code = 'import json;print("env-secret-value");print(json.dumps({"type":"item.completed","item":{"type":"reasoning","text":"hidden thought"}}))'
        script = self.root / 'fake.py'
        script.write_text(code)
        with operation_context(self.operation()):
            run_process([sys.executable, str(script)], cwd=self.root, log=self.root / 'a.log', env={'TEST_API_KEY': 'env-secret-value'})
        report, _ = self.report()
        self.assertNotIn('hidden thought', json.dumps(report))
        for path in self.root.rglob('*.log'):
            self.assertNotIn('hidden thought', path.read_text())
            self.assertNotIn('env-secret-value', path.read_text())
        self.assertEqual(redact(['--api-key', 'private', 'https://me:pw@example.test']), ['--api-key', '[REDACTED]', 'https://[REDACTED]@example.test'])


# --- Source: test_process_diagnostics.py ---
from pathlib import Path

import signal

import tempfile

import unittest

from modport.process_diagnostics import (
    CgroupMemoryEvents, diagnose_process_exit, memory_event_delta,
    process_cgroup, read_memory_events, read_process_memory_events,
)

class ProcessDiagnosticsTests(unittest.TestCase):
    @staticmethod
    def events(scope, *, oom=0, oom_kill=0, group=0):
        return CgroupMemoryEvents(
            scope, {"oom": oom, "oom_kill": oom_kill,
                    "oom_group_kill": group}, 1.0)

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
        result = diagnose_process_exit(
            137, before=before, after=after, exclusive_scope=True)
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
                result = diagnose_process_exit(
                    returncode, before=before, after=after)
                self.assertEqual("cgroup_oom_observed", result.classification)
                self.assertEqual("unknown", result.attribution)

    def test_exclusive_scope_still_requires_sigkill(self):
        before = self.events("/worker", oom=3, oom_kill=4)
        after = self.events("/worker", oom=4, oom_kill=5)
        result = diagnose_process_exit(
            1, before=before, after=after, exclusive_scope=True)
        self.assertEqual("cgroup_oom_observed", result.classification)
        self.assertEqual("unknown", result.attribution)

    def test_oom_observation_without_kill_is_not_a_confirmed_oom(self):
        before = self.events("/worker", oom=3, oom_kill=4)
        after = self.events("/worker", oom=4, oom_kill=4)
        result = diagnose_process_exit(137, before=before, after=after)
        self.assertEqual("signal_exit", result.classification)

        successful = diagnose_process_exit(0, before=before, after=self.events(
            "/worker", oom=4, oom_kill=5), exclusive_scope=True)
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
            (root / "memory.events").write_text(
                "low 0\nhigh 2\nmax 3\noom 4\noom_kill 5\n",
                encoding="ascii",
            )
            (root / 'memory.max').write_text('max\n')
            (root / 'memory.peak').write_text('12345\n')
            snapshot = read_memory_events(root, clock=lambda: 9.0)
        self.assertIsNone(snapshot.error)
        self.assertEqual(str(root), snapshot.scope)
        self.assertEqual(5, snapshot.counters["oom_kill"])
        self.assertEqual(0, snapshot.counters["oom_group_kill"])
        self.assertEqual('max', snapshot.memory['memory.max'])
        self.assertEqual(12345, snapshot.memory['memory.peak'])
        self.assertIsNone(snapshot.memory['memory.current'])
        self.assertIn('memory.current', snapshot.memory_errors)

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
            (cgroup / "memory.events").write_text(
                "oom 1\noom_kill 2\noom_group_kill 0\n", encoding="ascii")
            resolved, error = process_cgroup(42, proc_root=proc)
            self.assertIsNone(error)
            self.assertEqual(cgroup, resolved)
            snapshot = read_process_memory_events(42, proc_root=proc, clock=lambda: 8.0)
        self.assertIsNone(snapshot.error)
        self.assertEqual(str(cgroup), snapshot.scope)
        self.assertEqual(2, snapshot.counters["oom_kill"])


# --- Source: test_process_runtime.py ---
import os

from pathlib import Path

import sys

import tempfile

import time

import unittest

from dispatcher_sdk import run_supervised_subprocess

from modport.evidence import workspace_lock
from modport.models import Budget, MigrationRequest
from modport.operations import MigrationOperations
from modport.skill_runtime import resolve_skill_inputs
from tests.support.stage_fakes import registry

class ProcessRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_native_workflow_engine_executes_triad_steps_without_legacy_receipts(self):
        ops = MigrationOperations(handlers=registry(), isolation_mode='thread')
        req = MigrationRequest(
            'demo_mod', 'https://example.invalid/demo.git', '1.21', '26.1',
            source_revision='a' * 40, workflow_mode='skill_generation', skill_kind='platform',
            budget=Budget(max_seconds=60),
        )
        run = ops.submit(req, run_dir=self.root / 'run', run_id='process')
        done = ops.execute(run)
        self.assertEqual('succeeded', done.status)
        self.assertFalse((self.root / 'run' / 'artifacts/executions').exists())

    def test_timeout_kills_external_writer_and_keeps_effect_uncertain(self):
        child_pid_file = self.root / 'child-pid'
        code = (
            "import os, time; from pathlib import Path; "
            f"Path({str(child_pid_file)!r}).write_text(str(os.getpid())); "
            "time.sleep(30)"
        )
        res = run_supervised_subprocess(
            [sys.executable, '-c', code],
            cwd=self.root,
            timeout_seconds=0.5,
            receipt_dir=self.root / 'receipts',
        )
        self.assertTrue(res.timed_out)
        self.assertTrue(res.reaped)
        self.assertEqual('reaped', res.reap_state)
        pid = int(child_pid_file.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        with workspace_lock(self.root, blocking=False):
            pass

    def test_skill_input_validation_fails_closed_on_missing_or_invalid_skill_kind(self):
        for bad_kind in ('', 'invalid_kind', None):
            with self.subTest(skill_kind=bad_kind):
                with self.assertRaises(ValueError):
                    resolve_skill_inputs({'workflow_mode': 'skill_generation', 'skill_kind': bad_kind})

if __name__ == '__main__':
    unittest.main()
