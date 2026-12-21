"""Unit tests for the single host-local atomic resource primitive (atomic_resource.py)."""

from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from modport.atomic_resource import (
    atomic_publish_dir,
    atomic_publish_file,
    ensure_host_dir,
    freeze_readonly_tree,
    hold_flock,
    read_bounded_json,
    safe_host_path,
    snapshot_tree_stat,
    sweep_stale_stagings,
)


class AtomicResourcePrimitiveTests(unittest.TestCase):
    def test_safe_host_helpers_bounded_json_and_exclusive_file_publish(self) -> None:
        with TemporaryDirectory() as tmp:
            root = ensure_host_dir(Path(tmp) / "host-dir")
            self.assertEqual(root, safe_host_path(root))
            with self.assertRaisesRegex(ValueError, "parent traversal"):
                safe_host_path("a/../b")
            dest = root / "created-once.json"
            atomic_publish_file(dest, '{"v": 1}\n', overwrite=False)
            self.assertEqual({"v": 1}, read_bounded_json(dest))
            with self.assertRaises(FileExistsError):
                atomic_publish_file(dest, '{"v": 2}\n', overwrite=False)
            stats_before = snapshot_tree_stat(root)
            self.assertIn("created-once.json", stats_before)
            freeze_readonly_tree(root)
            self.assertEqual(0o555, root.stat().st_mode & 0o777)
            os.chmod(root, 0o700)
    def test_atomic_publish_file_validation_and_clean_rollback(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "config.json"
            atomic_publish_file(dest, '{"ok": true}\n')
            self.assertEqual('{"ok": true}\n', dest.read_text(encoding="utf-8"))

            def _bad_validator(candidate: Path) -> None:
                if "broken" in candidate.read_text(encoding="utf-8"):
                    raise ValueError("structural validation failed")

            with self.assertRaisesRegex(ValueError, "structural validation failed"):
                atomic_publish_file(dest, "broken-payload", validator=_bad_validator)

            self.assertEqual('{"ok": true}\n', dest.read_text(encoding="utf-8"))
            leftovers = [p.name for p in root.iterdir() if p.name.startswith(".tmp-")]
            self.assertEqual([], leftovers)

            # Write-only / non-owner-readable modes (e.g. 0o200) still fsync and publish cleanly
            wo_dest = root / "writeonly.bin"
            atomic_publish_file(wo_dest, b"payload", mode=0o200)
            if os.name != "nt":
                self.assertEqual(0o200, wo_dest.lstat().st_mode & 0o777)
            os.chmod(wo_dest, 0o600)
            self.assertEqual(b"payload", wo_dest.read_bytes())

            # win_rmtree(..., ignore_errors=False) raises on pass-2 failure even after 0o000 subdir retry walk
            if os.name != "nt":
                from modport.platform_files import win_rmtree

                outer = root / "locked-parent"
                unremovable = outer / "target"
                (unremovable / "zero").mkdir(parents=True)
                (unremovable / "zero" / "item.bin").write_bytes(b"x")
                os.chmod(unremovable / "zero", 0o000)
                os.chmod(outer, 0o500)
                try:
                    if os.geteuid() != 0 or not os.access(outer, os.W_OK):
                        with self.assertRaises(PermissionError):
                            win_rmtree(unremovable, ignore_errors=False)
                        self.assertTrue(unremovable.exists())
                finally:
                    os.chmod(outer, 0o700)
                    if (unremovable / "zero").exists():
                        os.chmod(unremovable / "zero", 0o700)

    def test_atomic_publish_dir_idempotency_and_readonly_staging_cleanup(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "cache-entry"
            builds = []

            def _build_ok(staging: Path) -> None:
                builds.append(staging.name)
                sub = staging / "modules-2"
                sub.mkdir()
                f = sub / "artifact.jar"
                f.write_bytes(b"jar-bytes")
                os.chmod(f, 0o400)

            def _validate_ok(staging: Path) -> None:
                if not (staging / "modules-2" / "artifact.jar").is_file():
                    raise ValueError("missing artifact.jar")

            published = atomic_publish_dir(
                dest,
                _build_ok,
                validator=_validate_ok,
                ready_check=lambda d: (d / "modules-2" / "artifact.jar").is_file(),
            )
            self.assertEqual(dest.resolve(), published)
            self.assertEqual(1, len(builds))

            # Second call hits idempotent ready_check under lock without invoking builder again
            atomic_publish_dir(
                dest,
                _build_ok,
                validator=_validate_ok,
                ready_check=lambda d: (d / "modules-2" / "artifact.jar").is_file(),
            )
            self.assertEqual(1, len(builds))

            # Failing build with read-only files and nested locked directories in staging cleans up completely
            bad_dest = root / "bad-entry"
            ext_ro = root / "outside-readonly"
            ext_ro.mkdir()
            (ext_ro / "keep.txt").write_text("do-not-delete", encoding="utf-8")
            os.chmod(ext_ro, 0o500)

            def _build_fail(staging: Path) -> None:
                ro = staging / "readonly.bin"
                ro.write_bytes(b"partial")
                os.chmod(ro, 0o400)
                nested = staging / "locked_sub" / "deep"
                nested.mkdir(parents=True)
                deep_file = nested / "deep.bin"
                deep_file.write_bytes(b"deep")
                os.chmod(deep_file, 0o400)
                os.chmod(nested, 0o500)
                os.chmod(staging / "locked_sub", 0o000)
                if os.name != "nt":
                    (staging / "ext_link").symlink_to(ext_ro)
                os.chmod(staging, 0o500)

            try:
                with self.assertRaisesRegex(ValueError, "corrupt"):
                    atomic_publish_dir(
                        bad_dest,
                        _build_fail,
                        validator=lambda _s: (_ for _ in ()).throw(ValueError("corrupt")),
                    )
                self.assertFalse(bad_dest.exists())
                stagings = [p.name for p in root.iterdir() if p.name.startswith(".staging-")]
                self.assertEqual([], stagings)
                self.assertEqual(0o500, ext_ro.lstat().st_mode & 0o777)
                self.assertTrue((ext_ro / "keep.txt").is_file())
            finally:
                os.chmod(ext_ro, 0o700)

    def test_sweep_stale_stagings_protects_locked_builders_and_reclaims_dead_ones(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            active_staging = root / ".staging-live_res-11111111111111111111111111111111"
            dead_staging = root / ".staging-dead_res-22222222222222222222222222222222"
            recent_staging = root / ".staging-recent_res-33333333333333333333333333333333"
            for d in (active_staging, dead_staging, recent_staging):
                d.mkdir()
                (d / "data.txt").write_text("x", encoding="utf-8")

            old_ts = time.time() - 120.0
            os.utime(active_staging, (old_ts, old_ts))
            os.utime(dead_staging, (old_ts, old_ts))

            active_lock = root / ".live_res.lock"
            dead_lock = root / ".dead_res.lock"
            dead_lock.touch()

            with hold_flock(active_lock, blocking=True) as held:
                self.assertTrue(held)
                reclaimed = sweep_stale_stagings(root, grace_seconds=30.0)
                self.assertEqual([dead_staging.resolve()], reclaimed)
                self.assertTrue(active_staging.exists())
                self.assertFalse(dead_staging.exists())
                self.assertTrue(recent_staging.exists())


if __name__ == "__main__":
    unittest.main()
