"""Artifact handoff, retention, verification workflow, handoff runtime, and evidence transport tests."""
from __future__ import annotations

# --- Source: test_artifact_handoff.py ---
import hashlib

import json

from pathlib import Path

import subprocess

import tempfile

import unittest

from unittest.mock import patch

import modport.artifact_handoff as artifact_handoff

from modport.artifact_handoff import (
    MAX_FILE_BYTES,
    install_handoff,
    prepare_handoff,
    validate_handoff,
)

from modport.evidence import atomic_json, file_digest

from modport.manifest import canonical_json

def git(directory: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(directory), *args],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()

class ArtifactHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.root = self.base / "old-run"
        self.worktree = self.root / "worktree"
        self.worktree.mkdir(parents=True)
        git(self.worktree, "init")
        git(self.worktree, "config", "user.name", "ModPort Test")
        git(self.worktree, "config", "user.email", "modport@example.invalid")
        (self.worktree / "build.gradle").write_text("plugins {}\n", encoding="utf-8")
        git(self.worktree, "add", "build.gradle")
        git(self.worktree, "commit", "-m", "source")
        self.source_commit = git(self.worktree, "rev-parse", "HEAD")
        (self.worktree / "src.txt").write_text("migrated\n", encoding="utf-8")
        git(self.worktree, "add", "src.txt")
        git(self.worktree, "commit", "-m", "target")
        self.target_commit = git(self.worktree, "rev-parse", "HEAD")
        self.request = {
            "source_repository": "https://example.invalid/mod.git",
            "source_revision": self.source_commit,
            "source_loader": "forge",
            "source_minecraft": "1.20.1",
            "target_loader": "neoforge",
            "target_minecraft": "1.21.1",
        }
        atomic_json(self.root / "run.json", {
            "run_id": "old-run-id",
            "logical_run_id": "logical-id",
            "request": self.request,
            "sdk_state_that_must_not_be_copied": {"attempts": [1, 2, 3]},
        })
        atomic_json(self.root / "artifacts/source.json", {
            "source_repository": self.request["source_repository"],
            "requested_revision": self.request["source_revision"],
            "source_commit": self.source_commit,
        })
        (self.root / "reports").mkdir()
        (self.root / "reports/latest.json").write_text('{"status":"unverified"}\n')

    def tearDown(self):
        self.temporary.cleanup()

    def prepare(self, paths=None):
        destination = self.base / "handoff"
        manifest = prepare_handoff(
            self.root,
            destination,
            paths or ["reports/latest.json"],
        )
        return destination, manifest

    def replace_bundle_from(self, handoff: Path, repository: Path) -> dict:
        replacement = self.base / (handoff.name + "-replacement.bundle")
        git(repository, "bundle", "create", str(replacement), "HEAD")
        (handoff / "repository.bundle").write_bytes(replacement.read_bytes())
        manifest_path = handoff / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["source"]["target_commit"] = git(repository, "rev-parse", "HEAD")
        manifest["repository_bundle"]["size"] = replacement.stat().st_size
        manifest["repository_bundle"]["sha256"] = file_digest(replacement)
        manifest.pop("manifest_sha256")
        manifest["manifest_sha256"] = hashlib.sha256(
            canonical_json(manifest).encode("utf-8")
        ).hexdigest()
        atomic_json(manifest_path, manifest)
        return manifest

    def test_prepare_and_install_bind_artifacts_and_both_commits(self):
        bundle, manifest = self.prepare()
        self.assertEqual("unverified", manifest["acceptance_status"])
        self.assertEqual(self.source_commit, manifest["source"]["source_commit"])
        self.assertEqual(self.target_commit, manifest["source"]["target_commit"])
        self.assertNotIn("sdk_state_that_must_not_be_copied", json.dumps(manifest))
        self.assertEqual(["reports/latest.json"], [item["source_path"] for item in manifest["artifacts"]])
        self.assertEqual(4, len(manifest["diagnostics"]))

        (self.base / "new-run").mkdir()
        installed = install_handoff(bundle, self.base / "new-run")
        self.assertEqual("unverified", installed["metadata"]["acceptance_status"])
        self.assertEqual(self.source_commit, installed["metadata"]["source_commit"])
        self.assertIn("artifact_handoff", installed["refs"])
        self.assertIn("handoff:reports/latest.json", installed["refs"])
        for reference in installed["refs"].values():
            target = self.base / "new-run" / reference["path"]
            self.assertEqual(reference["sha256"], file_digest(target))
        self.assertEqual(manifest, validate_handoff(self.base / "new-run/artifacts/handoff"))

        clone = self.base / "cloned.git"
        git(self.base, "clone", "--bare", str(bundle / "repository.bundle"), str(clone))
        for commit in (self.source_commit, self.target_commit):
            subprocess.run(
                ["git", "--git-dir", str(clone), "cat-file", "-e", commit + "^{commit}"],
                check=True,
            )

    def test_carried_contract_removes_only_its_missing_diagnostic(self):
        contract = self.root / "baseline/.modport/functional-contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}\n")
        _, manifest = self.prepare([
            "reports/latest.json",
            "baseline/.modport/functional-contract.json",
        ])
        self.assertNotIn("contract_not_carried", {item["code"] for item in manifest["diagnostics"]})
        self.assertEqual("unverified", manifest["acceptance_status"])

    def test_environment_lock_and_metadata_must_be_selected_together(self):
        lock = self.root / "artifacts/locked-manifest.json"
        metadata = self.root / "toolchains/neoforge-maven-metadata.xml"
        lock.write_text("{}\n", encoding="utf-8")
        metadata.parent.mkdir(parents=True)
        metadata.write_text("<metadata/>\n", encoding="utf-8")

        for name, selected, missing in (
            ("lock-only", ["artifacts/locked-manifest.json"], "toolchains/neoforge-maven-metadata.xml"),
            ("metadata-only", ["toolchains/neoforge-maven-metadata.xml"], "artifacts/locked-manifest.json"),
        ):
            output = self.base / name
            with self.subTest(selected=selected), self.assertRaisesRegex(
                    ValueError, "environment handoff must select.*" + missing.replace(".", r"\.")):
                prepare_handoff(self.root, output, selected)
            self.assertFalse(output.exists())

        _, manifest = self.prepare([
            "artifacts/locked-manifest.json",
            "toolchains/neoforge-maven-metadata.xml",
        ])
        self.assertEqual(
            ["artifacts/locked-manifest.json", "toolchains/neoforge-maven-metadata.xml"],
            [item["source_path"] for item in manifest["artifacts"]],
        )

        manifest_path = self.base / "handoff/manifest.json"
        metadata_entry = manifest["artifacts"].pop()
        (self.base / "handoff" / metadata_entry["path"]).unlink()
        manifest.pop("manifest_sha256")
        manifest["manifest_sha256"] = artifact_handoff._manifest_digest(manifest)
        atomic_json(manifest_path, manifest)
        with self.assertRaisesRegex(
                ValueError, "environment handoff must select.*neoforge-maven-metadata\\.xml"):
            validate_handoff(self.base / "handoff")

    def test_dirty_target_is_rejected_without_creating_output(self):
        (self.worktree / "uncommitted.txt").write_text("not committed")
        output = self.base / "handoff"
        with self.assertRaisesRegex(ValueError, "uncommitted changes"):
            prepare_handoff(self.root, output, ["reports/latest.json"])
        self.assertFalse(output.exists())

    def test_explicit_committed_head_handoff_excludes_dirty_target(self):
        (self.worktree / "src.txt").write_text("unaccepted edit\n")
        (self.worktree / "uncommitted.txt").write_text("unaccepted file\n")
        output = self.base / "committed-only"
        manifest = prepare_handoff(
            self.root, output, ["reports/latest.json"], committed_head_only=True)
        self.assertEqual(self.target_commit, manifest["source"]["target_commit"])
        self.assertEqual("committed_head_only",
                         manifest["source"]["worktree_selection"]["mode"])
        self.assertEqual(2, manifest["source"]["worktree_selection"]["excluded_status_entries"])
        self.assertIn("uncommitted_changes_excluded",
                      [item["code"] for item in manifest["diagnostics"]])
        installed_root = self.base / "committed-new-run"
        installed_root.mkdir()
        install_handoff(output, installed_root)
        checkout = self.base / "committed-checkout"
        subprocess.run(["git", "clone", str(output / "repository.bundle"), str(checkout)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertEqual("migrated\n", (checkout / "src.txt").read_text())
        self.assertFalse((checkout / "uncommitted.txt").exists())

    def test_committed_head_handoff_rejects_selected_worktree_and_hidden_index(self):
        (self.worktree / "src.txt").write_text("unaccepted edit\n")
        with self.assertRaisesRegex(ValueError, "cannot select worktree"):
            prepare_handoff(
                self.root, self.base / "selected-worktree", ["worktree/src.txt"],
                committed_head_only=True)
        git(self.worktree, "update-index", "--assume-unchanged", "build.gradle")
        with self.assertRaisesRegex(ValueError, "hidden index flag"):
            prepare_handoff(
                self.root, self.base / "hidden-committed", ["reports/latest.json"],
                committed_head_only=True)

    def test_hidden_worktree_change_is_rejected(self):
        git(self.worktree, "update-index", "--assume-unchanged", "build.gradle")
        (self.worktree / "build.gradle").write_text("hidden change\n")
        with self.assertRaisesRegex(ValueError, "hidden index flag"):
            prepare_handoff(self.root, self.base / "hidden", ["reports/latest.json"])

    def test_scheduler_and_database_payloads_are_rejected(self):
        for relative in ("input.json", "prepared.json", "rework-sources.json", "kernel.sqlite3"):
            path = self.root / "artifacts" / relative
            path.write_text("{}")
            with self.subTest(relative=relative):
                with self.assertRaisesRegex(ValueError, "scheduler/database"):
                    prepare_handoff(self.root, self.base / ("out-" + relative), ["artifacts/" + relative])
        with self.assertRaisesRegex(ValueError, "scheduler/database"):
            prepare_handoff(self.root, self.base / "git-metadata", ["worktree/.git"])

    def test_path_escape_and_symlink_are_rejected(self):
        outside = self.base / "outside.txt"
        outside.write_text("secret")
        (self.root / "reports/link.txt").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "contained relative"):
            prepare_handoff(self.root, self.base / "escape", ["../outside.txt"])
        with self.assertRaisesRegex(ValueError, "symlink"):
            prepare_handoff(self.root, self.base / "link", ["reports/link.txt"])

    def test_large_selected_file_is_rejected_before_copy(self):
        huge = self.root / "reports/huge.bin"
        with huge.open("wb") as stream:
            stream.truncate(MAX_FILE_BYTES + 1)
        with self.assertRaisesRegex(ValueError, "exceeds 64 MiB"):
            prepare_handoff(self.root, self.base / "large", ["reports/huge.bin"])
        self.assertFalse((self.base / "large").exists())

    def test_tampered_file_bundle_and_manifest_are_rejected(self):
        original, _ = self.prepare()
        cases = []
        for name in ("file", "bundle", "manifest"):
            copy = self.base / ("tampered-" + name)
            subprocess.run(["cp", "-a", str(original), str(copy)], check=True)
            cases.append((name, copy))
        (cases[0][1] / "files/reports/latest.json").write_text("changed")
        with (cases[1][1] / "repository.bundle").open("ab") as stream:
            stream.write(b"changed")
        manifest_path = cases[2][1] / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["source"]["run_id"] = "forged"
        manifest_path.write_text(json.dumps(manifest))
        for name, path in cases:
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "checksum|size"):
                validate_handoff(path)

    def test_self_consistent_bundle_with_unrelated_source_commit_is_rejected(self):
        handoff, _ = self.prepare()
        repository = self.base / "unrelated-repository"
        subprocess.run(["git", "clone", str(self.worktree), str(repository)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(repository, "config", "user.name", "ModPort Test")
        git(repository, "config", "user.email", "modport@example.invalid")
        git(repository, "checkout", "--orphan", "unrelated")
        git(repository, "rm", "-rf", ".")
        (repository / "unrelated.txt").write_text("orphan history\n")
        git(repository, "add", "unrelated.txt")
        git(repository, "commit", "-m", "unrelated root")
        unrelated = git(repository, "rev-parse", "HEAD")
        replacement = self.base / "replacement.bundle"
        git(repository, "bundle", "create", str(replacement), "--all")
        (handoff / "repository.bundle").write_bytes(replacement.read_bytes())

        manifest_path = handoff / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["source"]["source_commit"] = unrelated
        manifest["repository_bundle"]["size"] = replacement.stat().st_size
        manifest["repository_bundle"]["sha256"] = file_digest(replacement)
        manifest.pop("manifest_sha256")
        manifest["manifest_sha256"] = hashlib.sha256(
            canonical_json(manifest).encode("utf-8")
        ).hexdigest()
        atomic_json(manifest_path, manifest)

        with self.assertRaisesRegex(ValueError, "not an ancestor"):
            validate_handoff(handoff)

    def test_compressed_bundle_cannot_hide_oversize_checkout_blob(self):
        handoff, _ = self.prepare()
        repository = self.base / "blob-repository"
        subprocess.run(["git", "clone", str(self.worktree), str(repository)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(repository, "config", "user.name", "ModPort Test")
        git(repository, "config", "user.email", "modport@example.invalid")
        (repository / "compressed.bin").write_bytes(b"A" * (256 * 1024))
        git(repository, "add", "compressed.bin")
        git(repository, "commit", "-m", "highly compressible large blob")
        manifest = self.replace_bundle_from(handoff, repository)
        self.assertLess(manifest["repository_bundle"]["size"], 32 * 1024)

        with patch("modport.artifact_handoff.MAX_FILE_BYTES", 32 * 1024):
            with self.assertRaisesRegex(ValueError, "blob exceeding"):
                validate_handoff(handoff)

    def test_two_checkout_logical_size_and_combined_entry_limit_are_bounded(self):
        handoff, _ = self.prepare()
        repository = self.base / "logical-size-repository"
        subprocess.run(["git", "clone", str(self.worktree), str(repository)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(repository, "config", "user.name", "ModPort Test")
        git(repository, "config", "user.email", "modport@example.invalid")
        (repository / "logical.bin").write_bytes(b"B" * (64 * 1024))
        git(repository, "add", "logical.bin")
        git(repository, "commit", "-m", "compressed logical checkout")
        self.replace_bundle_from(handoff, repository)
        physical = sum(path.stat().st_size for path in handoff.rglob("*") if path.is_file())
        self.assertLess(physical + 100, 64 * 1024)
        with patch("modport.artifact_handoff.MAX_HANDOFF_BYTES", physical + 100):
            with self.assertRaisesRegex(ValueError, "checkouts exceed"):
                validate_handoff(handoff)

        with patch("modport.artifact_handoff.MAX_TREE_ENTRIES", 2):
            with self.assertRaisesRegex(ValueError, "trees exceed"):
                validate_handoff(handoff)

    def test_bundle_is_rehashed_after_tree_inspection(self):
        handoff, _ = self.prepare()
        original = artifact_handoff._tree_checkout_totals
        calls = 0

        def mutate_after_first_tree(*args, **kwargs):
            nonlocal calls
            result = original(*args, **kwargs)
            calls += 1
            if calls == 1:
                with (handoff / "repository.bundle").open("ab") as stream:
                    stream.write(b"changed during inspection")
            return result

        with patch("modport.artifact_handoff._tree_checkout_totals", side_effect=mutate_after_first_tree):
            with self.assertRaisesRegex(ValueError, "changed during tree verification"):
                validate_handoff(handoff)

    def test_provenance_replacement_during_prepare_is_rejected(self):
        for index, relative in enumerate(("run.json", "artifacts/source.json")):
            with self.subTest(relative=relative):
                target = self.root / relative
                original_bytes = target.read_bytes()
                output = self.base / f"provenance-race-{index}"
                copied = artifact_handoff._copy_selected
                changed = False

                def replace_after_copy(*args, **kwargs):
                    nonlocal changed
                    result = copied(*args, **kwargs)
                    if not changed:
                        changed = True
                        value = json.loads(original_bytes)
                        value["concurrent_replacement"] = relative
                        atomic_json(target, value)
                    return result

                try:
                    with patch("modport.artifact_handoff._copy_selected", side_effect=replace_after_copy):
                        with self.assertRaisesRegex(ValueError, "provenance changed"):
                            prepare_handoff(self.root, output, ["reports/latest.json"])
                    self.assertFalse(output.exists())
                finally:
                    target.write_bytes(original_bytes)

    def test_unlisted_files_and_symlinks_are_rejected(self):
        original, _ = self.prepare()
        extra = self.base / "extra"
        linked = self.base / "linked"
        subprocess.run(["cp", "-a", str(original), str(extra)], check=True)
        subprocess.run(["cp", "-a", str(original), str(linked)], check=True)
        (extra / "unlisted.txt").write_text("not in manifest")
        (linked / "escape").symlink_to(self.base / "outside")
        with self.assertRaisesRegex(ValueError, "contents differ"):
            validate_handoff(extra)
        with self.assertRaisesRegex(ValueError, "symlink"):
            validate_handoff(linked)

    def test_install_refuses_existing_destination(self):
        bundle, _ = self.prepare()
        run = self.base / "new-run"
        run.mkdir()
        install_handoff(bundle, run)
        with self.assertRaises(FileExistsError):
            install_handoff(bundle, run)

    def test_source_evidence_must_match_frozen_request(self):
        source = json.loads((self.root / "artifacts/source.json").read_text())
        source["source_repository"] = "https://example.invalid/other.git"
        atomic_json(self.root / "artifacts/source.json", source)
        with self.assertRaisesRegex(ValueError, "does not match frozen request"):
            prepare_handoff(self.root, self.base / "mismatch", ["reports/latest.json"])

    def test_selected_paths_are_explicit_and_duplicate_free(self):
        with self.assertRaisesRegex(ValueError, "non-empty list"):
            prepare_handoff(self.root, self.base / "empty", [])
        with self.assertRaisesRegex(ValueError, "duplicated"):
            prepare_handoff(
                self.root,
                self.base / "duplicate",
                ["reports/latest.json", "reports/latest.json"],
            )


# --- Source: test_artifact_retention.py ---
import json

import os

from pathlib import Path

import tempfile

import unittest

from unittest.mock import patch

from modport.artifact_retention import (
    ArtifactRetentionError,
    apply_retention,
    inspect_archived_artifact,
    inspect_retention_registry,
    plan_retention,
    restore_archived_artifact,
)

from modport.evidence import atomic_json, file_digest, workspace_lock

class ArtifactRetentionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "run"
        self.archive = self.base / "archive"
        self.root.mkdir()
        device = patch("modport.artifact_retention._device",
            side_effect=lambda path: 1 if Path(path).resolve() == self.root.resolve() else 2)
        device.start()
        self.addCleanup(device.stop)

    def chain(self, *segments):
        """Create headers from oldest to current."""
        continuations = self.root / "artifacts/continuations"
        for index, segment in enumerate(segments[:-1]):
            header = {"run_id": segment}
            if index:
                header["continuation"] = {"previous_run_id": segments[index - 1]}
            atomic_json(continuations / segment / "run.json", header)
        current = {"run_id": segments[-1]}
        if len(segments) > 1:
            current["continuation"] = {"previous_run_id": segments[-2]}
        atomic_json(self.root / "run.json", current)

    def write_old_details(self, segment, value=b"historical detail"):
        directory = self.root / "artifacts/continuations" / segment
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "prepared.json").write_bytes(value)
        (directory / "rework-sources.json").write_bytes(value + b"-sources")
        atomic_json(directory / "successor.json", {"next": "kept"})

    def audit_generation(self, name, marker):
        directory = self.root / "audit-report/.audit-generations" / name
        directory.mkdir(parents=True)
        artifacts = {}
        for filename in ("audit.html", "audit.json", "audit.csv", "audit.md"):
            path = directory / filename
            path.write_text(marker + filename)
            artifacts[filename] = {"sha256": file_digest(path), "size": path.stat().st_size}
        atomic_json(directory / "manifest.json", {
            "schema_version": 1, "generation": name, "artifacts": artifacts})
        return directory

    def test_chain_order_controls_retention_and_missing_settlement_blocks(self):
        self.chain("one", "two", "three", "four")
        self.write_old_details("one")
        # Deliberately make the oldest segment newest by mtime.
        os.utime(self.root / "artifacts/continuations/one/run.json", None)
        plan = plan_retention(self.root, keep_rounds=3)
        self.assertEqual(["four", "three", "two", "one"], plan["segment_chain"])
        self.assertEqual(2, len(plan["candidates"]))
        self.assertTrue(all(row["status"] == "blocked" for row in plan["candidates"]))
        self.assertTrue(all("settled-state" in row["blocked_reasons"][0]
                            for row in plan["candidates"]))

    def test_archive_preserves_chain_files_and_restores_verified_content(self):
        self.chain("one", "two", "three", "four")
        self.write_old_details("one")
        original = (self.root / "artifacts/continuations/one/prepared.json").read_bytes()
        plan = plan_retention(self.root, settled_segments={"one"})
        report = apply_retention(self.root, plan, self.archive)
        self.assertEqual([], report["errors"])
        self.assertEqual(2, len(report["archived"]))
        old = self.root / "artifacts/continuations/one"
        self.assertFalse((old / "prepared.json").exists())
        self.assertFalse((old / "rework-sources.json").exists())
        self.assertTrue((old / "run.json").is_file())
        self.assertTrue((old / "successor.json").is_file())
        index = inspect_retention_registry(self.root, verify_archives=True)
        relative = "artifacts/continuations/one/prepared.json"
        self.assertIn(relative, index["entries"])
        cold = inspect_archived_artifact(self.root, relative)
        self.assertEqual(relative, cold["relative_path"])
        self.assertTrue(Path(cold["archive_path"]).is_file())
        restored = restore_archived_artifact(self.root, relative)
        self.assertEqual(original, restored.read_bytes())

    def test_stale_plan_and_active_writer_never_release_source(self):
        self.chain("one", "two", "three", "four")
        self.write_old_details("one")
        plan = plan_retention(self.root, settled_segments={"one"})
        path = self.root / "artifacts/continuations/one/prepared.json"
        path.write_bytes(b"changed after planning")
        with self.assertRaisesRegex(ArtifactRetentionError, "stale"):
            apply_retention(self.root, plan, self.archive)
        self.assertTrue(path.exists())
        fresh = plan_retention(self.root, settled_segments={"one"})
        with workspace_lock(self.root):
            report = apply_retention(self.root, fresh, self.archive)
        self.assertIn("active writer", report["errors"][0]["reason"])
        self.assertTrue(path.exists())

    def test_symlink_hardlink_and_protected_paths_are_blocked(self):
        self.chain("one", "two", "three", "four")
        directory = self.root / "artifacts/continuations/one"
        (directory / "prepared.json").symlink_to(directory / "run.json")
        os.link(directory / "run.json", directory / "rework-sources.json")
        plan = plan_retention(self.root, settled_segments={"one"},
            protected_paths={"artifacts/continuations/one/prepared.json"})
        self.assertEqual(2, len(plan["candidates"]))
        reasons = " ".join(reason for row in plan["candidates"]
                           for reason in row["blocked_reasons"])
        self.assertIn("protected", reasons)
        self.assertIn("regular file", reasons)
        self.assertIn("hard links", reasons)
        with self.assertRaises(ArtifactRetentionError):
            plan_retention(self.root, protected_paths={"../escape"})

    def test_noncurrent_audit_generation_is_archived_as_a_complete_group(self):
        self.chain("current")
        old_name = "generation-" + "1" * 32
        current_name = "generation-" + "2" * 32
        old = self.audit_generation(old_name, "old-")
        current = self.audit_generation(current_name, "current-")
        report_dir = self.root / "audit-report"
        (report_dir / ".audit-current").symlink_to(
            f".audit-generations/{current_name}")
        (report_dir / ".audit-publish.lock").touch()
        plan = plan_retention(self.root)
        candidates = [row for row in plan["candidates"]
                      if row["kind"] == "audit_generation"]
        self.assertEqual([old_name], [row["generation"] for row in candidates])
        self.assertEqual("eligible", candidates[0]["status"])
        result = apply_retention(self.root, plan, self.archive)
        self.assertEqual([], result["errors"])
        self.assertFalse(old.exists())
        self.assertTrue(current.is_dir())
        self.assertEqual(5, len([row for row in result["archived"]
                                if row["id"].startswith("audit_generation:")]))

    def test_invalid_audit_pointer_protects_all_fallback_generations(self):
        self.chain("current")
        name = "generation-" + "3" * 32
        generation = self.audit_generation(name, "old-")
        report_dir = self.root / "audit-report"
        (report_dir / ".audit-current").symlink_to("bad-target")
        plan = plan_retention(self.root, settled_segments={"current"})
        candidate = next(row for row in plan["candidates"]
                         if row["kind"] == "audit_generation")
        self.assertEqual("blocked", candidate["status"])
        self.assertIn("fallback", candidate["blocked_reasons"][0])
        (report_dir / ".audit-publish.lock").touch()
        result = apply_retention(self.root, plan, self.archive)
        self.assertEqual([], result["archived"])
        self.assertTrue(generation.is_dir())

    def test_incomplete_old_audit_generation_is_blocked(self):
        self.chain("current")
        old_name = "generation-" + "4" * 32
        current_name = "generation-" + "5" * 32
        old = self.audit_generation(old_name, "old-")
        self.audit_generation(current_name, "current-")
        (old / "audit.csv").unlink()
        report_dir = self.root / "audit-report"
        (report_dir / ".audit-current").symlink_to(
            f".audit-generations/{current_name}")
        plan = plan_retention(self.root)
        candidate = next(row for row in plan["candidates"]
                         if row.get("generation") == old_name)
        self.assertEqual("blocked", candidate["status"])
        self.assertIn("complete", " ".join(candidate["blocked_reasons"]))

    def test_archive_must_be_on_an_independent_filesystem(self):
        self.chain("one", "two", "three", "four")
        self.write_old_details("one")
        plan = plan_retention(self.root, settled_segments={"one"})
        with patch("modport.artifact_retention._device", return_value=7):
            with self.assertRaisesRegex(ArtifactRetentionError, "filesystem"):
                apply_retention(self.root, plan, self.archive)

    def test_restore_refuses_corruption_and_different_existing_target(self):
        self.chain("one", "two", "three", "four")
        self.write_old_details("one")
        plan = plan_retention(self.root, settled_segments={"one"})
        result = apply_retention(self.root, plan, self.archive)
        self.assertEqual([], result["errors"])
        relative = "artifacts/continuations/one/prepared.json"
        target = self.root / relative
        target.write_bytes(b"different")
        with self.assertRaisesRegex(ArtifactRetentionError, "different data"):
            restore_archived_artifact(self.root, relative)
        target.unlink()
        record = inspect_retention_registry(self.root)["entries"][relative]
        archive = Path(record["archive_root"]) / record["locator"]
        archive.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ArtifactRetentionError, "compressed"):
            restore_archived_artifact(self.root, relative)

    def test_index_and_archive_parent_symlinks_are_rejected(self):
        self.chain("one", "two", "three", "four")
        self.write_old_details("one")
        plan = plan_retention(self.root, settled_segments={"one"})
        outside = self.base / "outside"
        outside.mkdir()
        (self.root / "artifacts/storage").symlink_to(outside)
        report = apply_retention(self.root, plan, self.archive)
        self.assertTrue(report["errors"])
        self.assertTrue((self.root / "artifacts/continuations/one/prepared.json").exists())
        self.assertFalse((outside / "retention-index.json").exists())

        (self.root / "artifacts/storage").unlink()
        archive = self.base / "archive-two"
        archive.mkdir()
        (archive / "objects").symlink_to(outside)
        report = apply_retention(self.root, plan, archive)
        self.assertTrue(report["errors"])
        self.assertTrue((self.root / "artifacts/continuations/one/prepared.json").exists())


# --- Source: test_artifact_verification.py ---
import json

from pathlib import Path

import tempfile

import unittest

from zipfile import ZipFile

from modport.artifact_verification import (
    _protected_tree,
    extract_binary,
    install_artifact_input,
    step_artifact_test_execute,
    step_artifact_test_report,
)
from modport.artifact_verification_policy import required_behavior_assessments
from modport.evidence import file_digest, verified_path
from modport.handlers import _verify_locked_artifacts, step_source
from modport.models import LockedManifest, MigrationRequest
from modport.operations import MigrationOperations
from modport.sdk_compat import open_sdk_state_readonly, sdk_state_db_path
from modport.workflow import ARTIFACT_VERIFICATION_STAGES, WORKFLOW_VERSION, agent_model_policy, compile_migration_workflow
from tests.support.builders import make_run_root, make_step_context
from tests.support.stage_fakes import registry

class ArtifactInputTests(unittest.TestCase):
    def test_package_receipt_binds_jar_bytes_and_target_commit(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            jar = root / 'artifacts' / 'delivered.jar'
            jar.parent.mkdir()
            jar.write_bytes(b'exact delivered binary')
            receipt = root / 'artifacts' / 'target-package-receipt.json'
            value = {'status':'passed','target_clean':True,'run_id':'old-run',
                     'target_commit':'a' * 40,'artifacts':[{'path':'worktree/build/libs/mod.jar',
                     'sha256':file_digest(jar),'size':jar.stat().st_size}]}
            receipt.write_text(json.dumps(value))
            manifest = {'source':{'run_id':'old-run','target_commit':'a' * 40},
                        'artifacts':[{'source_path':'artifacts/build/target-package-receipt.json'}]}
            refs = {'handoff:artifacts/build/target-package-receipt.json':
                    {'path':receipt.relative_to(root).as_posix(),'sha256':file_digest(receipt)},
                    'handoff:worktree/build/libs/mod.jar':
                    {'path':jar.relative_to(root).as_posix(),'sha256':file_digest(jar)}}
            installed = install_artifact_input(root,manifest,refs)
            identity = json.loads((root / installed['artifact_input']['path']).read_text())
            self.assertEqual(file_digest(jar),identity['jar_ref']['sha256'])
            value['target_commit'] = 'b' * 40
            receipt.write_text(json.dumps(value))
            refs['handoff:artifacts/build/target-package-receipt.json']['sha256'] = file_digest(receipt)
            with self.assertRaisesRegex(ValueError,'delivered candidate'):
                install_artifact_input(root,manifest,refs)

    def test_delivered_archive_cannot_escape_or_shadow_an_entry(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            jar = root / 'bad.jar'
            with ZipFile(jar,'w') as archive:
                archive.writestr('../outside.class',b'bad')
            with self.assertRaisesRegex(ValueError,'unsafe'):
                extract_binary(jar,root/'expanded')
            self.assertFalse((root/'outside.class').exists())

    def test_protected_tree_symlinks_and_missing_input_are_detected_before_execution(self):
        with tempfile.TemporaryDirectory() as raw:
            root, sha = make_run_root(Path(raw), run_id='art-exec-missing')
            ws = Path(raw) / 'tree-check'
            (ws / 'src').mkdir(parents=True)
            (ws / 'src/Mod.java').write_text('class Mod {}\n', encoding='utf-8')
            before = _protected_tree(ws)
            (ws / 'src/Mod.java').write_text('class Mod { int mutated; }\n', encoding='utf-8')
            self.assertNotEqual(before, _protected_tree(ws))
            link = ws / 'src/escape'
            link.symlink_to(ws / 'src/Mod.java')
            with self.assertRaisesRegex(ValueError, 'symlink'):
                _protected_tree(ws)
            link.unlink()

            ctx = make_step_context(root, ticket_id='artifact_test_execute', role='artifact_test_execute', base_sha=sha)
            with self.assertRaisesRegex(ValueError, 'artifact-input.json'):
                step_artifact_test_execute.fn(ctx, source={'mod_id': 'example'}, env={'minecraft_version': '1.21.1'})

    def test_artifact_test_execute_enforces_26_1_manifest_alignment_gates(self):
        import struct

        def minimal_class_bytes() -> bytes:
            cp = b"\x01\x00\x09pkg/Dummy\x07\x00\x01\x01\x00\x10java/lang/Object\x07\x00\x03"
            return struct.pack(">IHHH", 0xCAFEBABE, 0, 65, 5) + cp + struct.pack(">HHHHHHH", 0x0021, 2, 4, 0, 0, 0, 0)

        with tempfile.TemporaryDirectory() as raw:
            root, sha = make_run_root(Path(raw), run_id='verify-1')
            jar = root / 'artifacts' / 'bad.jar'
            jar.parent.mkdir(parents=True, exist_ok=True)
            with ZipFile(jar, 'w') as zf:
                zf.writestr('pkg/Dummy.class', minimal_class_bytes())
                zf.writestr(
                    'META-INF/mods.toml',
                    'modLoader="javafml"\nloaderVersion="[1,)"\nlicense="MIT"\n[[mods]]\nmodId="wrongmod"\nversion="1.0"\n',
                )
                zf.writestr('data/wrongmod/recipes/box.json', '{"type":"minecraft:crafting_shapeless"}')
            receipt = root / 'artifacts' / 'target-package-receipt.json'
            receipt.write_text(json.dumps({
                'status': 'passed',
                'target_clean': True,
                'run_id': 'old-run',
                'target_commit': 'a' * 40,
                'artifacts': [{
                    'path': 'worktree/build/libs/bad.jar',
                    'sha256': file_digest(jar),
                    'size': jar.stat().st_size,
                }],
            }))
            manifest = {
                'source': {'run_id': 'old-run', 'target_commit': 'a' * 40},
                'artifacts': [{'source_path': 'artifacts/build/target-package-receipt.json'}],
            }
            refs = {
                'handoff:artifacts/build/target-package-receipt.json': {
                    'path': receipt.relative_to(root).as_posix(),
                    'sha256': file_digest(receipt),
                },
                'handoff:worktree/build/libs/bad.jar': {
                    'path': jar.relative_to(root).as_posix(),
                    'sha256': file_digest(jar),
                },
            }
            install_artifact_input(root, manifest, refs)
            ctx = make_step_context(root, ticket_id='artifact_test_execute', role='artifact_test_execute', base_sha=sha)
            ok_probe = {'status': 'passed', 'process_executed': True, 'errors': [], 'runtime_registries': {}}
            with patch('modport.neoforge_probe.run_server_probe', return_value=ok_probe), \
                    patch('modport.neoforge_probe.run_client_probe', return_value=ok_probe):
                with self.assertRaisesRegex(RuntimeError, 'hard gates failed'):
                    step_artifact_test_execute.fn(ctx, source={'mod_id': 'example', 'target_minecraft': '26.1'}, env={'minecraft_version': '26.1'})
            alignment = json.loads((ctx.workspace / '.modport/out/manifest-alignment-report.json').read_text(encoding='utf-8'))
            self.assertEqual('failed', alignment['status'])


def _src3_git(directory: Path, *args: str) -> str:
    result = subprocess.run(['git', '-C', str(directory), *args], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


class ArtifactVerificationWorkflowTests(unittest.TestCase):

    def test_mode_compiles_to_a_sequential_non_migration_route(self):
        request = MigrationRequest('example', 'https://example.invalid/mod.git', '1.20.1', '1.21.1', workflow_mode='artifact_verification')
        definition = compile_migration_workflow(request).to_dict()
        self.assertEqual(WORKFLOW_VERSION, definition['workflow_version'])
        self.assertTrue(definition['progress_supervision_policy']['enabled'])
        self.assertEqual('modport.artifact_verification', definition['workflow_type'])
        expected_stages = list(ARTIFACT_VERIFICATION_STAGES)
        self.assertEqual(expected_stages, definition['main_stages'])
        self.assertEqual([], definition['early_stages'])
        self.assertEqual(dict(zip(expected_stages, expected_stages[1:])), definition['next_stage'])
        self.assertEqual('manifest_alignment', definition['validation_policy']['required_checks'][0])
        self.assertEqual('unverified', definition['validation_policy']['acceptance_status'])
        self.assertFalse(definition['validation_policy']['required_behavior_completion'])
        self.assertTrue(definition['validation_policy']['required_hard_gates'])
        self.assertEqual(('bailian/deepseek-v4-flash-0731', 'xhigh'), agent_model_policy(WORKFLOW_VERSION, 'contract_review'))
        stage_ids = {row['stage_id'] for row in definition['stages']}
        self.assertFalse({'migration_inventory', 'migration_plan', 'implementation', 'coder', 'target_build'} & stage_ids)

    def _prepare_handoff_package(self):
        fixture = ArtifactHandoffTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        original = MigrationRequest('example', 'https://example.invalid/mod.git', '1.20.1', '1.21.1', source_revision=fixture.source_commit)
        source_header = json.loads((fixture.root / 'run.json').read_text())
        source_header['request'] = original.to_dict()
        atomic_json(fixture.root / 'run.json', source_header)
        jar = fixture.worktree / 'build' / 'libs' / 'example.jar'
        jar.parent.mkdir(parents=True)
        jar.write_bytes(b'delivered-test-jar')
        _src3_git(fixture.worktree, 'add', 'build/libs/example.jar')
        _src3_git(fixture.worktree, 'commit', '-m', 'deliver target jar')
        target_commit = _src3_git(fixture.worktree, 'rev-parse', 'HEAD')
        receipt_path = fixture.root / 'artifacts' / 'target-package-receipt.json'
        atomic_json(receipt_path, {'status': 'passed', 'target_clean': True, 'run_id': 'old-run-id', 'target_commit': target_commit, 'artifacts': [{'path': 'worktree/build/libs/example.jar', 'sha256': file_digest(jar), 'size': jar.stat().st_size}]})
        package = fixture.base / 'artifact-verification-handoff'
        prepare_handoff(fixture.root, package, ['worktree/build/libs/example.jar', 'artifacts/target-package-receipt.json'])
        return (fixture, original, jar, target_commit, package)

    def test_public_sdk_submit_and_dispatch_use_only_the_handed_off_artifact_route(self):
        fixture, original, jar, target_commit, package = self._prepare_handoff_package()
        request = MigrationRequest(original.mod_id, original.source_repository, original.source_minecraft, original.target_minecraft, source_revision=original.source_revision, workflow_mode='artifact_verification')
        run_root = fixture.base / 'artifact-verification-run'
        operations = MigrationOperations(handlers=registry(), isolation_mode='thread')
        submitted = operations.submit(request, run_dir=run_root, run_id='artifact-check', artifact_handoff=package)
        header = submitted.snapshot['input']
        self.assertEqual('artifact_verification', header['request']['workflow_mode'])
        self.assertEqual('unverified', header['artifact_handoff']['acceptance_status'])
        artifact_input = header['initial_refs']['artifact_input']
        descriptor = json.loads(verified_path(run_root, artifact_input).read_text())
        self.assertEqual(target_commit, descriptor['target_commit'])
        self.assertEqual(file_digest(jar), descriptor['jar_ref']['sha256'])
        completed = operations.execute(submitted)
        self.assertEqual('succeeded', completed.status)
        application = completed.snapshot['application_state']
        self.assertEqual('unverified', application['acceptance_status'])
        self.assertEqual(set(ARTIFACT_VERIFICATION_STAGES), set(completed.snapshot['tasks']))
        self.assertFalse({'migration_inventory', 'migration_plan', 'implementation', 'coder', 'target_build'} & set(completed.snapshot['tasks']))

    def test_failed_required_target_case_settles_failed(self):
        from dispatcher_sdk.workflows import Decision
        fixture, original, _jar, _target_commit, package = self._prepare_handoff_package()
        request = MigrationRequest(original.mod_id, original.source_repository, original.source_minecraft, original.target_minecraft, source_revision=original.source_revision, workflow_mode='artifact_verification')
        run_root = fixture.base / 'artifact-verification-fail-run'
        operations = MigrationOperations(
            handlers=registry(
                raise_stage='artifact_test_execute',
                raise_message='manifest_alignment_failed',
                overrides={'supervisor': lambda *_a, **_kw: Decision.abort('manifest_alignment_failed')},
            ),
            isolation_mode='thread',
        )
        submitted = operations.submit(request, run_dir=run_root, run_id='artifact-fail-check', artifact_handoff=package)
        completed = operations.execute(submitted)
        self.assertEqual('failed', completed.status)
        self.assertEqual('unverified', completed.snapshot['application_state']['acceptance_status'])


from dataclasses import replace

class HandoffRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = ArtifactHandoffTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.request = MigrationRequest(
            'example', 'https://example.invalid/mod.git', '1.20.1', '1.21.1',
            source_revision=self.fixture.source_commit)
        header = json.loads((self.fixture.root / 'run.json').read_text())
        header['request'] = self.request.to_dict()
        atomic_json(self.fixture.root / 'run.json', header)
        self.package = self.fixture.base / 'package'
        prepare_handoff(self.fixture.root, self.package, ['reports/latest.json'])
        self.root = self.fixture.base / 'fresh'
        self.ops = MigrationOperations(handlers=registry(), isolation_mode='thread')

    def submit(self):
        return self.ops.submit(self.request, run_dir=self.root, run_id='fresh',
                               artifact_handoff=self.package)

    def test_new_schema_three_run_has_no_inherited_scheduler_history(self):
        run = self.submit()
        self.assertEqual('fresh', run.snapshot['run_id'])
        self.assertGreaterEqual(run.snapshot['revision'], 1)
        self.assertEqual({}, run.snapshot['tasks'])
        self.assertEqual(0, run.snapshot['application_state']['agent_assignments'])
        self.assertEqual({}, run.snapshot['application_state']['effective_tasks'])
        header = run.snapshot['input']
        self.assertIsNone(header.get('parent_run_id'))
        self.assertEqual('unverified', header['artifact_handoff']['acceptance_status'])
        self.assertNotIn('locked_manifest', header['initial_refs'])
        self.assertIn('handoff:reports/latest.json', header['initial_refs'])
        db = open_sdk_state_readonly(sdk_state_db_path(self.root))
        try:
            self.assertEqual([('fresh',)], [tuple(r) for r in db.execute('select run_id from wf_runs').fetchall()])
        finally:
            db.close()

    def test_source_reconstructs_target_checkout_from_bundle_without_remote_clone(self):
        run = self.submit()
        ctx = make_step_context(self.root, ticket_id='source', role='source')
        out = step_source.fn(ctx, {'request': self.request.to_dict(), 'workflow_mode': 'migration'})
        self.assertEqual(self.fixture.source_commit, out['source_commit'])
        self.assertEqual('migrated\n', (ctx.workspace / 'src.txt').read_text(encoding='utf-8'))
        source = json.loads((self.root / 'artifacts/source.json').read_text(encoding='utf-8'))
        self.assertEqual(self.request.source_repository, source['source_repository'])
        self.assertEqual(self.fixture.target_commit, source['imported_commit'])
        self.assertFalse(source['artifact_handoff']['scheduler_history_imported'])
        del run

    def test_request_mismatch_rejected_before_creating_new_root(self):
        for request in (replace(self.request, target_minecraft='9.9'),
                        replace(self.request, source_revision=self.fixture.target_commit)):
            with self.assertRaisesRegex(ValueError, 'artifact handoff'):
                self.ops.submit(request, run_dir=self.root, artifact_handoff=self.package)
            self.assertFalse(self.root.exists())

    def test_installed_evidence_tampering_rejected_before_checkout(self):
        self.submit()
        (self.root / 'artifacts/handoff/files/reports/latest.json').write_text('tampered', encoding='utf-8')
        ctx = make_step_context(self.root, ticket_id='source', role='source')
        with self.assertRaisesRegex(ValueError, 'checksum|size'):
            step_source.fn(ctx, {'request': self.request.to_dict(), 'workflow_mode': 'migration'})

    def test_parent_scheduler_cannot_be_combined_with_artifact_import(self):
        with self.assertRaisesRegex(ValueError, 'scheduler parent|parent'):
            self.ops.submit(self.request, run_dir=self.root, parent=object(), artifact_handoff=self.package)
        self.assertFalse(self.root.exists())


from tempfile import TemporaryDirectory

class ObservationTransportTests(unittest.TestCase):
    def test_current_observation_does_not_require_retired_approval_fields(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            artifacts = root / 'artifacts'
            artifacts.mkdir()
            java = root / 'toolchains/gradle-cache/jdks/current/bin/java'
            java.parent.mkdir(parents=True)
            java.touch()
            request = MigrationRequest('example', 'https://example.invalid/repo.git',
                                       '1.20.1', '26.1.2')
            manifest = LockedManifest(request, '26.1.2.106', source_commit='original-source',
                                      java_toolchain={'executable': 'jdks/current/bin/java'})
            (artifacts / 'locked-manifest.json').write_text(json.dumps(manifest.to_dict()))
            (artifacts / 'source.json').write_text(json.dumps({'source_commit': 'original-source'}))
            observation = artifacts / 'functional-contract-observation.json'
            observation.write_text(json.dumps({
                'acceptance_status': 'unverified',
                'review': {'verdict': 'rejected', 'findings': ['missing behavior coverage']},
                'baseline_verification': {'status': 'failed', 'outputs': {'case_results': {}}},
                'contract': {'behaviors': [{
                    'id': 'world.entry', 'source_evidence': 'src/World.java:1',
                    'preconditions': ['client started'], 'action': ['enter a world'],
                    'assertions': ['player exists'], 'side': 'client',
                    'test_mapping': ['world.entry'],
                }]},
            }))
            ref = {'path': observation.relative_to(root).as_posix(),
                   'sha256': 'host-supplied-reference'}
            with patch('modport.build_environment._resolve_artifact_ref',
                       return_value=(observation, ref)):
                result = _verify_locked_artifacts(
                    root, None, rubric={'rubric_id': 'modport-default', 'rubric_version': 1}, contract_ref=ref)
            self.assertEqual('host-supplied-reference', result['contract_lock_sha256'])
            without_contract = _verify_locked_artifacts(
                root, None, rubric={'rubric_id': 'modport-default', 'rubric_version': 1}, contract_ref=None)
            self.assertIn('manifest_sha256', without_contract)
            self.assertNotIn('contract_lock_sha256', without_contract)

class ReportOutcomeTests(unittest.TestCase):
    def test_failed_skipped_or_missing_witness_cannot_be_reported_completed(self):
        for problem in ('skipped', 'failed', 'missing_witness', None):
            with self.subTest(problem=problem), TemporaryDirectory() as directory:
                root = Path(directory)
                contract = {'test_evidence': {'world.entry': {'evidence_kind': 'runtime'}},
                    'behaviors': [{'assertion_contracts': [{'assertion_id': 'player.exists',
                        'test_ids': ['world.entry']}]}]}
                target = {'status': 'completed', 'outputs': {
                    'process_executed': True,
                    'case_results': {'world.entry': {'status': 'passed', 'test_outcome': 'passed'}},
                    'assertion_results': {'player.exists': {'status': 'passed'}},
                    'evidence_records': {'world.entry': {
                        'evidence_kind': 'runtime', 'path': '.modport/evidence/world.entry.json'}}}}
                if problem in ('skipped', 'failed'):
                    target['outputs']['case_results']['world.entry'].update(
                        status=problem, test_outcome=problem)
                    target['outputs']['assertion_results']['player.exists']['status'] = 'unverified'
                if problem == 'missing_witness':
                    target['outputs']['evidence_records'] = {}
                atomic_json(root / 'lock.json', {'contract': contract, 'uncovered_assertion_ids': []})
                effective = {
                    'artifact_test_execute': target,
                    'target_contract_freeze': {'outputs': {'artifact_refs': {
                        'functional_contract_lock': {'path': 'lock.json'}}}},
                }
                assessed = required_behavior_assessments(
                    {'workflow_version': WORKFLOW_VERSION, 'validation_policy': {'scope': 'artifact_verification', 'required_behavior_completion': True}},
                    root,
                    effective,
                )
                expected = 'passed' if problem is None else 'failed'
                self.assertEqual(expected, assessed['target']['status'])

                run_root, sha = make_run_root(root / 'step-run', run_id='rep-step')
                ctx = make_step_context(
                    run_root,
                    ticket_id='artifact_test_report',
                    role='artifact_test_report',
                    base_sha=sha,
                    input_artifacts={
                        'manifest_alignment': (json.dumps({'status': expected}), '.modport/in/manifest-alignment-report.json'),
                        'server_probe_report': (json.dumps({'status': expected}), '.modport/in/neoforge-server-probe-report.json'),
                        'client_probe_report': (json.dumps({'status': expected}), '.modport/in/neoforge-client-probe-report.json'),
                    },
                )
                if problem is None:
                    res = step_artifact_test_report.fn(
                        ctx,
                        executed={'alignment_status': 'passed', 'server_probe_status': 'passed', 'client_probe_status': 'passed'},
                        source={'mod_id': 'example'},
                        env={'minecraft_version': '1.21.1'},
                    )
                    self.assertEqual('passed', res['status'])
                else:
                    with self.assertRaisesRegex(RuntimeError, 'hard gates failed'):
                        step_artifact_test_report.fn(
                            ctx,
                            executed={'alignment_status': 'failed', 'server_probe_status': 'passed', 'client_probe_status': 'passed'},
                            source={'mod_id': 'example'},
                            env={'minecraft_version': '1.21.1'},
                        )
                report = json.loads((run_root / 'artifacts/artifact-verification-report.json').read_text(encoding='utf-8'))
                self.assertEqual(expected, report['hard_gates_status'])
                self.assertEqual('unverified', report['acceptance_status'])

if __name__ == '__main__':
    unittest.main()
