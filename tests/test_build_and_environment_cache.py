"""Build preparation, dependency assembly/caching, shared Java/Gradle caches, and CoW tests."""
from __future__ import annotations

# --- Source: test_build_preparation.py ---
from dataclasses import replace

from hashlib import sha256

import json

from pathlib import Path

import subprocess

import tempfile

import unittest

from unittest.mock import patch

from modport import Budget, LockedManifest, MigrationRequest

from modport.build_preparation import (
    BuildPreparationIntegrityError,
    StaleBuildPreparationPlan,
    UnsupportedBuildLayout,
    apply_build_preparation,
    authenticate_target_config,
    draft_build_preparation,
    revert_build_preparation,
)

def git(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=Fixture",
         "-c", "user.email=fixture@example.invalid", *arguments],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()

class BuildPreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.worktree = self.root / "worktree"
        self.mdk = self.root / "toolchains" / "mdk"
        self.worktree.mkdir()
        self.mdk.mkdir(parents=True)
        git(self.worktree, "init")
        (self.worktree / "Example.java").write_text("final class Example {}\n", encoding="utf-8")
        git(self.worktree, "add", ".")
        git(self.worktree, "commit", "-m", "source")
        self.contents = {
            "build.gradle": "plugins { id 'net.neoforged.moddev' version '2.0.99' }\n",
            "settings.gradle": "pluginManagement { repositories { gradlePluginPortal() } }\n",
            "gradle.properties": "org.gradle.jvmargs=-Xmx2G\n",
            "gradle/wrapper/gradle-wrapper.properties": (
                "distributionUrl=https\\://services.gradle.org/distributions/gradle-9.1-bin.zip\n"
            ),
            "src/main/templates/META-INF/neoforge.mods.toml": "modLoader=\"javafml\"\n",
            "gradlew": "#!/bin/sh\nexec gradle \"$@\"\n",
            "gradlew.bat": "@echo off\r\ngradle %*\r\n",
        }
        self.binary_contents = {
            "gradle/wrapper/gradle-wrapper.jar": b"PK\x03\x04locked-wrapper-fixture\x00",
        }
        checksums = {}
        for relative, text in self.contents.items():
            path = self.mdk / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            checksums[f"mdk:{relative}"] = sha256(text.encode()).hexdigest()
        for relative, data in self.binary_contents.items():
            path = self.mdk / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            checksums[f"mdk:{relative}"] = sha256(data).hexdigest()
        request = MigrationRequest(
            "example", "https://example.invalid/source.git", "1.20.1", "1.21.1",
            budget=Budget(max_seconds=30),
        )
        self.manifest = LockedManifest(
            request, "21.1.77", source_commit=git(self.worktree, "rev-parse", "HEAD"),
            mdk_repository="https://github.com/neoforged/MDK-1.21-ModDevGradle.git",
            mdk_commit="a" * 40, checksums=checksums,
        )

    def install_exact_mdk(self) -> None:
        for relative, text in self.contents.items():
            path = self.worktree / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
        for relative, data in self.binary_contents.items():
            path = self.worktree / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    def test_missing_exact_files_plan_apply_idempotently_and_revert(self):
        plan = draft_build_preparation(self.root, self.worktree, self.manifest)
        self.assertTrue(plan.supported, plan.diagnostics)
        expected_paths = set(self.contents) | set(self.binary_contents)
        self.assertEqual(expected_paths, {change.path for change in plan.changes})
        report = plan.to_dict()
        self.assertNotIn(str(self.root), json.dumps(report))
        self.assertFalse(report["acceptance_evidence"])
        self.assertIn("source-template", " ".join(report["remaining_scope"]))

        result = apply_build_preparation(self.root, self.worktree, self.manifest, plan)
        self.assertEqual("applied", result.state)
        for relative, text in self.contents.items():
            self.assertEqual(text.encode(), (self.worktree / relative).read_bytes())
        for relative, data in self.binary_contents.items():
            self.assertEqual(data, (self.worktree / relative).read_bytes())
        repeated = apply_build_preparation(self.root, self.worktree, self.manifest, plan)
        self.assertEqual("already_applied", repeated.state)
        self.assertEqual(0, repeated.applied_changes)

        reverted = revert_build_preparation(self.root, self.worktree, self.manifest, plan)
        self.assertEqual("reverted", reverted.state)
        self.assertTrue(all(not (self.worktree / relative).exists()
                            for relative in expected_paths))

    def test_exact_committed_configuration_authenticates_candidate_and_marker(self):
        plan = draft_build_preparation(self.root, self.worktree, self.manifest)
        apply_build_preparation(self.root, self.worktree, self.manifest, plan)
        git(self.worktree, "add", ".")
        git(self.worktree, "commit", "-m", "add locked MDK skeleton")
        marker = authenticate_target_config(self.worktree, self.manifest, self.mdk)
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), marker.candidate_identity)
        self.assertEqual(set(self.contents) | set(self.binary_contents),
                         {item.path for item in marker.files})
        self.assertEqual({"neo_version": self.manifest.neoforge_version},
                         dict(marker.required_gradle_properties))
        self.assertEqual(marker, authenticate_target_config(
            self.worktree, self.manifest, self.mdk, marker.to_dict()))
        forged = marker.to_dict()
        forged["candidate_identity"]["value"] = "0" * 40
        with self.assertRaises(StaleBuildPreparationPlan):
            authenticate_target_config(self.worktree, self.manifest, self.mdk, forged)

    def test_comment_or_wrong_plugin_version_never_authenticates(self):
        self.install_exact_mdk()
        build = self.worktree / "build.gradle"
        for index, content in enumerate((
            "// id 'net.neoforged.moddev' version '2.0.99'\nplugins { id 'java' }\n",
            "plugins { id 'net.neoforged.moddev' version '0.0.1' }\n",
        )):
            with self.subTest(index=index):
                build.write_text(content, encoding="utf-8")
                git(self.worktree, "add", ".")
                git(self.worktree, "commit", "-m", f"unsupported build {index}")
                with self.assertRaises(UnsupportedBuildLayout):
                    authenticate_target_config(self.worktree, self.manifest, self.mdk)

    def test_custom_gradle_is_unsupported_and_never_overwritten(self):
        custom = "plugins { id 'java' }\ndependencies { implementation('custom:library:1') }\n"
        (self.worktree / "build.gradle").write_text(custom, encoding="utf-8")
        git(self.worktree, "add", "build.gradle")
        git(self.worktree, "commit", "-m", "custom build")
        plan = draft_build_preparation(self.root, self.worktree, self.manifest)
        self.assertFalse(plan.supported)
        self.assertEqual((), plan.changes)
        row = next(item for item in plan.draft if item["path"] == "build.gradle")
        self.assertEqual("manual_merge_required", row["action"])
        self.assertEqual("locked_source_template_absent", row["reason"])
        with self.assertRaises(UnsupportedBuildLayout):
            apply_build_preparation(self.root, self.worktree, self.manifest, plan)
        self.assertEqual(custom, (self.worktree / "build.gradle").read_text(encoding="utf-8"))
        with self.assertRaises(UnsupportedBuildLayout):
            authenticate_target_config(self.worktree, self.manifest, self.mdk)

    def test_kotlin_or_multimodule_layout_is_report_only(self):
        path = self.worktree / "module" / "build.gradle.kts"
        path.parent.mkdir()
        path.write_text("plugins { java }\n", encoding="utf-8")
        git(self.worktree, "add", ".")
        git(self.worktree, "commit", "-m", "multi project")
        plan = draft_build_preparation(self.root, self.worktree, self.manifest)
        self.assertFalse(plan.supported)
        self.assertEqual((), plan.changes)
        self.assertTrue(any("module/build.gradle.kts" in item for item in plan.diagnostics))

    def test_ordinary_mod_descriptor_is_not_a_gradle_layout_ambiguity(self):
        descriptor = self.worktree / "src/main/resources/META-INF/neoforge.mods.toml"
        descriptor.parent.mkdir(parents=True)
        descriptor.write_text('modLoader="javafml"\n', encoding="utf-8")
        git(self.worktree, "add", ".")
        git(self.worktree, "commit", "-m", "add mod descriptor")
        plan = draft_build_preparation(self.root, self.worktree, self.manifest)
        self.assertTrue(plan.supported, plan.diagnostics)
        self.assertFalse(any(descriptor.name in item for item in plan.diagnostics))

    def test_locked_mdk_hash_mismatch_fails_before_candidate_write(self):
        bad = replace(self.manifest, checksums={
            **dict(self.manifest.checksums), "mdk:build.gradle": "0" * 64,
        })
        with self.assertRaisesRegex(BuildPreparationIntegrityError, "SHA-256 mismatch"):
            draft_build_preparation(self.root, self.worktree, bad)
        self.assertFalse((self.worktree / "build.gradle").exists())

    def test_missing_wrapper_lock_is_an_unsupported_draft(self):
        checksums = dict(self.manifest.checksums)
        del checksums["mdk:gradle/wrapper/gradle-wrapper.jar"]
        plan = draft_build_preparation(
            self.root, self.worktree, replace(self.manifest, checksums=checksums)
        )
        self.assertFalse(plan.supported)
        self.assertEqual((), plan.changes)
        self.assertTrue(any("gradle-wrapper.jar" in item for item in plan.diagnostics))

    def test_mdk_changed_after_plan_is_rejected_before_apply(self):
        plan = draft_build_preparation(self.root, self.worktree, self.manifest)
        (self.mdk / "build.gradle").write_text("tampered\n", encoding="utf-8")
        with self.assertRaises(BuildPreparationIntegrityError):
            apply_build_preparation(self.root, self.worktree, self.manifest, plan)
        self.assertFalse((self.worktree / "build.gradle").exists())

    def test_apply_rebuilds_private_payload_from_authenticated_mdk(self):
        plan = draft_build_preparation(self.root, self.worktree, self.manifest)
        first, *remaining = plan.changes
        forged = replace(
            plan,
            changes=(replace(first, _after=b"forged by caller\n"), *remaining),
        )
        apply_build_preparation(self.root, self.worktree, self.manifest, forged)
        self.assertEqual(
            (self.mdk / first.path).read_bytes(),
            (self.worktree / first.path).read_bytes(),
        )

    def test_directory_fsync_failure_removes_linked_file_and_keeps_candidate_clean(self):
        plan = draft_build_preparation(self.root, self.worktree, self.manifest)
        expected_paths = {change.path for change in plan.changes}
        with patch("modport.build_preparation.os.fsync",
                   side_effect=[None, OSError("injected directory fsync failure")]):
            with self.assertRaisesRegex(OSError, "injected directory fsync failure"):
                apply_build_preparation(self.root, self.worktree, self.manifest, plan)
        self.assertEqual("", git(self.worktree, "status", "--porcelain", "--untracked-files=all"))
        self.assertTrue(all(not (self.worktree / relative).exists()
                            for relative in expected_paths))

    def test_empty_addition_plan_and_revert_preserve_original_head(self):
        self.install_exact_mdk()
        git(self.worktree, "add", ".")
        git(self.worktree, "commit", "-m", "exact MDK configuration")
        original = git(self.worktree, "rev-parse", "HEAD")
        plan = draft_build_preparation(self.root, self.worktree, self.manifest)
        self.assertTrue(plan.supported)
        self.assertEqual((), plan.changes)
        applied = apply_build_preparation(self.root, self.worktree, self.manifest, plan)
        self.assertEqual(0, applied.applied_changes)
        reverted = revert_build_preparation(self.root, self.worktree, self.manifest, plan)
        self.assertEqual(0, reverted.applied_changes)
        self.assertEqual(original, git(self.worktree, "rev-parse", "HEAD"))

    def test_candidate_identity_change_rejects_apply(self):
        plan = draft_build_preparation(self.root, self.worktree, self.manifest)
        (self.worktree / "note.txt").write_text("changed\n", encoding="utf-8")
        git(self.worktree, "add", "note.txt")
        git(self.worktree, "commit", "-m", "new candidate")
        with self.assertRaisesRegex(StaleBuildPreparationPlan, "candidate identity"):
            apply_build_preparation(self.root, self.worktree, self.manifest, plan)


# --- Source: test_dependency_assembly.py ---
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from dispatcher_sdk.workflows import GitMergeConflictError
from modport.development import step_development_integrate
from tests.support.builders import make_run_root, make_step_context

class DependencyAssemblyTests(unittest.TestCase):

    def test_git_store_merges_ordered_units_and_detects_conflicts_and_owned_path_violations(self):
        with tempfile.TemporaryDirectory() as raw:
            root, base_sha = make_run_root(
                Path(raw),
                run_id='dep-asm',
                files={'src/A.java': 'class A { int a = 0; }\n', 'src/B.java': 'class B { int b = 0; }\n'},
            )
            tasks = [
                {'id': 'u1', 'dependencies': [], 'owned_paths': ['src/A.java']},
                {'id': 'u2', 'dependencies': ['u1'], 'owned_paths': ['src/B.java']},
            ]
            ctx = make_step_context(
                root,
                ticket_id='development_integrate',
                role='development_integrate',
                base_sha=base_sha,
                input_artifacts={
                    'implementation_manifest': (json.dumps({'tasks': tasks}), '.modport/in/implementation-manifest.json'),
                },
            )
            c1 = ctx.git.commit_synthetic(base_sha=base_sha, files={'src/A.java': 'class A { int a = 1; }\n'}, ticket_id='u1', rev=1)
            c2 = ctx.git.commit_synthetic(base_sha=c1.head_sha, files={'src/B.java': 'class B { int b = 2; }\n'}, ticket_id='u2', rev=1)
            s1 = SimpleNamespace(data={'unit': 'u1', 'touched_files': ['src/A.java']}, git_commit=c1)
            s2 = SimpleNamespace(data={'unit': 'u2', 'touched_files': ['src/B.java']}, git_commit=c2)
            out = step_development_integrate.fn(ctx, impl={'tasks': tasks}, coders=[s2, s1], units=['u1', 'u2'], base=base_sha)
            self.assertEqual(['u1', 'u2'], out['integrated_units'])
            self.assertIn('int a = 1;', (ctx.workspace / 'src/A.java').read_text(encoding='utf-8'))
            self.assertIn('int b = 2;', (ctx.workspace / 'src/B.java').read_text(encoding='utf-8'))

            # Conflicting commits against base_sha raise GitMergeConflictError in GitStore.merge_commits
            conflict_a = ctx.git.commit_synthetic(base_sha=base_sha, files={'src/A.java': 'class A { int a = 99; }\n'}, ticket_id='ca', rev=1)
            with self.assertRaises(GitMergeConflictError):
                ctx.git.merge_commits(base_sha, [c1.head_sha, conflict_a.head_sha])


# --- Source: test_dependency_build.py ---
from hashlib import sha256

import json

from pathlib import Path

import tempfile

import unittest

from unittest.mock import patch

from modport.cli import _request, parser

from modport.dependency_build import dependency_mounts, prepare_dependency_seed, gradle_failure_kind

from modport.dependency_cache import publish_artifact

from modport.handlers import _sandboxed_build_command

class DependencyBuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = self.root / "shared"
        self.source = self.root / "original.jar"
        self.source.write_bytes(b"original pinned jar bytes")
        self.record = publish_artifact(self.store, "test.group:library:1.0", self.source,
            sha256(self.source.read_bytes()).hexdigest(), "https://mirror.example/library.jar",
            no_transitive_dependencies=True)

    def run_seed(self, name):
        root = self.root / name
        (root / "artifacts").mkdir(parents=True)
        refs = prepare_dependency_seed(self.store, root)
        (root / "run.json").write_text(json.dumps({"initial_refs": refs,
            "request": {"dependency_cache": str(self.store)}}))
        return root

    def test_two_runs_reuse_independent_frozen_copies_without_network(self):
        with patch("urllib.request.build_opener", side_effect=AssertionError("unexpected download")):
            first = self.run_seed("first")
            second = self.run_seed("second")
        relative = self.record["jar"]["path"]
        first_jar = first / "artifacts/dependency-repository" / relative
        second_jar = second / "artifacts/dependency-repository" / relative
        self.assertEqual(first_jar.read_bytes(), second_jar.read_bytes())
        self.assertNotEqual(first_jar.stat().st_ino, second_jar.stat().st_ino)
        self.assertNotEqual(first_jar.stat().st_ino, (self.store / relative).stat().st_ino)
        (self.store / relative).write_bytes(b"bad shared storage")
        # The snapshot remains usable even if shared state is later corrupted.
        mounts, _ = dependency_mounts(first, ["bash", "/workspace/gradlew", "build"])
        self.assertTrue(mounts)
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.run_seed("third")

    def test_all_gradle_phases_get_read_only_seed_and_private_cache(self):
        root = self.run_seed("run")
        workspace = root / "worktree"
        workspace.mkdir()
        caches = ("gradle-cache", "baseline-gradle-cache", "target-gradle-cache",
                  "baseline-contract-gradle-cache", "acceptance-gradle-cache",
                  "acceptance-contract-gradle-cache", "acceptance-client-gradle-cache",
                  "independent-test-gradle-cache")
        with patch("modport.handlers.shutil.which", return_value="/usr/bin/bwrap"):
            for cache in caches:
                with self.subTest(cache=cache):
                    args = _sandboxed_build_command(root, workspace,
                        ["bash", "/workspace/gradlew", "--no-daemon", "build"], cache_name=cache)
                    pos = args.index("/modport-dependencies")
                    self.assertEqual("--ro-bind", args[pos - 2])
                    self.assertNotIn(str(self.store), args)
                    self.assertIn(str(root / "toolchains" / cache), args)
                    self.assertIn("/modport-dependency.init.gradle", args[args.index("--chdir"):])

    def test_client_launcher_receives_init_flag_at_gradle_boundary(self):
        root = self.run_seed("run")
        mounts, args = dependency_mounts(root, ["python3", "-I", "/modport-support/launch.py",
            "--timeout", "30", "--", "bash", "/workspace/gradlew", "runClient"])
        self.assertTrue(mounts)
        offset = args.index("/workspace/gradlew")
        self.assertEqual(args[offset + 1:offset + 3], ["--init-script", "/modport-dependency.init.gradle"])
        self.assertNotIn("--init-script", args[:offset])

    def test_tampered_manifest_script_or_jar_is_rejected_before_launch(self):
        for name, relative in (("manifest", "manifest.json"), ("jar", self.record["jar"]["path"]),
                               ("script", None)):
            with self.subTest(name=name):
                root = self.run_seed(name)
                path = root / ("artifacts/dependency-repository.init.gradle" if relative is None
                               else "artifacts/dependency-repository/" + relative)
                path.write_bytes(path.read_bytes() + b"tampered")
                with self.assertRaisesRegex(RuntimeError, "validation failed"):
                    dependency_mounts(root, ["bash", "/workspace/gradlew", "build"])

    def test_configured_seed_cannot_silently_disappear(self):
        root = self.run_seed("run")
        (root / "run.json").write_text(json.dumps({"request": {"dependency_cache": str(self.store)}}))
        with self.assertRaisesRegex(RuntimeError, "not frozen"):
            dependency_mounts(root, ["bash", "/workspace/gradlew", "build"])

    def test_empty_store_needs_no_network_or_mount(self):
        root = self.root / "empty-run"
        (root / "artifacts").mkdir(parents=True)
        refs = prepare_dependency_seed(self.root / "missing", root)
        (root / "run.json").write_text(json.dumps({"initial_refs": refs}))
        args = ["bash", "/workspace/gradlew", "build"]
        self.assertEqual(([], args), dependency_mounts(root, args))
        self.assertFalse((self.root / "missing").exists())

    def test_cli_freezes_shared_location_and_has_explicit_opt_out(self):
        base = ["compile", "--mod-id", "example", "--source-repository", "https://example.invalid/mod.git",
                "--source-revision", "a" * 40, "--source-minecraft", "1.20.1",
                "--target-minecraft", "26.1.2", "--output-root", "/tmp/cache-test/runs"]
        with patch.dict("os.environ", {}, clear=True):
            request = _request(parser().parse_args(base))
            self.assertEqual("/tmp/cache-test/dependency-cache", request.dependency_cache)
            self.assertIsNone(_request(parser().parse_args(base + ["--no-dependency-cache"])).dependency_cache)
        with self.assertRaises(ValueError):
            type(request).from_mapping({**request.to_dict(), "dependency_cache": "../shared"}).validate()

    def test_transport_errors_remain_distinct_from_compiler_errors(self):
        self.assertEqual("dependency_rate_limited", gradle_failure_kind(
            "Could not GET 'https://mirror/file.pom'. Received status code 429 from server: Too Many Requests"))
        self.assertEqual("dependency_resolution_failed", gradle_failure_kind(
            "Could not resolve all files for configuration ':compileClasspath'. java.net.UnknownHostException: mirror.example"))
        self.assertEqual("gradle_failed", gradle_failure_kind(
            "Could not resolve all files for configuration ':compileClasspath'. No matching variant was found."))
        self.assertEqual("gradle_failed", gradle_failure_kind("Thing.java:32: error: cannot find symbol"))

    def test_transport_stops_repair_but_incompatible_variant_does_not(self):
        self.assertEqual(
            "gradle_failed",
            gradle_failure_kind(
                "Could not resolve all files for configuration ':compileClasspath'. No matching variant was found."
            ),
        )
        self.assertEqual(
            "dependency_rate_limited",
            gradle_failure_kind("Received status code 429 from server: Too Many Requests"),
        )
        self.assertEqual(
            "dependency_resolution_failed",
            gradle_failure_kind("Could not resolve all files for configuration ':compileClasspath'. Connection timed out"),
        )


# --- Source: test_dependency_cache.py ---
import hashlib

from pathlib import Path

import tempfile

import unittest

from unittest.mock import patch

import urllib.error

from modport.dependency_cache import (
    fetch_artifact, publish_artifact, snapshot_repository, verify_repository, verify_store,
)

class DependencyCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = self.root / "store"
        self.source = self.root / "source.jar"
        self.source.write_bytes(b"pinned artifact")
        self.digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.coordinate = "org.example:library:1.2.3"
        self.url = "https://example.org/library.jar"

    def publish(self, **kwargs):
        return publish_artifact(self.store, self.coordinate, self.source, self.digest,
                                self.url, no_transitive_dependencies=True, **kwargs)

    def test_publication_snapshot_and_independent_bytes(self):
        record = self.publish()
        snapshot = self.root / "snapshot"
        manifest = snapshot_repository(self.store, snapshot)
        self.assertEqual(verify_repository(snapshot), manifest)
        original = self.store / record["jar"]["path"]
        copied = snapshot / record["jar"]["path"]
        self.assertNotEqual(original.stat().st_ino, copied.stat().st_ino)
        copied.write_bytes(b"changed")
        self.assertEqual(original.read_bytes(), b"pinned artifact")
        with self.assertRaises(ValueError):
            verify_repository(snapshot)

    def test_conflict_does_not_mutate(self):
        record = self.publish()
        self.source.write_bytes(b"different")
        self.digest = hashlib.sha256(b"different").hexdigest()
        with self.assertRaisesRegex(ValueError, "conflict"):
            self.publish()
        self.assertEqual((self.store / record["jar"]["path"]).read_bytes(), b"pinned artifact")

    def test_bad_hash_and_implicit_pom_rejected(self):
        with self.assertRaises(ValueError):
            publish_artifact(self.store, self.coordinate, self.source, self.digest, self.url)
        self.digest = "0" * 64
        with self.assertRaises(ValueError):
            self.publish()
        self.assertFalse(self.store.exists())

    def test_original_pom_preserved(self):
        pom = self.root / "original.pom"
        pom.write_bytes(b"<project><dependencies><dependency>original</dependency></dependencies></project>")
        record = publish_artifact(self.store, self.coordinate, self.source, self.digest, self.url,
                                  pom_source=pom, pom_sha256=hashlib.sha256(pom.read_bytes()).hexdigest(),
                                  pom_url="https://example.org/library.pom")
        snapshot_repository(self.store, self.root / "snapshot")
        self.assertEqual((self.store / record["pom"]["path"]).read_bytes(), pom.read_bytes())

    def test_absent_store_empty_snapshot_without_creation(self):
        snapshot = self.root / "snapshot"
        self.assertEqual(snapshot_repository(self.store, snapshot)["artifacts"], {})
        self.assertFalse(self.store.exists())
        verify_repository(snapshot)

    def test_reuse_checks_snapshot_and_current_store(self):
        self.publish()
        snapshot = self.root / "snapshot"
        first = snapshot_repository(self.store, snapshot)
        self.assertEqual(snapshot_repository(self.store, snapshot), first)
        (snapshot / "extra").write_text("extra")
        with self.assertRaises(ValueError):
            snapshot_repository(self.store, snapshot)

    def test_symlinks_and_coordinate_traversal_rejected(self):
        link = self.root / "link"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            snapshot_repository(link / "store", self.root / "snapshot")
        self.coordinate = "org.example:../escape:1"
        with self.assertRaises(ValueError):
            self.publish()
        self.coordinate = "org.example:library:1.2.3"
        self.source.unlink()
        self.source.symlink_to("/etc/hosts")
        with self.assertRaises(ValueError):
            self.publish()

    def test_manifest_artifact_symlink_rejected(self):
        record = self.publish()
        snapshot = self.root / "snapshot"
        snapshot_repository(self.store, snapshot)
        copied = snapshot / record["jar"]["path"]
        copied.unlink()
        copied.symlink_to(self.source)
        with self.assertRaises(ValueError):
            verify_repository(snapshot)

    def test_cache_hit_does_not_use_network(self):
        self.publish()
        with patch("modport.dependency_cache.urllib.request.build_opener") as opener:
            fetch_artifact(self.store, self.coordinate, self.url, self.digest, no_transitive_dependencies=True)
            opener.assert_not_called()

    def test_unsafe_urls_rejected_before_network(self):
        for url in ("http://example.org/a", "https://user:secret@example.org/a", "https://example.org/a#fragment"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                fetch_artifact(self.store, self.coordinate, url, self.digest, no_transitive_dependencies=True)

    def test_long_retry_after_aborts_without_early_retry(self):
        error = urllib.error.HTTPError(self.url, 429, "slow down", {"Retry-After": "120"}, None)
        with patch("modport.dependency_cache.urllib.request.build_opener") as factory, patch("modport.dependency_cache.time.sleep") as sleep:
            factory.return_value.open.side_effect = error
            with self.assertRaisesRegex(ValueError, "bounded wait"):
                fetch_artifact(self.store, self.coordinate, self.url, self.digest, no_transitive_dependencies=True)
            self.assertEqual(factory.return_value.open.call_count, 1)
            sleep.assert_not_called()

    def test_transient_failure_has_at_most_three_retries(self):
        error = urllib.error.HTTPError(self.url, 503, "busy", {}, None)
        with patch("modport.dependency_cache.urllib.request.build_opener") as factory, patch("modport.dependency_cache.time.sleep") as sleep:
            factory.return_value.open.side_effect = error
            with self.assertRaises(urllib.error.HTTPError):
                fetch_artifact(self.store, self.coordinate, self.url, self.digest, no_transitive_dependencies=True)
            self.assertEqual(factory.return_value.open.call_count, 4)
            self.assertEqual(sleep.call_count, 3)

    def test_original_pom_conflict_is_immutable(self):
        original = self.publish()
        pom = self.root / "other.pom"
        pom.write_bytes(b"<project/>")
        with self.assertRaisesRegex(ValueError, "conflict"):
            publish_artifact(self.store, self.coordinate, self.source, self.digest, self.url,
                             pom_source=pom, pom_sha256=hashlib.sha256(pom.read_bytes()).hexdigest(),
                             pom_url="https://example.org/a.pom")
        self.assertEqual(self.publish(), original)

    def test_fetch_success_then_offline_hit(self):
        from unittest.mock import MagicMock
        response = MagicMock()
        response.__enter__.return_value = response
        response.geturl.return_value = self.url
        response.read.return_value = self.source.read_bytes()
        with patch("modport.dependency_cache.urllib.request.build_opener") as factory:
            factory.return_value.open.return_value = response
            record = fetch_artifact(self.store, self.coordinate, self.url, self.digest,
                                    no_transitive_dependencies=True)
            factory.return_value.open.assert_called_once()
        with patch("modport.dependency_cache.urllib.request.build_opener", side_effect=AssertionError("network on hit")):
            self.assertEqual(fetch_artifact(self.store, self.coordinate, self.url, self.digest,
                                           no_transitive_dependencies=True)["artifact"], record["artifact"])

    def test_retry_after_is_respected(self):
        from unittest.mock import MagicMock
        response = MagicMock()
        response.__enter__.return_value = response
        response.geturl.return_value = self.url
        response.read.return_value = self.source.read_bytes()
        error = urllib.error.HTTPError(self.url, 429, "busy", {"Retry-After": "7"}, None)
        with patch("modport.dependency_cache.urllib.request.build_opener") as factory, patch("modport.dependency_cache.time.sleep") as sleep:
            factory.return_value.open.side_effect = [error, response]
            fetch_artifact(self.store, self.coordinate, self.url, self.digest,
                           no_transitive_dependencies=True)
            sleep.assert_called_once_with(7.0)

    def test_verify_store_allows_locks_but_rejects_untracked_content(self):
        self.publish()
        self.assertIn(self.coordinate, verify_store(self.store)["artifacts"])
        (self.store / "repository" / "extra.jar").write_bytes(b"untracked")
        with self.assertRaises(ValueError):
            verify_store(self.store)

    def test_lock_wait_is_bounded(self):
        with patch("modport.dependency_cache.fcntl.flock", side_effect=BlockingIOError), patch("modport.dependency_cache.LOCK_TIMEOUT_SECONDS", 0):
            with self.assertRaises(TimeoutError):
                self.publish()


# --- Source: test_dependency_symbols.py ---
from hashlib import sha256

from pathlib import Path

import shutil

import subprocess

import struct

import tempfile

import unittest

from unittest.mock import patch

import zipfile

from modport.dependency_symbols import class_declarations, index_jar, index_frozen_dependencies

class DependencySymbolTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_real_class_declarations_and_digest_are_read_without_execution(self):
        javac = shutil.which('javac')
        self.assertIsNotNone(javac, 'supported verification environment requires javac')
        source = self.root / 'Declaration.java'
        source.write_text('public class Declaration<T> { public int value; '
                          'public String call(int x) { return "x"; } }')
        compiled = subprocess.run([javac, '-proc:none', str(source)],
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(0, compiled.returncode, compiled.stderr)
        jar = self.root / 'artifact.jar'
        with zipfile.ZipFile(jar, 'w') as archive:
            archive.write(self.root / 'Declaration.class', 'Declaration.class')
        digest = sha256(jar.read_bytes()).hexdigest()
        index = index_jar(jar, digest)
        row = index['classes'][0]
        self.assertEqual('Declaration', row['name'])
        self.assertEqual('java/lang/Object', row['superclass'])
        self.assertEqual('I', row['fields'][0]['descriptor'])
        self.assertIn('(I)Ljava/lang/String;', [item['descriptor'] for item in row['methods']])
        self.assertTrue(index['declarations_complete'])
        self.assertFalse(index['effective_classpath_verified'])
        with self.assertRaises(ValueError):
            index_jar(jar, '0' * 64)

    def test_missing_seed_is_uncovered_not_valid_zero_classpath(self):
        result = index_frozen_dependencies(self.root, {})
        self.assertEqual({}, result['artifacts'])
        self.assertTrue(result['diagnostics'])
        self.assertFalse(result['effective_classpath_verified'])

    def test_malformed_and_symlinked_inputs_are_not_accepted(self):
        with self.assertRaises(ValueError):
            class_declarations(b'\xca\xfe\xba\xbe')
        jar = self.root / 'artifact.jar'
        with zipfile.ZipFile(jar, 'w') as archive:
            archive.writestr('Bad.class', b'bad')
        result = index_jar(jar, sha256(jar.read_bytes()).hexdigest())
        self.assertFalse(result['declarations_complete'])
        self.assertTrue(result['diagnostics'])
        linked = self.root / 'linked.jar'
        linked.symlink_to(jar)
        with self.assertRaises(ValueError):
            index_jar(linked, sha256(jar.read_bytes()).hexdigest())

    def test_expansion_limit_reports_incomplete(self):
        jar = self.root / 'artifact.jar'
        with zipfile.ZipFile(jar, 'w') as archive:
            archive.writestr('TooLarge.class', b'x' * 100)
        with patch('modport.dependency_symbols.MAX_CLASS_BYTES', 50):
            result = index_jar(jar, sha256(jar.read_bytes()).hexdigest())
        self.assertFalse(result['declarations_complete'])
        self.assertEqual([], result['classes'])

    def test_reused_long_constants_are_bounded_before_result_expansion(self):
        def utf8(text):
            data = text.encode()
            return b'\x01' + struct.pack('>H', len(data)) + data
        pool = (utf8('Example') + b'\x07\x00\x01' + utf8('field')
                + utf8('L' + 'x' * 1024 + ';') + utf8('java/lang/Object') + b'\x07\x00\x05')
        data = (struct.pack('>IHHH', 0xCAFEBABE, 0, 61, 7) + pool
                + struct.pack('>HHHHH', 0x21, 2, 6, 0, 100)
                + struct.pack('>HHHH', 1, 3, 4, 0) * 100 + b'\x00\x00\x00\x00')
        with self.assertRaisesRegex(ValueError, 'declaration text limit'):
            class_declarations(data)


# --- Source: test_environment_build_cache.py ---
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Barrier, Event
import unittest
from unittest.mock import patch
import modport.environment_build_cache as environment_build_cache
from modport.environment_build_cache import EnvironmentBuildCache, gradle_cache_compatibility
MDK_URL = 'https://github.com/example/MDK.git'
NEOFORGE_VERSION = '26.1.2.106'

def _src5_git(path: Path, *args: str) -> str:
    result = subprocess.run(['git', '-C', str(path), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', *args], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()

class EnvironmentBuildCacheTests(unittest.TestCase):

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.cache = EnvironmentBuildCache(self.root / 'host-cache')
        self.checkout = self.root / 'mdk-source'
        self.checkout.mkdir()
        subprocess.run(['git', 'init', str(self.checkout)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (self.checkout / 'build.gradle').write_text("plugins { id 'java' }\n", encoding='utf-8')
        _src5_git(self.checkout, 'add', 'build.gradle')
        _src5_git(self.checkout, 'commit', '-m', 'fixture MDK')
        _src5_git(self.checkout, 'remote', 'add', 'origin', MDK_URL)
        self.mdk_commit = _src5_git(self.checkout, 'rev-parse', 'HEAD')

    def gradle_tree(self, label='seed') -> Path:
        modules = self.root / label / 'caches' / 'modules-2'
        artifact = modules / 'files-2.1' / 'org.example' / 'library' / '1.0' / 'abc' / 'library-1.0.jar'
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b'immutable dependency bytes')
        metadata = modules / 'metadata-2.107' / 'descriptors' / 'org.example' / 'library' / '1.0' / 'descriptor.bin'
        metadata.parent.mkdir(parents=True)
        metadata.write_bytes(b'gradle module descriptor')
        (modules / 'gc.properties').write_text('discard', encoding='utf-8')
        (modules / 'metadata-2.107' / 'metadata.lock').write_text('discard', encoding='utf-8')
        return modules

    def publish_gradle(self, modules: Path, *, version='9.1.0', target=NEOFORGE_VERSION):
        return self.cache.publish_gradle_modules(modules, version, mdk_repository=MDK_URL, mdk_commit=self.mdk_commit, neoforge_version=target, mdk_bootstrap_succeeded=True)

    def test_gradle_cache_compatibility_families_and_unknown_versions(self):
        self.assertEqual(gradle_cache_compatibility('8.10.2'), 'modules-2-metadata-2.106')
        self.assertEqual(gradle_cache_compatibility('8.11.0'), 'modules-2-metadata-2.107')
        self.assertEqual(gradle_cache_compatibility('9.1.0'), 'modules-2-metadata-2.107')
        self.assertNotEqual(gradle_cache_compatibility('8.10.2'), gradle_cache_compatibility('8.11.0'))
        for version in ('8.10.3', '9.9.0', '9.1-rc-1', '10.0.0', 'not-a-version'):
            with self.subTest(version=version), self.assertRaises(ValueError):
                gradle_cache_compatibility(version)

    def test_exact_mdk_bundle_materializes_without_alternates_or_shared_objects(self):
        record = self.cache.publish_mdk_bundle(self.checkout, MDK_URL, self.mdk_commit)
        self.assertEqual(record['commit'], self.mdk_commit)
        self.assertEqual(record['repository'], MDK_URL)
        bundle = self.root / 'host-cache' / 'mdk-bundles' / record['cache_key'] / 'mdk.bundle'
        self.assertEqual(hashlib.sha256(bundle.read_bytes()).hexdigest(), record['bundle_sha256'])
        destination = self.root / 'run' / 'toolchains' / 'mdk'
        materialized = self.cache.materialize_mdk(MDK_URL, self.mdk_commit, destination)
        self.assertEqual(materialized['materialized_path'], str(destination))
        self.assertEqual(_src5_git(destination, 'rev-parse', 'HEAD'), self.mdk_commit)
        self.assertEqual(_src5_git(destination, 'remote', 'get-url', 'origin'), MDK_URL)
        self.assertEqual(_src5_git(destination, 'status', '--porcelain'), '')
        self.assertFalse((destination / '.git' / 'objects' / 'info' / 'alternates').exists())
        cache_inodes = {(entry.stat().st_dev, entry.stat().st_ino) for entry in (destination / '.git' / 'objects').rglob('*') if entry.is_file()}
        source_inodes = {(entry.stat().st_dev, entry.stat().st_ino) for entry in (self.checkout / '.git' / 'objects').rglob('*') if entry.is_file()}
        self.assertFalse(cache_inodes & source_inodes)
        self.assertTrue(self.cache.materialize_mdk(MDK_URL, self.mdk_commit, destination))

    def test_try_materialize_only_returns_none_for_a_missing_seed(self):
        cold_cache = EnvironmentBuildCache(self.root / 'cold-cache')
        destination = self.root / 'cold-run' / 'mdk'
        self.assertIsNone(cold_cache.try_materialize_mdk(MDK_URL, self.mdk_commit, destination))
        self.cache.publish_mdk_bundle(self.checkout, MDK_URL, self.mdk_commit)
        record = self.cache.publish_mdk_bundle(self.checkout, MDK_URL, self.mdk_commit)
        bundle = self.root / 'host-cache' / 'mdk-bundles' / record['cache_key'] / 'mdk.bundle'
        bundle.chmod(420)
        bundle.write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.cache.try_materialize_mdk(MDK_URL, self.mdk_commit, destination)

    def test_mdk_source_identity_dirty_checkout_and_bundle_tampering_fail_closed(self):
        with self.assertRaisesRegex(ValueError, 'origin'):
            self.cache.publish_mdk_bundle(self.checkout, 'https://example.invalid/wrong.git', self.mdk_commit)
        (self.checkout / 'untracked.txt').write_text('dirty', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'clean'):
            self.cache.publish_mdk_bundle(self.checkout, MDK_URL, self.mdk_commit)
        (self.checkout / 'untracked.txt').unlink()
        record = self.cache.publish_mdk_bundle(self.checkout, MDK_URL, self.mdk_commit)
        bundle = self.root / 'host-cache' / 'mdk-bundles' / record['cache_key'] / 'mdk.bundle'
        bundle.chmod(420)
        bundle.write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.cache.materialize_mdk(MDK_URL, self.mdk_commit, self.root / 'bad-checkout')

    def test_concurrent_mdk_publication_is_idempotent(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.cache.publish_mdk_bundle(self.checkout, MDK_URL, self.mdk_commit), range(2)))
        self.assertEqual(results[0]['cache_key'], results[1]['cache_key'])
        self.assertEqual(results[0]['bundle_sha256'], results[1]['bundle_sha256'])

    def test_shallow_mdk_checkout_can_seed_a_self_contained_bundle(self):
        full = self.root / 'full-history'
        full.mkdir()
        subprocess.run(['git', 'init', str(full)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (full / 'build.gradle').write_text("plugins { id 'java' }\n", encoding='utf-8')
        _src5_git(full, 'add', 'build.gradle')
        _src5_git(full, 'commit', '-m', 'old MDK')
        (full / 'build.gradle').write_text("plugins { id 'java-library' }\n", encoding='utf-8')
        _src5_git(full, 'add', 'build.gradle')
        _src5_git(full, 'commit', '-m', 'current MDK')
        bare = self.root / 'upstream.git'
        subprocess.run(['git', 'clone', '--bare', str(full), str(bare)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shallow = self.root / 'shallow-mdk'
        environment = {**os.environ, 'GIT_ALLOW_PROTOCOL': 'file'}
        subprocess.run(['git', 'clone', '--depth=1', bare.as_uri(), str(shallow)], check=True, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _src5_git(shallow, 'remote', 'set-url', 'origin', MDK_URL)
        commit = _src5_git(shallow, 'rev-parse', 'HEAD')
        self.assertEqual(_src5_git(shallow, 'rev-parse', '--is-shallow-repository'), 'true')
        record = self.cache.publish_mdk_bundle(shallow, MDK_URL, commit)
        destination = self.root / 'shallow-run' / 'mdk'
        self.cache.materialize_mdk(MDK_URL, commit, destination)
        self.assertEqual(_src5_git(destination, 'rev-parse', 'HEAD'), commit)
        self.assertEqual((destination / 'build.gradle').read_text(encoding='utf-8'), "plugins { id 'java-library' }\n")
        self.assertEqual(record['commit'], commit)

    def test_gradle_seed_is_readonly_scoped_and_private_materialization(self):
        modules = self.gradle_tree()
        published = self.publish_gradle(modules)
        self.assertEqual(published['compatibility'], 'modules-2-metadata-2.107')
        snapshot = Path(published['snapshot_path'])
        snapshot_modules = snapshot / 'modules-2'
        self.assertFalse((snapshot_modules / 'gc.properties').exists())
        self.assertFalse(any((path.name.endswith('.lock') for path in snapshot_modules.rglob('*'))))
        source_file = modules / 'files-2.1' / 'org.example' / 'library' / '1.0' / 'abc' / 'library-1.0.jar'
        copied_file = snapshot_modules / source_file.relative_to(modules)
        self.assertNotEqual((source_file.stat().st_dev, source_file.stat().st_ino), (copied_file.stat().st_dev, copied_file.stat().st_ino))
        self.assertFalse(snapshot.stat().st_mode & 146)
        self.assertFalse(snapshot_modules.stat().st_mode & 146)
        self.assertFalse(copied_file.stat().st_mode & 146)
        selected = self.cache.compatible_gradle_snapshots('9.2.0', mdk_repository=MDK_URL, mdk_commit=self.mdk_commit, neoforge_version=NEOFORGE_VERSION)
        self.assertEqual([published['snapshot_key']], [item['snapshot_key'] for item in selected])
        ro_path = self.cache.read_only_gradle_cache(published['snapshot_key'], '9.2.0', mdk_repository=MDK_URL, mdk_commit=self.mdk_commit, neoforge_version=NEOFORGE_VERSION)
        self.assertEqual(ro_path, snapshot)
        destination = self.root / 'run' / 'caches' / 'modules-2'
        self.cache.materialize_gradle_modules(published['snapshot_key'], destination, '9.2.0', mdk_repository=MDK_URL, mdk_commit=self.mdk_commit, neoforge_version=NEOFORGE_VERSION)
        self.assertEqual((destination / source_file.relative_to(modules)).read_bytes(), source_file.read_bytes())
        self.assertTrue((destination / source_file.relative_to(modules)).stat().st_mode & 128)
        with self.assertRaises(ValueError):
            self.cache.read_only_gradle_cache(published['snapshot_key'], '9.2.0', mdk_repository=MDK_URL, mdk_commit=self.mdk_commit, neoforge_version='26.1.2.105')

    def test_gradle_requires_successful_bootstrap_and_safe_cache_tree(self):
        modules = self.gradle_tree()
        with self.assertRaisesRegex(ValueError, 'successful clean MDK bootstrap'):
            self.cache.publish_gradle_modules(modules, '9.1.0', mdk_repository=MDK_URL, mdk_commit=self.mdk_commit, neoforge_version=NEOFORGE_VERSION, mdk_bootstrap_succeeded=False)
        link = modules / 'unsafe-link'
        link.symlink_to(modules / 'gc.properties')
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.publish_gradle(modules)
        link.unlink()
        fifo = modules / 'special'
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, 'special'):
            self.publish_gradle(modules)

    def test_gradle_snapshot_detects_tamper_and_shared_writable_store(self):
        published = self.publish_gradle(self.gradle_tree())
        snapshot = Path(published['snapshot_path'])
        target = snapshot / 'modules-2' / 'files-2.1' / 'org.example' / 'library' / '1.0' / 'abc' / 'library-1.0.jar'
        target.chmod(420)
        target.write_bytes(b'tampered cache')
        target.chmod(292)
        with self.assertRaisesRegex(ValueError, 'hash manifest'):
            self.cache.read_only_gradle_cache(published['snapshot_key'], '9.1.0', mdk_repository=MDK_URL, mdk_commit=self.mdk_commit, neoforge_version=NEOFORGE_VERSION)
        cache_root = self.root / 'host-cache'
        cache_root.chmod(511)
        with self.assertRaisesRegex(ValueError, 'group/world writable'):
            self.cache.compatible_gradle_snapshots('9.1.0', mdk_repository=MDK_URL, mdk_commit=self.mdk_commit, neoforge_version=NEOFORGE_VERSION)

    def test_concurrent_gradle_publication_is_idempotent_and_scope_bound(self):
        modules = self.gradle_tree()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.publish_gradle(modules), range(2)))
        self.assertEqual(results[0]['snapshot_key'], results[1]['snapshot_key'])
        self.assertEqual([], self.cache.compatible_gradle_snapshots('9.1.0', mdk_repository=MDK_URL, mdk_commit=self.mdk_commit, neoforge_version='26.1.2.105'))

    def test_gradle_catalog_reader_skips_pending_publication_without_waiting(self):
        modules = self.gradle_tree()
        copy_started = Event()
        finish_copy = Event()
        copy_files = environment_build_cache._copy_tree_files

        def paused_copy(source, destination, files):
            copy_started.set()
            if not finish_copy.wait(timeout=5):
                raise TimeoutError('test did not release the staged snapshot copy')
            copy_files(source, destination, files)
        with patch('modport.environment_build_cache._copy_tree_files', side_effect=paused_copy):
            with ThreadPoolExecutor(max_workers=2) as pool:
                publishing = pool.submit(self.publish_gradle, modules)
                self.assertTrue(copy_started.wait(timeout=5), 'publisher never reached staged copy')
                try:
                    reading = pool.submit(self.cache.compatible_gradle_snapshots, '9.1.0', mdk_repository=MDK_URL, mdk_commit=self.mdk_commit, neoforge_version=NEOFORGE_VERSION)
                    self.assertEqual([], reading.result(timeout=2))
                finally:
                    finish_copy.set()
                published = publishing.result(timeout=5)
        selected = self.cache.compatible_gradle_snapshots('9.1.0', mdk_repository=MDK_URL, mdk_commit=self.mdk_commit, neoforge_version=NEOFORGE_VERSION)
        self.assertEqual([published['snapshot_key']], [item['snapshot_key'] for item in selected])

    def test_different_gradle_snapshot_entries_publish_concurrently(self):
        first = self.gradle_tree('first-gradle-cache')
        second = self.gradle_tree('second-gradle-cache')
        artifact = second / 'files-2.1' / 'org.example' / 'library' / '1.0' / 'abc' / 'library-1.0.jar'
        artifact.write_bytes(b'different dependency bytes')
        copies_entered = Barrier(2)
        copy_files = environment_build_cache._copy_tree_files

        def rendezvous_copy(source, destination, files):
            copies_entered.wait(timeout=5)
            copy_files(source, destination, files)
        with patch('modport.environment_build_cache._copy_tree_files', side_effect=rendezvous_copy):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(self.publish_gradle, modules) for modules in (first, second)]
                results = [future.result(timeout=10) for future in futures]
        self.assertNotEqual(results[0]['snapshot_key'], results[1]['snapshot_key'])
        selected = self.cache.compatible_gradle_snapshots('9.1.0', mdk_repository=MDK_URL, mdk_commit=self.mdk_commit, neoforge_version=NEOFORGE_VERSION)
        self.assertEqual({item['snapshot_key'] for item in results}, {item['snapshot_key'] for item in selected})


# --- Source: test_environment_wrapper_cache.py ---
from hashlib import sha256

from http.client import IncompleteRead

from io import BytesIO

import threading

import tempfile

from pathlib import Path

import stat

import time

import unittest

import urllib.error

import urllib.request

import zipfile

from unittest.mock import patch

from modport.environment_wrapper_cache import (
    EnvironmentWrapperDistributionCache,
    _gradle_url_hash,
    _redirect_is_safe,
    _SafeRedirectHandler,
    _trusted_final_url,
    _copy_verified,
    load_wrapper_distribution,
    zipfile_is_valid,
)

BASELINE_URL = "https://services.gradle.org/distributions/gradle-8.1.1-bin.zip"

def archive_bytes() -> bytes:
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("gradle-8.1.1/bin/gradle", b"fixture launcher")
    return output.getvalue()

class FakeResponse:
    def __init__(self, body: bytes, url: str):
        self.body = body
        self.url = url
        self.status = 200
        self.offset = 0

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def geturl(self):
        return self.url

    def read(self, limit=-1):
        if limit < 0:
            limit = len(self.body) - self.offset
        result = self.body[self.offset:self.offset + limit]
        self.offset += len(result)
        return result

class EnvironmentWrapperDistributionCacheTests(unittest.TestCase):
    def test_zip_directory_must_be_consumed_exactly(self):
        end_record = self.archive.rfind(b"PK\x05\x06")
        self.assertGreater(end_record, 0)
        malformed = bytearray(self.archive[:end_record] + b"x" + self.archive[end_record:])
        directory_size_offset = end_record + 1 + 12
        directory_size = int.from_bytes(
            malformed[directory_size_offset:directory_size_offset + 4], "little")
        malformed[directory_size_offset:directory_size_offset + 4] = (
            directory_size + 1).to_bytes(4, "little")
        archive = self.root / "trailing-directory-byte.zip"
        archive.write_bytes(malformed)
        self.assertFalse(zipfile_is_valid(archive, "gradle-8.1.1-bin.zip"))

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache_root = self.root / "environment-cache"
        self.cache = EnvironmentWrapperDistributionCache(self.cache_root)
        self.archive = archive_bytes()
        self.digest = sha256(self.archive).hexdigest()
        properties = self.root / "mdk/gradle/wrapper/gradle-wrapper.properties"
        properties.parent.mkdir(parents=True)
        properties.write_text(
            "distributionUrl=https\\://services.gradle.org/distributions/gradle-8.1.1-bin.zip\n"
            "zipStoreBase=GRADLE_USER_HOME\n"
            "zipStorePath=wrapper/dists\n",
            encoding="utf-8",
        )
        self.distribution = load_wrapper_distribution(properties)
        self.assertIsNotNone(self.distribution)

    def test_cold_publish_and_hot_reuse_use_gradle_path_in_independent_homes(self):
        requested = []

        def open_response(url, *, expected_path, timeout):
            requested.append(url)
            if url == BASELINE_URL + ".sha256":
                # Some official service paths redirect to release hosting;
                # the cache rejects that redirect and uses the official CDN.
                raise urllib.error.URLError("untrusted redirect")
            if url == "https://downloads.gradle.org/distributions/gradle-8.1.1-bin.zip.sha256":
                return FakeResponse((self.digest + "\n").encode(), url)
            if url == BASELINE_URL:
                raise urllib.error.URLError("untrusted redirect")
            if url == "https://downloads.gradle.org/distributions/gradle-8.1.1-bin.zip":
                return FakeResponse(self.archive, url)
            raise AssertionError(f"unexpected URL: {url}")

        with patch("modport.environment_wrapper_cache._open_https_response",
                   side_effect=open_response):
            cold_home = self.root / "run-one/baseline-gradle-cache"
            cold = self.cache.seed(self.distribution, cold_home)

        self.assertEqual("stored", cold["state"])
        self.assertEqual("gradle_published", cold["checksum_source"])
        self.assertEqual([
            BASELINE_URL + ".sha256",
            "https://downloads.gradle.org/distributions/gradle-8.1.1-bin.zip.sha256",
            BASELINE_URL,
            "https://downloads.gradle.org/distributions/gradle-8.1.1-bin.zip",
        ], requested)
        url_hash = _gradle_url_hash(BASELINE_URL)
        self.assertEqual("9wiye5v2saajue4irfo8ybqfp", url_hash)
        wrapper_root = (Path("wrapper/dists/gradle-8.1.1-bin") / url_hash)
        self.assertEqual("wrapper/dists/gradle-8.1.1-bin/9wiye5v2saajue4irfo8ybqfp",
                         wrapper_root.as_posix())
        relative = wrapper_root / "gradle-8.1.1-bin.zip"
        cold_zip = cold_home / relative
        self.assertEqual(self.archive, cold_zip.read_bytes())
        self.assertTrue(cold_zip.stat().st_mode & stat.S_IWUSR)

        hot_home = self.root / "run-two/target-gradle-cache"
        with patch("modport.environment_wrapper_cache._open_https_response",
                   side_effect=AssertionError("hot read must not use the network")):
            hot = self.cache.seed(self.distribution, hot_home)
        hot_zip = hot_home / relative
        self.assertEqual("hit", hot["state"])
        self.assertEqual(cold["distribution_sha256"], hot["distribution_sha256"])
        self.assertEqual(self.archive, hot_zip.read_bytes())
        self.assertNotEqual((cold_zip.stat().st_dev, cold_zip.stat().st_ino),
                            (hot_zip.stat().st_dev, hot_zip.stat().st_ino))
        self.assertNotEqual((self.cache_root / "wrapper-distributions-v1"
                             / cold["cache_key"] / "distribution.zip").stat().st_ino,
                            hot_zip.stat().st_ino)

    def test_truncated_official_responses_fall_back_to_the_second_endpoint(self):
        requested = []

        def open_response(url, *, expected_path, timeout):
            requested.append(url)
            if url.startswith("https://services.gradle.org"):
                raise IncompleteRead(b"truncated", 100)
            if url.endswith(".sha256"):
                return FakeResponse((self.digest + "\n").encode(), url)
            return FakeResponse(self.archive, url)

        with patch("modport.environment_wrapper_cache._open_https_response",
                   side_effect=open_response):
            result = self.cache.seed(self.distribution, self.root / "private-home")
        self.assertEqual("stored", result["state"])
        self.assertEqual(4, len(requested))

    def test_fallback_download_shares_one_deadline(self):
        distribution = type(self.distribution)(
            self.distribution.url, self.distribution.filename,
            self.distribution.zip_relative_path,
            self.distribution.distribution_relative_path,
            self.distribution.marker_relative_path, self.digest)
        timeouts = []

        def open_response(url, *, expected_path, timeout):
            timeouts.append(timeout)
            if url.startswith("https://services.gradle.org"):
                time.sleep(0.03)
                raise urllib.error.URLError("first endpoint unavailable")
            return FakeResponse(self.archive, url)

        with patch("modport.environment_wrapper_cache._open_https_response",
                   side_effect=open_response):
            result = self.cache.seed(distribution, self.root / "private-home",
                                     timeout_seconds=0.15)
        self.assertEqual("stored", result["state"])
        self.assertEqual(2, len(timeouts))
        self.assertLess(timeouts[1], timeouts[0] - 0.02)

    def test_private_materialization_stops_at_deadline_and_removes_temporary_copy(self):
        large_archive = BytesIO()
        with zipfile.ZipFile(large_archive, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr("gradle-8.1.1/lib/large.bin", b"x" * (3 * 1024 * 1024))
        body = large_archive.getvalue()
        pinned = type(self.distribution)(
            self.distribution.url, self.distribution.filename,
            self.distribution.zip_relative_path,
            self.distribution.distribution_relative_path,
            self.distribution.marker_relative_path, sha256(body).hexdigest())

        def open_response(url, *, expected_path, timeout):
            if url == BASELINE_URL:
                return FakeResponse(body, url)
            raise AssertionError(f"unexpected URL: {url}")

        with patch("modport.environment_wrapper_cache._open_https_response",
                   side_effect=open_response):
            stored = self.cache.seed(pinned, self.root / "warm-home")
        self.assertEqual("stored", stored["state"])

        copying = [False]
        clock = [100.0]
        original_copy = _copy_verified

        def monotonic():
            if copying[0]:
                clock[0] += 0.3
            return clock[0]

        def start_slow_copy(*args, **kwargs):
            copying[0] = True
            return original_copy(*args, **kwargs)

        destination_home = self.root / "slow-home"
        with (
            patch("modport.environment_wrapper_cache.time.monotonic",
                  side_effect=monotonic),
            patch("modport.environment_wrapper_cache._copy_verified",
                  side_effect=start_slow_copy),
            patch("modport.environment_wrapper_cache._open_https_response",
                  side_effect=AssertionError("a hot seed must not use the network")),
        ):
            with self.assertRaisesRegex(TimeoutError, "deadline expired"):
                self.cache.seed(pinned, destination_home, timeout_seconds=1.0)

        self.assertFalse((destination_home / pinned.zip_relative_path).exists())
        self.assertEqual([], list(destination_home.rglob(".wrapper-distribution-*")))
        cached_archive = (self.cache_root / "wrapper-distributions-v1"
                          / stored["cache_key"] / "distribution.zip")
        self.assertTrue(cached_archive.is_file())

    def test_redirect_does_not_drain_unbounded_body(self):
        class RedirectBody:
            closed = False

            def read(self, *_args):
                raise AssertionError("redirect body must not be read")

            def close(self):
                self.closed = True

        body = RedirectBody()
        destination = ("https://github.com/gradle/gradle-distributions/releases/"
                       "download/v8.1.1/gradle-8.1.1-bin.zip")
        handler = _SafeRedirectHandler(
            expected_path="/distributions/gradle-8.1.1-bin.zip",
            deadline=time.monotonic() + 1)
        opened = []

        class Parent:
            def open(self, request, timeout):
                opened.append((request.full_url, timeout,
                               dict(request.header_items())))
                return "redirected"

        handler.parent = Parent()
        request = urllib.request.Request(BASELINE_URL)
        request.add_unredirected_header("Host", "services.gradle.org")
        response = handler.http_error_302(
            request, body, 307, "Temporary Redirect", {"location": destination})
        self.assertEqual("redirected", response)
        self.assertTrue(body.closed)
        self.assertEqual(destination, opened[0][0])
        self.assertGreater(opened[0][1], 0)
        self.assertLessEqual(opened[0][1], 1)
        self.assertNotIn("Host", opened[0][2])

    def test_configured_sum_is_required_for_nonofficial_hosts_and_never_fetches_them(self):
        properties = self.root / "mirror/gradle/wrapper/gradle-wrapper.properties"
        properties.parent.mkdir(parents=True)
        properties.write_text(
            "distributionUrl=https\\://mirror.example/distributions/gradle-8.1.1-bin.zip\n"
            f"distributionSha256Sum={self.digest}\n",
            encoding="utf-8",
        )
        distribution = load_wrapper_distribution(properties)
        with patch("modport.environment_wrapper_cache._open_https_response",
                   side_effect=AssertionError("custom URLs must not be fetched on the host")):
            result = self.cache.seed(distribution, self.root / "private-home")
        self.assertIsNone(result)
        self.assertFalse(self.cache_root.exists())

    def test_cold_checksum_mismatch_is_not_published_or_materialized(self):
        bad_distribution = type(self.distribution)(
            self.distribution.url,
            self.distribution.filename,
            self.distribution.zip_relative_path,
            self.distribution.distribution_relative_path,
            self.distribution.marker_relative_path,
            "0" * 64,
        )

        def open_response(url, *, expected_path, timeout):
            if url == BASELINE_URL:
                return FakeResponse(self.archive, url)
            if url == "https://downloads.gradle.org/distributions/gradle-8.1.1-bin.zip":
                return FakeResponse(self.archive, url)
            raise AssertionError(f"unexpected URL: {url}")

        destination = self.root / "private-home"
        with patch("modport.environment_wrapper_cache._open_https_response",
                   side_effect=open_response):
            result = self.cache.seed(bad_distribution, destination)
        self.assertIsNone(result)
        self.assertFalse((destination / self.distribution.zip_relative_path).exists())
        self.assertFalse(self.cache._entry(BASELINE_URL).exists())

    def test_tampered_host_archive_is_rejected_before_materialization(self):
        def open_response(url, *, expected_path, timeout):
            if url.endswith(".sha256"):
                return FakeResponse((self.digest + "\n").encode(), url)
            if url == BASELINE_URL:
                return FakeResponse(self.archive, url)
            if url == "https://downloads.gradle.org/distributions/gradle-8.1.1-bin.zip":
                return FakeResponse(self.archive, url)
            raise AssertionError(f"unexpected URL: {url}")

        with patch("modport.environment_wrapper_cache._open_https_response",
                   side_effect=open_response):
            published = self.cache.seed(self.distribution, self.root / "first-home")
        cached = (self.cache_root / "wrapper-distributions-v1"
                  / published["cache_key"] / "distribution.zip")
        cached.chmod(0o644)
        cached.write_bytes(b"tampered")
        cached.chmod(0o444)
        destination = self.root / "second-home"
        with self.assertRaisesRegex(ValueError, "trusted checksum"):
            self.cache.seed(self.distribution, destination)
        self.assertFalse((destination / self.distribution.zip_relative_path).exists())

    def test_custom_zip_store_path_bypasses_cache_and_unsafe_urls_are_rejected(self):
        properties = self.root / "custom/gradle/wrapper/gradle-wrapper.properties"
        properties.parent.mkdir(parents=True)
        properties.write_text(
            "distributionUrl=https\\://services.gradle.org/distributions/gradle-8.1.1-bin.zip\n"
            "zipStorePath=custom/dists\n",
            encoding="utf-8",
        )
        self.assertIsNone(load_wrapper_distribution(properties))

        for url in (
            "http://services.gradle.org/distributions/gradle-8.1.1-bin.zip",
            "https://user@services.gradle.org/distributions/gradle-8.1.1-bin.zip",
            "https://services.gradle.org/distributions/gradle-8.1.1-bin.zip?token=x",
            "https://services.gradle.org/distributions/../gradle-8.1.1-bin.zip",
        ):
            properties.write_text(f"distributionUrl={url}\n", encoding="utf-8")
            with self.subTest(url=url), self.assertRaises(ValueError):
                load_wrapper_distribution(properties)

    def test_redirect_policy_allows_only_exact_gradle_github_asset_chain(self):
        github = (
            "https://github.com/gradle/gradle-distributions/releases/download/"
            "v8.1.1/gradle-8.1.1-bin.zip"
        )
        asset = (
            "https://release-assets.githubusercontent.com/"
            "github-production-release-asset/696192900/"
            "af13de0a-0e00-4d00-b2cc-6f17ddc42aa3?token=temporary"
        )
        self.assertTrue(_redirect_is_safe(BASELINE_URL, github,
                                          expected_path="/distributions/gradle-8.1.1-bin.zip"))
        self.assertTrue(_redirect_is_safe(github, asset,
                                          expected_path="/distributions/gradle-8.1.1-bin.zip"))
        self.assertTrue(_trusted_final_url(asset,
                                           "/distributions/gradle-8.1.1-bin.zip"))
        self.assertFalse(_redirect_is_safe(BASELINE_URL, asset,
                                           expected_path="/distributions/gradle-8.1.1-bin.zip"))
        self.assertFalse(_redirect_is_safe(
            BASELINE_URL,
            "https://github.com/other/project/releases/download/v8.1.1/gradle-8.1.1-bin.zip",
            expected_path="/distributions/gradle-8.1.1-bin.zip"))
        self.assertFalse(_trusted_final_url(
            "https://release-assets.githubusercontent.com/asset.zip?token=x",
            "/distributions/gradle-8.1.1-bin.zip"))

    def test_checksum_matching_zip_with_unsafe_entries_is_not_published(self):
        malformed_archives = []
        traversal = BytesIO()
        with zipfile.ZipFile(traversal, "w") as archive:
            archive.writestr("gradle-8.1.1/bin/gradle", b"launcher")
            archive.writestr("../escape", b"bad")
        malformed_archives.append(traversal.getvalue())

        symlink = BytesIO()
        with zipfile.ZipFile(symlink, "w") as archive:
            entry = zipfile.ZipInfo("gradle-8.1.1/bin/gradle")
            entry.create_system = 3
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(entry, "../../escape")
        malformed_archives.append(symlink.getvalue())

        for index, malformed in enumerate(malformed_archives):
            with self.subTest(archive=index):
                pinned = type(self.distribution)(
                    self.distribution.url,
                    self.distribution.filename,
                    self.distribution.zip_relative_path,
                    self.distribution.distribution_relative_path,
                    self.distribution.marker_relative_path,
                    sha256(malformed).hexdigest(),
                )
                with patch("modport.environment_wrapper_cache._open_https_response",
                           return_value=FakeResponse(malformed, BASELINE_URL)):
                    result = self.cache.seed(pinned, self.root / f"unsafe-home-{index}")
                self.assertIsNone(result)
                self.assertFalse(self.cache._entry(BASELINE_URL).exists())

    def test_repeat_seed_preserves_verified_zip_and_completed_wrapper_install(self):
        def open_response(url, *, expected_path, timeout):
            if url.endswith(".sha256"):
                return FakeResponse((self.digest + "\n").encode(), url)
            if url == BASELINE_URL:
                return FakeResponse(self.archive, url)
            raise AssertionError(f"unexpected URL: {url}")

        home = self.root / "phase-home"
        with patch("modport.environment_wrapper_cache._open_https_response",
                   side_effect=open_response):
            stored = self.cache.seed(self.distribution, home)
        archive_path = home / self.distribution.zip_relative_path
        original_inode = archive_path.stat().st_ino
        with patch("modport.environment_wrapper_cache._open_https_response",
                   side_effect=AssertionError("hot seed must not use the network")):
            repeated = self.cache.seed(self.distribution, home)
        self.assertEqual("already_seeded", repeated["materialization"])
        self.assertEqual(original_inode, archive_path.stat().st_ino)

        archive_path.unlink()  # Gradle removes this after successful extraction.
        wrapper_root = home / self.distribution.distribution_relative_path
        installation = wrapper_root / "gradle-8.1.1"
        (installation / "bin").mkdir(parents=True)
        (installation / "lib").mkdir()
        (installation / "bin" / "gradle").write_bytes(b"launcher")
        (installation / "lib" / "gradle-launcher-8.1.1.jar").write_bytes(b"jar")
        marker = home / self.distribution.marker_relative_path
        marker.touch()
        (wrapper_root / "gradle-8.1.1-bin.zip.lck").touch()
        marker_inode = marker.stat().st_ino
        with patch("modport.environment_wrapper_cache._open_https_response",
                   side_effect=AssertionError("installed seed must not use the network")):
            installed = self.cache.seed(self.distribution, home)
        self.assertEqual("already_installed", installed["materialization"])
        self.assertEqual(marker_inode, marker.stat().st_ino)
        self.assertFalse(archive_path.exists())
        self.assertEqual(stored["distribution_sha256"], installed["distribution_sha256"])

    def test_concurrent_cold_runs_share_one_download(self):
        calls = []
        download_started = threading.Event()
        release_download = threading.Event()
        results = []
        failures = []

        def open_response(url, *, expected_path, timeout):
            calls.append(url)
            if url.endswith(".sha256"):
                return FakeResponse((self.digest + "\n").encode(), url)
            if url == BASELINE_URL:
                download_started.set()
                if not release_download.wait(5):
                    raise TimeoutError("test download release timed out")
                return FakeResponse(self.archive, url)
            raise AssertionError(f"unexpected URL: {url}")

        def seed(index):
            try:
                results.append(self.cache.seed(
                    self.distribution, self.root / f"concurrent-home-{index}",
                    timeout_seconds=10))
            except BaseException as exc:
                failures.append(exc)

        with patch("modport.environment_wrapper_cache._open_https_response",
                   side_effect=open_response):
            first = threading.Thread(target=seed, args=(1,))
            second = threading.Thread(target=seed, args=(2,))
            first.start()
            self.assertTrue(download_started.wait(5))
            second.start()
            time.sleep(0.05)
            release_download.set()
            first.join(5)
            second.join(5)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual([], failures)
        self.assertEqual(2, len(results))
        self.assertEqual(1, calls.count(BASELINE_URL))
        self.assertEqual(1, calls.count(BASELINE_URL + ".sha256"))
        self.assertCountEqual(["stored", "hit"], [result["state"] for result in results])

    def test_handlers_only_seed_and_report_wrapper_cache_for_workflow_v26_plus(self):
        from types import SimpleNamespace
        from modport.handlers import _sandboxed_build_command, _wrapper_cache_diagnostic

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            worktree = root / "worktree"
            worktree.mkdir()
            seed_result = {"state": "hit", "gradle_version": "8.1.1"}
            with (
                patch("modport.build_environment.shutil.which", return_value="/usr/bin/bwrap"),
                patch("modport.dependency_build.dependency_mounts",
                      side_effect=lambda _root, args: ([], args)),
                patch("modport.build_environment._seed_gradle_wrapper_distribution",
                      return_value=seed_result) as seed,
            ):
                new_command = SimpleNamespace(
                    run_id="r2", task_id="t2", stage_id="s2", command_id="c2",
                    run_dir=str(root), options={"workflow_version": 1}, payload={},
                )
                new_info = {}
                sandbox_cmd = _sandboxed_build_command(
                    root, worktree, ["bash", "/workspace/gradlew", "tasks"],
                    operation=new_command, wrapper_cache_info=new_info,
                )
                self.assertIn("--clearenv", sandbox_cmd)
                self.assertTrue(seed.called)
                self.assertEqual(seed_result, new_info)
                self.assertEqual({"wrapper_distribution_cache": seed_result},
                                 _wrapper_cache_diagnostic(new_command, new_info))
                self.assertEqual({}, _wrapper_cache_diagnostic(new_command, {}))


# --- Source: test_nested_gradle_cache.py ---
from dataclasses import replace

import json

import os

from pathlib import Path, PureWindowsPath

import shutil

import subprocess

import tempfile

import unittest

from types import SimpleNamespace

from unittest.mock import Mock, patch

from modport.client_harness import client_harness_support_files

from modport.handlers import _sandboxed_build_command

from modport.target_session import nested_gradle_environment, target_session_support_files

from modport.workflow import WORKFLOW_VERSION

class NestedGradleCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = self.root / 'worktree'
        self.workspace.mkdir()
        self.support = self.root / 'artifacts/harness-support'
        self.support.mkdir(parents=True)
        for relative, content in client_harness_support_files(workflow_version=WORKFLOW_VERSION).items():
            path = self.support / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.command = SimpleNamespace(
            run_id='run', task_id='target', stage_id='test_execute', command_id='nested-cache:1',
            run_dir=str(self.root), payload={}, options={'workflow_version': WORKFLOW_VERSION},
        )

    def require_sandbox(self):
        if os.name == 'nt' or not shutil.which('bwrap'):
            self.skipTest('actual Linux namespace probe requires bubblewrap')
        result = subprocess.run(['bwrap', '--unshare-pid', '--ro-bind', '/', '/', '/bin/true'],
                                capture_output=True, text=True)
        if result.returncode and 'Operation not permitted' in result.stderr:
            self.skipTest('sandbox namespace creation unavailable: ' + result.stderr.strip())
        self.assertEqual(0, result.returncode, result.stderr)

    def launch(self, script, *, command=None, java_home=None):
        arguments = _sandboxed_build_command(self.root, self.workspace,
            ['python3', '-c', script], cache_name='target-contract-gradle-cache',
            operation=command or self.command, java_home=java_home)
        # Cache proof must work without a network, including the Wrapper itself.
        arguments.insert(1, '--unshare-net')
        return subprocess.run(arguments, capture_output=True, text=True, timeout=180)

    def test_actual_nested_process_reuses_phase_home_and_forwards_required_init(self):
        self.require_sandbox()
        wrapper = self.workspace / 'gradlew'
        wrapper.write_text('''#!/bin/bash
test ! -e /root || exit 90
test ! -e /etc/shadow || exit 91
python3 - "$@" <<'PY'
import json, os, sys
from pathlib import Path
home = Path(os.environ['GRADLE_USER_HOME'])
marker = home / 'nested-download-marker'
world = Path(os.environ['MODPORT_TARGET_RUNTIME_DIR']) / 'world-marker'
print(json.dumps({'args': sys.argv[1:], 'home': str(home),
 'cache_hit': marker.exists(), 'runtime': os.environ['MODPORT_TARGET_RUNTIME_DIR'],
 'world_hit': world.exists(),
 'readonly_cache': os.environ.get('GRADLE_RO_DEP_CACHE'),
 'java_options': os.environ.get('JAVA_TOOL_OPTIONS')}))
marker.write_text('download fixture')
world.write_text('isolated world fixture')
PY
''')
        cache = self.root / 'readonly-dependencies'
        (cache / 'modules-2').mkdir(parents=True)
        dependency = self.root / 'frozen-dependency.init.gradle'
        dependency.write_text('// host-provided local repository fixture\n')
        artifact = self.root / 'artifacts/harness-wiring/artifact.init.gradle'
        artifact.parent.mkdir()
        artifact.write_text('// host-provided artifact classpath fixture\n')
        runtime = self.root / 'artifacts/artifact-runtime/binary'
        (runtime / 'classes').mkdir(parents=True)
        command = SimpleNamespace(**{**self.command.__dict__, 'options': {**self.command.options,
            'artifact_runtime_directory': str(runtime), 'artifact_init_script': str(artifact)}})
        script = '''import os, subprocess
environment = dict(os.environ)
environment['GRADLE_USER_HOME'] = os.environ['MODPORT_TARGET_RUNTIME_DIR'] + '/wrong-cache'
environment['JAVA_TOOL_OPTIONS'] = '-Xmx512m -Duser.home=/modport-runtime/game-home'
raise SystemExit(subprocess.call(['python3', os.environ['MODPORT_GRADLE_LAUNCHER'], '--',
 '/workspace/gradlew', '--gradle-user-home', environment['GRADLE_USER_HOME'],
 '--no-daemon', 'help'], env=environment))'''
        observed = []
        seed_mounts = ['--ro-bind', str(dependency), '/modport-dependency.init.gradle']
        with patch('modport.dependency_build.dependency_mounts',
                   side_effect=lambda root, args: (seed_mounts, list(args))):
            for _ in range(2):
                arguments = _sandboxed_build_command(self.root, self.workspace,
                    ['python3', '-c', script], cache_name='target-contract-gradle-cache',
                    operation=command, gradle_ro_cache=cache)
                arguments.insert(1, '--unshare-net')
                result = subprocess.run(arguments, capture_output=True, text=True, timeout=20)
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                observed.append(json.loads(result.stdout))
        self.assertEqual([False, True], [item['cache_hit'] for item in observed])
        self.assertEqual(['/gradle-cache'] * 2, [item['home'] for item in observed])
        self.assertEqual([False, False], [item['world_hit'] for item in observed])
        for item in observed:
            self.assertIn('/modport-dependency.init.gradle', item['args'])
            self.assertIn('/modport-wiring/artifact.init.gradle', item['args'])
            self.assertNotIn(item['runtime'] + '/wrong-cache', item['args'])
            self.assertEqual('/gradle-ro-cache', item['readonly_cache'])
            self.assertIn('-Xmx512m', item['java_options'])

    def test_host_protocol_cannot_be_overridden_by_caller(self):
        for key in nested_gradle_environment('/gradle-cache', '/modport-support/gradle-launch.py'):
            with self.assertRaisesRegex(ValueError, 'host-owned'):
                _sandboxed_build_command(self.root, self.workspace, ['python3', '-c', 'pass'],
                    operation=self.command, environment={key.lower(): '/credentialed/home'})

    def test_artifact_initializer_override_is_rejected_by_both_producers(self):
        from modport.windows_build import build_command
        artifact = self.root / 'artifacts/harness-wiring/artifact.init.gradle'
        artifact.parent.mkdir()
        artifact.write_text('// host-owned fixture')
        runtime = self.root / 'artifacts/artifact-runtime/binary'
        (runtime / 'classes').mkdir(parents=True)
        command = SimpleNamespace(**{**self.command.__dict__, 'options': {**self.command.options,
            'artifact_runtime_directory': str(runtime), 'artifact_init_script': str(artifact)}})
        for key in ('MODPORT_ARTIFACT_INIT_SCRIPT', 'modport_artifact_init_script'):
            with self.subTest(producer='linux', key=key):
                with self.assertRaisesRegex(ValueError, 'host-owned'):
                    _sandboxed_build_command(self.root, self.workspace, ['python3', '-c', 'pass'],
                        operation=command, environment={key: '/workspace/alternate.init.gradle'})
            with self.subTest(producer='windows', key=key):
                with self.assertRaisesRegex(ValueError, 'host-owned'):
                    build_command(self.root, self.workspace, ['java'], cache_name='target-cache',
                        operation=command, timeout_seconds=10,
                        environment={key: '/workspace/alternate.init.gradle'})

    def test_native_producer_publishes_native_cache_launcher_and_artifact_paths(self):
        from modport.windows_build import build_command
        java = self.root / 'toolchains/native-java'
        (java / 'bin').mkdir(parents=True)
        (java / 'bin/java.exe').write_text('fixture, never executed')
        (java / 'python.exe').write_text('fixture, never executed')
        artifact = self.root / 'artifacts/harness-wiring/artifact.init.gradle'
        artifact.parent.mkdir()
        artifact.write_text('// fixture')
        runtime = self.root / 'artifacts/artifact-runtime/binary'
        (runtime / 'classes').mkdir(parents=True)
        command = SimpleNamespace(**{**self.command.__dict__, 'options': {**self.command.options,
            'artifact_runtime_directory': str(runtime), 'artifact_init_script': str(artifact)}})
        with patch('modport.windows_build._materialize_runtime', return_value=java):
            arguments = build_command(self.root, self.workspace, ['java'],
                cache_name='target-contract-gradle-cache', java_home=java,
                operation=command, timeout_seconds=10)
        spec = json.loads(Path(arguments[arguments.index('--spec') + 1]).read_text())
        environment = spec['environment']
        self.assertEqual(str(self.root / 'toolchains/target-contract-gradle-cache'),
                         environment['MODPORT_GRADLE_USER_HOME'])
        self.assertEqual(str(self.support / 'gradle-launch.py'), environment['MODPORT_GRADLE_LAUNCHER'])
        self.assertEqual(str(java / 'python.exe'), environment['MODPORT_GRADLE_PYTHON'])
        self.assertEqual(str(artifact), environment['MODPORT_ARTIFACT_INIT_SCRIPT'])
        grants = {item['target']: item for item in spec['mounts']}
        self.assertTrue(grants['/modport-support']['readonly'])
        self.assertFalse(grants['/gradle-cache']['readonly'])

    def test_host_helper_preserves_explicit_initializer_without_duplicates(self):
        namespace = {'__name__': 'helper_fixture'}
        exec(target_session_support_files()['gradle-launch.py'], namespace)
        environment = {**nested_gradle_environment('/gradle-cache', 'unused', ['dependency.gradle']),
                       'MODPORT_ARTIFACT_INIT_SCRIPT': 'artifact.gradle'}
        for supplied in (['--init-script', 'dependency.gradle'], ['-I', 'dependency.gradle'],
                         ['-Idependency.gradle'], ['--init-script=dependency.gradle']):
            with self.subTest(supplied=supplied):
                arguments = namespace['command'](['gradlew', *supplied,
                    '-g/wrong-cache', '-Dgradle.user.home=/wrong-cache', 'help'], environment)
                self.assertEqual(supplied.count('dependency.gradle'), arguments.count('dependency.gradle'))
                self.assertEqual(1, arguments.count('artifact.gradle'))
                self.assertNotIn('-g/wrong-cache', arguments)
                self.assertNotIn('-Dgradle.user.home=/wrong-cache', arguments)

    def test_shared_jdk_path_reaches_nested_launcher_with_private_gradle_home(self):
        namespace = {'__name__': 'helper_fixture'}
        exec(target_session_support_files()['gradle-launch.py'], namespace)
        environment = {**nested_gradle_environment('/gradle-cache', 'unused'),
                       'MODPORT_GRADLE_JDK_PATHS': '/modport-shared-jdks/jdk-0'}
        arguments = namespace['command'](['gradlew', '--offline',
            '-Dorg.gradle.java.installations.paths=/wrong-author-jdk', 'help'], environment)
        self.assertIn('-Dorg.gradle.java.installations.paths=/modport-shared-jdks/jdk-0,/wrong-author-jdk', arguments)
        self.assertNotIn('-Dorg.gradle.java.installations.paths=/wrong-author-jdk', arguments)
        self.assertIn('/gradle-cache', arguments)

    def test_host_helper_native_wrapper_keeps_all_jvm_option_groups(self):
        namespace = {'__name__': 'helper_fixture'}
        exec(target_session_support_files()['gradle-launch.py'], namespace)
        # Exercise native command composition on Linux without claiming a
        # native process or OS-parser pass. Windows parsing is tested below.
        namespace['os'] = SimpleNamespace(name='nt')
        namespace['Path'] = PureWindowsPath
        parse = Mock(side_effect=[['-Xms64m', '-Xmx128m'], ['-Ddetail=a b&c'], ['-Xmx768m']])
        namespace['windows_jvm_options'] = parse
        environment = {
            **nested_gradle_environment(r'C:\phase-cache', r'C:\support\gradle-launch.py'),
            'JAVA_HOME': r'C:\java-home', 'DEFAULT_JVM_OPTS': '-Xms64m -Xmx128m',
            'JAVA_OPTS': '"-Ddetail=a b&c"', 'GRADLE_OPTS': '-Xmx768m',
            'JAVA_TOOL_OPTIONS': '-Dexisting=value',
        }
        arguments = namespace['command']([r'C:\workspace\gradlew.bat', 'help'], environment)
        self.assertEqual([environment[name] for name in ('DEFAULT_JVM_OPTS', 'JAVA_OPTS', 'GRADLE_OPTS')],
                         [call.args[0] for call in parse.call_args_list])
        self.assertEqual([r'C:\java-home\bin\java.exe', '-Xms64m', '-Xmx128m', '-Ddetail=a b&c',
                          '-Xmx768m', '-classpath', r'C:\workspace\gradle\wrapper\gradle-wrapper.jar',
                          'org.gradle.wrapper.GradleWrapperMain'], arguments[:8])
        self.assertEqual('-Dexisting=value', environment['JAVA_TOOL_OPTIONS'])
        self.assertNotIn('cmd.exe', arguments)

    @unittest.skipUnless(os.name == 'nt', 'actual native argument parsing requires Windows')
    def test_host_helper_native_parser_preserves_quoted_values_without_a_shell(self):
        namespace = {'__name__': 'helper_fixture'}
        exec(target_session_support_files()['gradle-launch.py'], namespace)
        self.assertEqual(['-Xmx768m', '-Ddetail=a b&c', r'-Dpath=C:\cache path\data'],
            namespace['windows_jvm_options'](
                '-Xmx768m "-Ddetail=a b&c" "-Dpath=C:\\cache path\\data"'))

    def test_warmed_real_gradle_uses_cached_java21_with_parent_java25_offline(self):
        paths = {key: os.environ.get(key) for key in
                 ('MODPORT_TEST_WARM_GRADLE_HOME', 'MODPORT_TEST_JAVA_HOME', 'MODPORT_TEST_WRAPPER')}
        if not all(paths.values()):
            self.skipTest('real warmed-cache probe needs explicit Gradle home, Java25 and Wrapper inputs')
        self.require_sandbox()
        source = Path(paths['MODPORT_TEST_WARM_GRADLE_HOME'])
        home = self.root / 'toolchains/target-contract-gradle-cache'
        home.mkdir(parents=True)
        # Copy only disposable downloads. No historical Run cache is writable,
        # and no identity/checksum gates are calculated for this probe.
        for subtree in ('wrapper', 'jdks'):
            shutil.copytree(source / subtree, home / subtree,
                            ignore=shutil.ignore_patterns('*.lck', '*.lock'))
        wrapper = Path(paths['MODPORT_TEST_WRAPPER'])
        shutil.copyfile(wrapper, self.workspace / 'gradlew')
        shutil.copytree(wrapper.parent / 'gradle', self.workspace / 'gradle')
        (self.workspace / 'settings.gradle').write_text("rootProject.name = 'nested-cache-probe'\n")
        (self.workspace / 'build.gradle').write_text('''plugins { id 'java' }
tasks.register('probeCachedToolchain') {
    doLast {
        def tool = javaToolchains.launcherFor {
            languageVersion = JavaLanguageVersion.of(21)
        }.get()
        assert System.getProperty('java.version').startsWith('25.')
        assert tool.metadata.languageVersion.asInt() == 21
        println('MODPORT_PARENT_JAVA=' + System.getProperty('java.version'))
        println('MODPORT_TOOL_JAVA=' + tool.executablePath.asFile.absolutePath)
        def result = new ProcessBuilder(tool.executablePath.asFile.absolutePath, '-version')
            .redirectErrorStream(true).start()
        println(result.inputStream.text)
        assert result.waitFor() == 0
    }
}
''')
        artifact = self.root / 'artifacts/harness-wiring/probe.init.gradle'
        artifact.parent.mkdir()
        artifact.write_text("println('MODPORT_REQUIRED_INIT_LOADED')\n")
        runtime = self.root / 'artifacts/artifact-runtime/binary'
        (runtime / 'classes').mkdir(parents=True)
        command = SimpleNamespace(**{**self.command.__dict__, 'options': {**self.command.options,
            'artifact_runtime_directory': str(runtime), 'artifact_init_script': str(artifact)}})
        script = '''import os, subprocess
environment = dict(os.environ)
environment['GRADLE_USER_HOME'] = os.environ['MODPORT_TARGET_RUNTIME_DIR'] + '/wrong-cache'
environment['JAVA_TOOL_OPTIONS'] = '-Xmx768m -Duser.home=/modport-runtime/game-home'
raise SystemExit(subprocess.call(['python3', os.environ['MODPORT_GRADLE_LAUNCHER'], '--',
 '/workspace/gradlew', '--gradle-user-home', environment['GRADLE_USER_HOME'],
 '--offline', '--no-daemon', '--console=plain',
 '-Dorg.gradle.java.installations.auto-download=false', 'probeCachedToolchain'], env=environment))'''
        for _ in range(2):
            result = self.launch(script, command=command, java_home=Path(paths['MODPORT_TEST_JAVA_HOME']))
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn('MODPORT_PARENT_JAVA=25.', result.stdout)
            self.assertIn('MODPORT_TOOL_JAVA=/gradle-cache/jdks/', result.stdout)
            self.assertIn('openjdk version "21.', result.stdout)
            self.assertIn('MODPORT_REQUIRED_INIT_LOADED', result.stdout)
            self.assertNotIn('Downloading https://', result.stdout)

class SharedNestedGradleStorageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.namespace = {'__name__': 'launcher_test'}
        exec(target_session_support_files()['gradle-launch.py'], self.namespace)
        self.environment = nested_gradle_environment(self.root / 'downloads', 'unused',
            build_root=self.root / 'builds', project_cache_root=self.root / 'projects',
            build_cache=self.root / 'build-cache')

    def arguments(self, task='runClient', mode='integrated', phase='normal'):
        return ['gradlew', '--no-build-cache', '--rerun-tasks',
                '--project-cache-dir', '/invocation-unique/cache',
                '-Pmodport.sessionBuildDirectory=/invocation-unique/build', task,
                '-Pmodport.sessionMode=' + mode, '-Pmodport.sessionPhase=' + phase]

    def test_stable_scopes_replace_invocation_paths_and_separate_simultaneous_children(self):
        client = self.namespace['command'](self.arguments(), self.environment)
        again = self.namespace['command'](self.arguments(), self.environment)
        server = self.namespace['command'](self.arguments('runServer'), self.environment)
        remote = self.namespace['command'](self.arguments(mode='remote'), self.environment)
        project = lambda command: command[command.index('--project-cache-dir') + 1]
        build = lambda command: next(value.split('=', 1)[1] for value in command
            if value.startswith('-Pmodport.sessionBuildDirectory='))
        self.assertEqual(project(client), project(again))
        self.assertEqual(build(client), build(again))
        self.assertEqual(3, len({project(client), project(server), project(remote)}))
        self.assertEqual(3, len({build(client), build(server), build(remote)}))
        self.assertTrue(Path(project(client)).is_dir())
        self.assertTrue(Path(build(client)).is_dir())
        self.assertNotIn('/invocation-unique/cache', client)
        self.assertNotIn('--no-build-cache', client)
        self.assertNotIn('--rerun-tasks', client)
        self.assertIn('--build-cache', client)
        self.assertIn('nested', Path(project(client)).parts)

    def test_force_is_host_opt_in_and_old_storage_policy_is_retained_without_grant(self):
        forced = self.namespace['command'](self.arguments(),
            {**self.environment, 'MODPORT_GRADLE_FORCE_RERUN': 'true'})
        self.assertEqual(1, forced.count('--rerun-tasks'))
        original = self.namespace['command'](self.arguments(),
            nested_gradle_environment('/phase', 'unused'))
        self.assertIn('--rerun-tasks', original)
        self.assertIn('--no-build-cache', original)
        self.assertIn('/invocation-unique/cache', original)

    def test_outer_build_keeps_normal_output_and_separates_parent_child_project_caches(self):
        outer = self.namespace['command'](['gradlew', 'test', '--project-cache-dir',
            '/invocation-unique/cache'], self.environment)
        child = self.namespace['command'](self.arguments(task='test'), self.environment)
        self.assertFalse(any(value.startswith('-Pmodport.sessionBuildDirectory=') for value in outer))
        project = outer[outer.index('--project-cache-dir') + 1]
        self.assertIn('outer', Path(project).parts)
        self.assertNotEqual(project, child[child.index('--project-cache-dir') + 1])
        self.assertEqual(str(self.root / 'builds'), self.environment['MODPORT_BUILD_ROOT'])
        for marker in ('sessionBuildDirectory=/old-build', 'sessionDirectory=/game',
                       'sessionMode=server', 'sessionPhase=normal'):
            marked = self.namespace['command'](['gradlew', 'test', '-Pmodport.' + marker],
                self.environment)
            self.assertEqual(1, sum(value.startswith('-Pmodport.sessionBuildDirectory=')
                for value in marked))

    def test_invalid_metadata_cannot_escape_host_roots(self):
        for mode in ('..', '../escape', '/tmp/escape', ''):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                self.namespace['command'](self.arguments(mode=mode), self.environment)

    @unittest.skipIf(os.name == 'nt', 'POSIX wrapper process check')
    def test_actual_nested_launcher_reuses_builds_and_keeps_host_download_home(self):
        wrapper = self.root / 'gradlew'
        wrapper.write_text('''#!/bin/bash
python3 - "$@" <<'PY'
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
build = Path(next(a.split('=', 1)[1] for a in args if a.startswith('-Pmodport.sessionBuildDirectory=')))
marker = build / 'compiled-marker'
print(json.dumps({'hit': marker.exists(), 'build': str(build),
 'home': os.environ['GRADLE_USER_HOME'], 'cache': os.environ['MODPORT_GRADLE_BUILD_CACHE']}))
marker.write_text('reusable compiled output')
PY
''')
        launcher = self.root / 'launcher.py'
        launcher.write_text(target_session_support_files()['gradle-launch.py'])
        observed = []
        for _ in range(2):
            args = [str(wrapper), *self.arguments()[1:]]
            result = subprocess.run([os.sys.executable, str(launcher), '--', *args],
                env={**os.environ, **self.environment, 'GRADLE_USER_HOME': '/wrong-cache'},
                text=True, capture_output=True, timeout=15)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            observed.append(json.loads(result.stdout))
        self.assertEqual([False, True], [item['hit'] for item in observed])
        self.assertEqual([str(self.root / 'downloads')] * 2, [item['home'] for item in observed])
        self.assertEqual([str(self.root / 'build-cache')] * 2, [item['cache'] for item in observed])


# --- Source: test_phase_asset_cache.py ---
import json

import os

from pathlib import Path

import tempfile

import unittest

from modport.derived_storage_reclamation import maintenance_ownership

from modport.phase_asset_cache import (publish_phase_asset_seed, phase_asset_seed_support,
                                     phase_asset_seed_for_cache)

class PhaseAssetCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.assets = self.root / 'toolchains/target-gradle-cache/caches/neoformruntime/assets'
        self.name = 'a' * 40
        self.index = self.write_index(self.assets, '30', {self.name: b'completed object'})
        self.addCleanup(self.make_writable)

    def make_writable(self):
        for path in self.root.rglob('*'):
            if not path.is_symlink():
                path.chmod(0o755 if path.is_dir() else 0o644)

    def write_index(self, assets, identifier, objects):
        path = assets / 'indexes' / (identifier + '.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        entries = {}
        for name, content in objects.items():
            obj = assets / 'objects' / name[:2] / name
            obj.parent.mkdir(parents=True, exist_ok=True)
            obj.write_bytes(content)
            entries[name] = {'hash': name, 'size': len(content)}
        path.write_text(json.dumps({'objects': entries}))
        return path

    def publish(self, sources=None, writers_excluded=True):
        with maintenance_ownership(self.root, exclusive=True) as token:
            return publish_phase_asset_seed(self.root, sources or [self.assets],
                maintenance=token, writers_excluded=writers_excluded)

    def test_complete_objects_are_shared_without_private_indexes_or_locks(self):
        (self.assets / 'download.lock').write_text('private')
        record = self.publish()
        support = phase_asset_seed_support(self.root, asset_index_path=self.index)
        self.assertIsNotNone(support)
        objects = support['objects_root']
        copied = objects / 'aa' / self.name
        original = self.assets / 'objects/aa' / self.name
        self.assertEqual(original.read_bytes(), copied.read_bytes())
        self.assertNotEqual(original.stat().st_ino, copied.stat().st_ino)
        self.assertFalse(copied.stat().st_mode & 0o222)
        self.assertEqual(256, len(list(objects.iterdir())))
        self.assertFalse((objects.parent / 'indexes').exists())
        self.assertTrue((self.assets / 'download.lock').exists())
        self.assertEqual(record, self.publish())
        self.assertEqual(['30'], support['complete_index_ids'])
        self.assertIsNotNone(phase_asset_seed_support(self.root, index_id='30'))

    def test_phase_selector_uses_locked_version_and_malformed_metadata_is_optional_miss(self):
        self.publish()
        locked = self.root / 'artifacts/locked-manifest.json'
        locked.parent.mkdir()
        locked.write_text(json.dumps({'minecraft_version': '26.1'}))
        cache = self.root / 'toolchains/target-gradle-cache'
        version = cache / 'caches/neoformruntime/artifacts/minecraft_26.1_version_manifest.json'
        version.parent.mkdir()
        version.write_text(json.dumps({'id': '26.1', 'assetIndex': {'id': '30'}}))
        self.assertIsNotNone(phase_asset_seed_for_cache(self.root, cache))
        for value in (None, [], {'id': '26.1', 'assetIndex': None},
                      {'id': '26.1', 'assetIndex': []}, {'id': 'other', 'assetIndex': {'id': '30'}}):
            version.write_text(json.dumps(value))
            self.assertIsNone(phase_asset_seed_for_cache(self.root, cache))
        locked.write_text('[]')
        self.assertIsNone(phase_asset_seed_for_cache(self.root, cache))

    def test_unknown_or_incomplete_index_keeps_private_downloads(self):
        self.assertIsNone(phase_asset_seed_support(self.root, index_id='30'))
        self.publish()
        self.assertIsNone(phase_asset_seed_support(self.root, index_id='31'))
        self.assertIsNone(phase_asset_seed_support(self.root))
        private = self.root / 'runtime/new/assets'
        other = self.write_index(private, '31', {self.name: b'completed object', 'b' * 40: b'new'})
        self.assertIsNone(phase_asset_seed_support(self.root, asset_index_path=other))
        other.write_text(json.dumps({'objects': {'same-name-new-size': {'hash': self.name, 'size': 200}}}))
        self.assertIsNone(phase_asset_seed_support(self.root, asset_index_path=other))

    def test_multiple_complete_versions_share_one_corpus(self):
        second = self.root / 'runtime/old/gradle-user-home/caches/neoformruntime/assets'
        index = self.write_index(second, '31', {'b' * 40: b'another version'})
        self.publish([self.assets, second])
        support = phase_asset_seed_support(self.root, asset_index_path=index)
        self.assertEqual(['30', '31'], support['complete_index_ids'])
        self.assertIsNotNone(phase_asset_seed_support(self.root, index_id='31'))

    def test_incomplete_sources_are_optional_misses(self):
        (self.assets / 'objects/aa' / self.name).unlink()
        self.assertIsNone(self.publish())
        self.assertFalse((self.root / 'toolchains/shared-minecraft-assets').exists())
        self.assertIsNone(self.publish([self.root / 'missing']))

    def test_publication_requires_stopped_writer_authority_and_safe_sources(self):
        with self.assertRaises(ValueError):
            self.publish(writers_excluded=False)
        with self.assertRaises(ValueError):
            publish_phase_asset_seed(self.root, [self.assets], maintenance=None,
                                     writers_excluded=True)
        source = self.assets / 'objects/aa' / self.name
        source.unlink()
        source.symlink_to(self.root / 'outside')
        (self.root / 'outside').write_text('preserve')
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual('preserve', (self.root / 'outside').read_text())

    def test_writable_or_redirected_seed_never_enters_sandbox(self):
        self.publish()
        support = phase_asset_seed_support(self.root, asset_index_path=self.index)
        obj = support['objects_root'] / 'aa' / self.name
        obj.chmod(0o644)
        self.assertIsNone(phase_asset_seed_support(self.root, asset_index_path=self.index))
        obj.chmod(0o444)
        prefix = support['objects_root'] / 'ff'
        prefix.parent.chmod(0o755)
        prefix.rmdir()
        prefix.symlink_to(self.root)
        self.assertIsNone(phase_asset_seed_support(self.root, index_id='30'))

    def test_oversized_and_special_index_is_optional_miss(self):
        self.publish()
        bad = self.root / 'private-index.json'
        with bad.open('wb') as stream:
            stream.truncate(64 * 1024 * 1024 + 1)
        self.assertIsNone(phase_asset_seed_support(self.root, asset_index_path=bad))
        bad.unlink()
        os.mkfifo(bad)
        self.assertIsNone(phase_asset_seed_support(self.root, asset_index_path=bad))


# --- Source: test_phase_dependency_cache.py ---
import os

from pathlib import Path

import tempfile

import unittest

from unittest.mock import patch

from modport.derived_storage_reclamation import maintenance_ownership

from modport.phase_dependency_cache import (publish_phase_dependency_seed,
    phase_dependency_seed_support, phase_dependency_seed_for_workspace)

class PhaseDependencyCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.cache = self.root / 'toolchains/target-gradle-cache'
        self.modules = self.cache / 'caches/modules-2'
        self.jar = self.modules / 'files-2.1/example/library/1/download/library-1.jar'
        self.jar.parent.mkdir(parents=True)
        self.jar.write_bytes(b'completed library download')
        (self.modules / 'metadata-2.107').mkdir()
        (self.modules / 'metadata-2.107/descriptor.bin').write_bytes(b'completed dependency metadata')
        (self.modules / 'modules-2.lock').write_bytes(b'private lock')
        (self.modules / 'gc.properties').write_text('private gc')
        (self.jar.parent / 'download.lck').write_text('private artifact lock')
        (self.cache / 'private-state').write_text('preserve')
        self.addCleanup(self.make_writable)

    def make_writable(self):
        for path in self.root.rglob('*'):
            if not path.is_symlink():
                path.chmod(0o755 if path.is_dir() else 0o644)

    def publish(self, writers_excluded=True):
        with maintenance_ownership(self.root, exclusive=True) as token:
            return publish_phase_dependency_seed(self.root, self.cache, maintenance=token,
                                                  writers_excluded=writers_excluded)

    def test_completed_seed_omits_markers_and_reuses_one_copy(self):
        record = self.publish()
        seed = phase_dependency_seed_support(self.root, gradle_version='9.2.1')
        self.assertIsNotNone(seed)
        jar = seed / 'modules-2' / self.jar.relative_to(self.modules)
        self.assertEqual(self.jar.read_bytes(), jar.read_bytes())
        self.assertNotEqual(self.jar.stat().st_ino, jar.stat().st_ino)
        self.assertFalse(jar.stat().st_mode & 0o222)
        self.assertFalse(any(path.name in ('modules-2.lock', 'gc.properties', 'download.lck') for path in seed.rglob('*')))
        self.assertEqual(record, self.publish())
        self.assertEqual('preserve', (self.cache / 'private-state').read_text())
        self.assertTrue((self.modules / 'modules-2.lock').exists())
        self.assertIsNone(phase_dependency_seed_support(self.root, gradle_version='8.7'))

    def test_missing_or_writable_seed_is_miss(self):
        self.assertIsNone(phase_dependency_seed_support(self.root))
        self.publish()
        seed = self.root / 'toolchains/shared-gradle-dependencies'
        (seed / 'modules-2' / self.jar.relative_to(self.modules)).chmod(0o644)
        self.assertIsNone(phase_dependency_seed_support(self.root))

    def test_wrapper_selection_ignores_comments_and_obeys_last_declaration(self):
        self.publish()
        workspace = self.root / 'worktree'
        properties = workspace / 'gradle/wrapper/gradle-wrapper.properties'
        properties.parent.mkdir(parents=True)
        properties.write_text('# old gradle-8.7-bin.zip\n'
            'distributionUrl=https\\://services.gradle.org/distributions/gradle-9.2.1-bin.zip\n')
        self.assertIsNotNone(phase_dependency_seed_for_workspace(self.root, workspace))
        properties.write_text(properties.read_text() +
            'distributionUrl=https\\://services.gradle.org/distributions/gradle-8.7-bin.zip\n')
        self.assertIsNone(phase_dependency_seed_for_workspace(self.root, workspace))

    def test_cyclic_wrapper_metadata_is_an_optional_cache_miss(self):
        workspace = self.root / 'worktree'
        properties = workspace / 'gradle/wrapper/gradle-wrapper.properties'
        properties.parent.mkdir(parents=True)
        properties.symlink_to(properties.name)
        self.assertIsNone(phase_dependency_seed_for_workspace(self.root, workspace))

    def test_publication_requires_exclusion_and_rejects_links(self):
        with self.assertRaises(ValueError):
            self.publish(writers_excluded=False)
        outside = self.root / 'outside'
        outside.write_text('preserve')
        (self.jar.parent / 'escape').symlink_to(outside)
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual('preserve', outside.read_text())
        self.assertFalse((self.root / 'toolchains/shared-gradle-dependencies').exists())
        (self.jar.parent / 'escape').unlink()
        os.link(self.jar, self.root / 'hardlink')
        with self.assertRaises(ValueError):
            self.publish()

    def test_unreadable_subtree_does_not_produce_a_usable_seed(self):
        self.publish()
        seed = self.root / 'toolchains/shared-gradle-dependencies'
        denied = seed / 'modules-2/files-2.1'
        original = os.scandir
        def scan(path):
            if Path(path) == denied:
                raise PermissionError('cache subtree unavailable')
            return original(path)
        with patch('modport.phase_toolchain_cache.os.scandir', side_effect=scan):
            self.assertIsNone(phase_dependency_seed_support(self.root))


# --- Source: test_phase_toolchain_cache.py ---
import os

from pathlib import Path

import tempfile

import unittest

from unittest.mock import patch

from modport.derived_storage_reclamation import maintenance_ownership

from modport.phase_toolchain_cache import publish_phase_jdk_seed, phase_jdk_seed_support

class PhaseToolchainCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.cache = self.root / 'toolchains/target-contract-gradle-cache'
        self.home = self.cache / 'jdks/zulu21'
        (self.home / 'bin').mkdir(parents=True)
        (self.home / 'release').write_text('JAVA_VERSION="21.0.12.1"\nIMPLEMENTOR="Azul Systems, Inc."\n')
        (self.home / 'bin/java').write_text('completed launcher')
        (self.home / 'bin/java').chmod(0o755)
        (self.home / 'lib').mkdir()
        (self.home / 'lib/modules').write_bytes(b'completed runtime')
        (self.home / 'lib/alias').symlink_to('modules')
        (self.cache / 'jdks/zulu21.tar.gz').write_bytes(b'download archive')
        (self.cache / 'jdks/zulu21.reserved.lock').write_text('lock')
        self.addCleanup(self.make_writable)

    def make_writable(self):
        for path in self.root.rglob('*'):
            if not path.is_symlink():
                path.chmod(0o755 if path.is_dir() else 0o644)

    def publish(self):
        with maintenance_ownership(self.root, exclusive=True) as token:
            return publish_phase_jdk_seed(self.root, [self.cache], maintenance=token, writers_excluded=True)

    def test_one_completed_seed_supports_multiple_phase_homes_and_internal_links(self):
        first = self.publish()
        seed = self.root / 'toolchains/shared-java'
        self.assertEqual({'completed-jdks.json', 'jdk-0'}, {path.name for path in seed.iterdir()})
        self.assertFalse((seed / 'jdk-0/bin/java').stat().st_mode & 0o222)
        self.assertEqual(b'completed runtime', (seed / 'jdk-0/lib/alias').read_bytes())
        inode = (seed / 'jdk-0/bin/java').stat().st_ino
        self.assertEqual(first, self.publish())
        self.assertEqual(inode, (seed / 'jdk-0/bin/java').stat().st_ino)
        support = phase_jdk_seed_support(self.root)
        self.assertEqual(['/modport-shared-jdks/jdk-0'], support['installation_paths'])
        self.assertEqual(['-Dorg.gradle.java.installations.paths=/modport-shared-jdks/jdk-0'], support['gradle_arguments'])
        self.assertTrue((self.cache / 'jdks/zulu21.tar.gz').exists())
        self.assertNotEqual(inode, (self.home / 'bin/java').stat().st_ino)

    def test_missing_or_writable_seed_is_optional_miss(self):
        self.assertIsNone(phase_jdk_seed_support(self.root))
        self.publish()
        (self.root / 'toolchains/shared-java/jdk-0/lib/modules').chmod(0o644)
        self.assertIsNone(phase_jdk_seed_support(self.root))

    def test_publication_requires_exclusion_and_rejects_external_links(self):
        with maintenance_ownership(self.root, exclusive=True) as token:
            with self.assertRaises(ValueError):
                publish_phase_jdk_seed(self.root, [self.cache], maintenance=token, writers_excluded=False)
        outside = self.root / 'outside'
        outside.write_text('preserve')
        (self.home / 'lib/alias').unlink()
        (self.home / 'lib/alias').symlink_to(outside)
        with self.assertRaises(ValueError):
            self.publish()
        self.assertFalse((self.root / 'toolchains/shared-java').exists())
        self.assertEqual('preserve', outside.read_text())
        self.assertEqual([], list(self.cache.parent.glob('.pending-shared-java-*')))

    def test_cyclic_link_and_unreadable_subtree_are_optional_misses(self):
        self.publish()
        library = self.root / 'toolchains/shared-java/jdk-0/lib'
        original = os.scandir
        def scan(path):
            if Path(path) == library:
                raise PermissionError('seed subtree unavailable')
            return original(path)
        with patch('modport.phase_toolchain_cache.os.scandir', side_effect=scan):
            self.assertIsNone(phase_jdk_seed_support(self.root))
        library.chmod(0o755)
        (library / 'cycle').symlink_to('cycle')
        library.chmod(0o555)
        self.assertIsNone(phase_jdk_seed_support(self.root))


# --- Source: test_shared_build_handoff.py ---
from dataclasses import replace

import json

import os

from pathlib import Path

import shutil

import subprocess

import tempfile

import time

import unittest

from unittest.mock import patch

from modport.handlers import _sandboxed_build_command

from modport.workflow_version import newest_workflow_version

from modport.client_harness import client_harness_support_files

class SharedBuildHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.override = patch.dict(os.environ, {'MODPORT_STORAGE_ROOT': str(self.base / 'host')})
        self.override.start()
        self.addCleanup(self.override.stop)

    def operation(self, name):
        root = self.base / name
        workspace = root / 'worktree'
        workspace.mkdir(parents=True)
        (root / 'artifacts').mkdir()
        (root / 'artifacts/locked-manifest.json').write_text(json.dumps({
            'minecraft_version': '26.1', 'neoforge_version': '26.1.0.19-beta', 'gradle_version': '9.2.1'}))
        wrapper = workspace / 'gradle/wrapper/gradle-wrapper.properties'
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text('distributionUrl=https\\://services.gradle.org/distributions/gradle-9.2.1-bin.zip\n')
        (workspace / 'gradlew').write_text('''#!/bin/bash
python3 - "$@" <<'INNER'
import json,os,sys
from pathlib import Path
assert not Path('/root').exists() and not Path('/etc/shadow').exists()
cache=Path(os.environ['GRADLE_USER_HOME'])/'reuse-marker'
world=Path(os.environ['MODPORT_TARGET_RUNTIME_DIR'])/'retained-world-marker'
print(json.dumps({'cache_hit':cache.exists(),'world_hit':world.exists(),'args':sys.argv[1:],
 'world_reset':os.environ['MODPORT_WORLD_RESET'],'runtime':str(world.parent),
 'cache_inode':cache.stat().st_ino if cache.exists() else None}))
cache.write_text('downloaded once'); world.write_text('existing world')
INNER
''')
        command = SimpleNamespace(
            run_id=name, task_id='test', stage_id='test_execute', command_id=name + ':test', run_dir=str(root),
            payload={'request': {'source_repository': 'https://example.invalid/mod.git'}},
            options={'workflow_version': newest_workflow_version(), 'deadline_epoch': time.time()+120},
        )
        return root, workspace, command

    def require_namespace(self):
        if os.name == 'nt' or not shutil.which('bwrap'):
            self.skipTest('Linux namespace validation requires bubblewrap')
        probe = subprocess.run(['bwrap', '--ro-bind', '/', '/', '--unshare-pid', '/bin/true'],
                               text=True, capture_output=True)
        if probe.returncode and 'Operation not permitted' in probe.stderr:
            self.skipTest('sandbox does not permit namespace creation')
        self.assertEqual(0, probe.returncode, probe.stderr)

    def execute(self, root, workspace, operation, args):
        command = _sandboxed_build_command(root, workspace, args, operation=operation,
                                           cache_name='target-contract-gradle-cache')
        spec_path = Path(command[command.index('--spec')+1])
        spec = json.loads(spec_path.read_text())
        spec['argv'].insert(1, '--unshare-net')
        spec_path.write_text(json.dumps(spec))
        completed = subprocess.run(command, capture_output=True, text=True, timeout=25)
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        return json.loads(completed.stdout), spec

    def test_actual_two_runs_share_cache_and_world_but_keep_command_evidence(self):
        self.require_namespace()
        observations, specs = [], []
        for name in ('run-one', 'run-two'):
            root, workspace, operation = self.operation(name)
            observed, spec = self.execute(root, workspace, operation,
                ['bash', '/workspace/gradlew', '--no-build-cache', '--rerun-tasks', 'help'])
            observations.append(observed); specs.append(spec)
            self.assertTrue((root/'artifacts/shared-environments').is_dir())
        self.assertEqual([False, True], [item['cache_hit'] for item in observations])
        self.assertEqual([False, True], [item['world_hit'] for item in observations])
        self.assertEqual(['false','false'], [item['world_reset'] for item in observations])
        self.assertEqual(specs[0]['lease_paths'], specs[1]['lease_paths'])
        for item in observations:
            self.assertIn('--build-cache', item['args'])
            self.assertNotIn('--rerun-tasks', item['args'])
            self.assertFalse(any(value.startswith('-Pmodport.sessionBuildDirectory=') for value in item['args']))

    def test_actual_isolated_runtime_reuses_cache_and_preserves_both_worlds(self):
        self.require_namespace()
        observations, roots = [], []
        selection = {'environment_id': 'd' * 32, 'reason': 'Preserve failed fixture evidence'}
        for index, isolated in enumerate((False, True, True)):
            root, workspace, operation = self.operation('isolation-' + str(index))
            if isolated:
                operation = SimpleNamespace(**{**operation.__dict__, 'options': {**operation.options,
                    'target_runtime_selection': selection}})
            observed, spec = self.execute(root, workspace, operation,
                ['bash', '/workspace/gradlew', 'help'])
            observations.append(observed)
            scope_root = Path(spec['runtime_tx']['scope_root'])
            self.assertIn('/test-environments/', str(scope_root))
            roots.append(scope_root)
        self.assertEqual([False, True, True], [row['cache_hit'] for row in observations])
        self.assertEqual([False, False, True], [row['world_hit'] for row in observations])
        self.assertNotEqual(roots[0], roots[1])
        self.assertEqual(roots[1], roots[2])
        for directory in roots:
            seq = json.loads((directory / 'current.json').read_text())['seq']
            self.assertEqual('existing world', (directory / 'committed' / str(seq) / 'retained-world-marker').read_text())

    def test_actual_client_launcher_routes_old_direct_wrapper_through_host_protocol(self):
        self.require_namespace()
        root, workspace, operation = self.operation('client')
        files = client_harness_support_files(workflow_version=newest_workflow_version())
        for name in ('launch.py','preflight.py'):
            (workspace/name).write_text(files[name])
        # Existing launcher skips display setup when DISPLAY is supplied; the
        # workload itself is a harmless wrapper probe, not a game acceptance.
        command = _sandboxed_build_command(root, workspace,
            ['python3','/workspace/launch.py','--timeout','20','--','/workspace/gradlew',
             '-g/unwanted-private-cache','--no-build-cache','--rerun-tasks','help'],
            operation=operation, environment={'DISPLAY':':999'}, cache_name='target-contract-gradle-cache')
        spec_path = Path(command[command.index('--spec')+1]); spec=json.loads(spec_path.read_text())
        spec['argv'].insert(1,'--unshare-net'); spec_path.write_text(json.dumps(spec))
        completed=subprocess.run(command,text=True,capture_output=True,timeout=30)
        self.assertEqual(0,completed.returncode,completed.stdout+completed.stderr)
        observed=next(json.loads(line) for line in completed.stdout.splitlines() if line.startswith('{"cache_hit"'))
        self.assertIn('/gradle-cache',observed['args'])
        self.assertNotIn('-g/unwanted-private-cache',observed['args'])
        self.assertNotIn('--rerun-tasks',observed['args'])

    def test_reset_option_is_explicit_and_does_not_delete_world_in_host_preparation(self):
        root, workspace, operation = self.operation('reset')
        from modport.target_runtime import prepare_target_runtime
        directory, _ = prepare_target_runtime(root, operation)
        marker=directory/'world'; marker.write_text('preserve until adapter explicitly resets')
        request={**operation.payload['request'], 'test_world_reset': True}
        other=SimpleNamespace(**{**operation.__dict__, 'payload': {'request':request}})
        command=_sandboxed_build_command(root,workspace,['bash','/workspace/gradlew','help'],operation=other)
        spec=json.loads(Path(command[command.index('--spec')+1]).read_text())
        self.assertTrue(marker.exists())
        position=spec['argv'].index('MODPORT_WORLD_RESET')
        self.assertEqual('true',spec['argv'][position+1])


# --- Source: test_shared_environment.py ---
from contextlib import nullcontext

import json

import os

from pathlib import Path

import signal

import subprocess

import sys

import tempfile

import threading

import time

import unittest

from concurrent.futures import ThreadPoolExecutor

from types import SimpleNamespace

from unittest.mock import patch

from modport import shared_environment as shared

class SharedEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.storage = self.root / 'host'
        self.override = patch.dict(os.environ, {'MODPORT_STORAGE_ROOT': str(self.storage)})
        self.override.start()
        self.addCleanup(self.override.stop)

    def run_root(self, name, *, repository='https://example.test/mod', gradle='8.14', mc='26.1'):
        run = self.root / name
        (run / 'artifacts').mkdir(parents=True)
        (run / 'artifacts/locked-manifest.json').write_text(json.dumps({
            'minecraft_version': mc, 'neoforge_version': '26.1.0-beta',
            'gradle_version': gradle,
            'request': {'source_repository': repository, 'source_revision': name}}))
        return run

    def layout(self, name='run'):
        return shared.shared_environment_layout(self.run_root(name))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'POSIX wrapper cancellation')
    def test_shell_timeout_releases_shared_lease_inside_same_sdk_attempt(self):
        from modport.opencode_shell_mcp import _run, build_sandbox_session
        root = self.run_root('sdk-tool-timeout')
        ws = root / '.modport/sdk/workspaces/author/workspace'
        ws.mkdir(parents=True)
        session = build_sandbox_session(root, ws, 'cleanup-probe:author:1', 20.0, storage_root_override=self.storage)
        with patch('modport.handlers._sandboxed_build_command', side_effect=lambda _r, _w, argv, **kwargs: argv):
            failed = _run(session, 'python3 -c "import time; time.sleep(10)"', 1)
            markers_after_timeout = len(list((self.storage / '.modport-shared-locks').rglob('occupied.json')))
            following = _run(session, 'printf shared-reused', 3)
        self.assertTrue(failed['timed_out'], repr(failed))
        self.assertIsNone(failed['exit_code'])
        self.assertEqual(0, markers_after_timeout)
        self.assertEqual(0, following['exit_code'], repr(following))
        self.assertEqual('shared-reused', following['stdout'])

    def wrapper(self, layout, code, *, name='command', deadline=None):
        return shared.prepare_leased_command([sys.executable, '-c', code],
            layout=layout, cwd=self.root, spec_path=self.root / (name + '.json'),
            deadline_epoch=deadline if deadline is not None else time.time() + 10)

    def start(self, argv):
        process = subprocess.Popen(argv, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.stop, process)
        return process

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        for pipe in (process.stdout, process.stderr):
            if pipe is not None and not pipe.closed:
                pipe.close()

    def wait_file(self, path, process):
        until = time.monotonic() + 5
        while time.monotonic() < until:
            if path.exists() and path.stat().st_size:
                return
            if process.poll() is not None:
                self.fail('wrapper exited before child started: ' + process.communicate()[1].decode())
            time.sleep(0.01)
        self.fail('child did not start within bounded test wait')

    def test_layout_reuses_versions_across_runs_and_preserves_world(self):
        first = self.layout('one')
        second = self.layout('two')
        self.assertEqual(first, second)
        self.assertEqual(first.environment_root,
            self.storage / 'test-environments/26.1/neoforge-26.1.0-beta')
        self.assertEqual(first.gradle_user_home, self.storage / 'cache/gradle/8.14')
        with shared.shared_environment_lease(first.storage_root, first.lease_paths,
                                              deadline_epoch=time.time() + 5):
            world = first.environment_root / 'world'
            world.mkdir(parents=True)
            (world / 'level.dat').write_bytes(b'preserved world')
        with shared.shared_environment_lease(second.storage_root, second.lease_paths,
                                              deadline_epoch=time.time() + 5):
            self.assertEqual((world / 'level.dat').read_bytes(), b'preserved world')
        reset = shared.shared_environment_layout(self.root / 'two', options={'reset_world': True})
        self.assertTrue(reset.reset_world)
        self.assertEqual((world / 'level.dat').read_bytes(), b'preserved world')
        other = shared.shared_environment_layout(self.run_root('three', repository='https://example.test/other'))
        self.assertEqual(first.environment_root, other.environment_root)
        self.assertEqual(first.gradle_user_home, other.gradle_user_home)
        self.assertNotEqual(first.project_cache_root, other.project_cache_root)

    def test_prerequisite_wrapper_version_without_locked_stack(self):
        tree = self.root / 'project'
        wrapper = tree / 'gradle/wrapper/gradle-wrapper.properties'
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text('distributionUrl=https\\://services.gradle.org/distributions/gradle-8.12-bin.zip\n')
        layout = shared.shared_environment_layout(self.root / 'not-submitted', worktree=tree)
        self.assertEqual(layout.gradle_user_home, self.storage / 'cache/gradle/8.12')
        self.assertIsNone(layout.environment_root)
        self.assertIsNone(layout.minecraft_artifacts_root)
        self.assertIsNone(layout.project_build_root)

    def test_host_root_selection_for_checkout_and_installed_application(self):
        with patch.dict(os.environ, {'MODPORT_STORAGE_ROOT': ''}):
            self.assertEqual(shared.storage_root(), Path(shared.__file__).absolute().parents[2])
            with patch.object(shared, '__file__', str(self.root / 'installed/modport/shared_environment.py')):
                with patch('modport.user_paths.data_root', return_value=self.root / 'application-data'):
                    self.assertEqual(shared.storage_root(), self.root / 'application-data')

    def test_active_owner_uses_sdk_identity_instead_of_original_artifact_identity(self):
        from modport.sdk_compat import sdk_state_db_path
        run = self.run_root('owner')
        operation = SimpleNamespace(run_dir=str(run), command_id='original-artifact-command')
        context = SimpleNamespace(command=SimpleNamespace(execution_id='current-sdk-child',
                correlation_id='sdk-run', payload={'run_dir': str(run)}),
            source_id='host-storage-id',
            lease=SimpleNamespace(execution_id='current-sdk-child', attempt=2, fence=7),
            activity=SimpleNamespace(source_id='collector-id',
                journal=SimpleNamespace(source_id='host-storage-id', state_path=str(sdk_state_db_path(run))),
                identity=SimpleNamespace(run_id='sdk-run', task_id='sdk-task')))
        with patch('modport.execution_budget.current_sdk_context', return_value=context):
            owner = shared.active_shared_environment_owner(operation)
        self.assertEqual(owner['execution_id'], 'current-sdk-child')
        self.assertEqual(owner['source_id'], 'host-storage-id')
        self.assertEqual((owner['attempt'], owner['fence']), (2, 7))

    def test_active_owner_uses_published_binding_when_recorder_unavailable(self):
        from modport.sdk_compat import sdk_state_db_path
        run = self.run_root('owner-binding')
        binding = run / 'artifacts/monitor/sdk-observation-binding.json'
        binding.parent.mkdir()
        binding.write_text(json.dumps({'run_id': 'sdk-run', 'storage': {
            'state_path': str(sdk_state_db_path(run)), 'source_id': 'host-storage-id'}}))

        class Unavailable:
            def __getattr__(self, name):
                return lambda *_: None

        operation = SimpleNamespace(run_dir=str(run), command_id='original-provenance')
        context = SimpleNamespace(command=SimpleNamespace(execution_id='current-sdk-child',
                payload={'run_dir': str(run)}),
            lease=SimpleNamespace(execution_id='current-sdk-child', attempt=2, fence=7),
            activity=Unavailable())
        with patch('modport.execution_budget.current_sdk_context', return_value=context):
            owner = shared.active_shared_environment_owner(operation)
        self.assertEqual(owner['source_id'], 'host-storage-id')
        self.assertEqual(owner['run_id'], 'sdk-run')
        self.assertIsNone(owner['task_id'])

    def test_unsafe_paths_and_component_aliases(self):
        self.assertNotEqual(shared.encoded_component('Repo'), shared.encoded_component('repo'))
        self.assertNotIn('/', shared.encoded_component('../../con'))
        self.assertNotIn(shared.encoded_component('..'), {'.', '..'})
        outside = self.root / 'outside'
        outside.mkdir()
        self.storage.mkdir()
        (self.storage / 'cache').symlink_to(outside, target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            self.layout()
        self.assertEqual(list(outside.iterdir()), [])
        with patch.dict(os.environ, {'MODPORT_STORAGE_ROOT': str(self.root / '..' / 'escape')}):
            with self.assertRaises(ValueError):
                shared.storage_root()

    def test_occupied_marker_prevents_unconfirmed_reuse(self):
        layout = self.layout()
        with shared.shared_environment_lease(layout.storage_root, layout.lease_paths,
                                             deadline_epoch=time.time() + 5) as paths:
            paths[0].with_name('occupied.json').write_text('{"cleanup_confirmed": false}')
        with self.assertRaises(shared.SharedEnvironmentOccupied):
            with shared.shared_environment_lease(layout.storage_root, layout.lease_paths,
                                                 deadline_epoch=time.time() + 5):
                self.fail('unconfirmed environment was reused')

    def test_lock_wait_uses_original_deadline_and_cancellation(self):
        layout = self.layout()
        with shared.shared_environment_lease(layout.storage_root, layout.lease_paths,
                                             deadline_epoch=time.time() + 5):
            failures = []

            def wait():
                try:
                    with shared.shared_environment_lease(layout.storage_root, layout.lease_paths,
                                                         deadline_epoch=time.time() + 0.15):
                        failures.append('unexpected acquisition')
                except TimeoutError:
                    failures.append('deadline')

            waiter = threading.Thread(target=wait)
            waiter.start()
            waiter.join(timeout=2)
            self.assertFalse(waiter.is_alive())
            self.assertEqual(failures, ['deadline'])
            with self.assertRaises(shared.SharedEnvironmentCancelled):
                with shared.shared_environment_lease(layout.storage_root, layout.lease_paths,
                                                     deadline_epoch=time.time() + 5,
                                                     is_active=lambda: False):
                    self.fail('revoked authority acquired a lease')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux descendant containment path')
    def test_two_real_commands_are_serialized(self):
        layout = self.layout()
        events = self.root / 'events.jsonl'
        code = ("import json,time; from pathlib import Path; "
                f"p=Path({str(events)!r}); "
                "f=p.open('a'); f.write(json.dumps(['start',time.time()])+'\\n'); f.flush(); "
                "time.sleep(.25); f.write(json.dumps(['end',time.time()])+'\\n'); f.close()")
        first = self.start(self.wrapper(layout, code, name='first'))
        self.wait_file(events, first)
        second = self.start(self.wrapper(layout, code, name='second'))
        for process in (first, second):
            output, error = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, error.decode())
        records = [json.loads(line) for line in events.read_text().splitlines()]
        self.assertEqual([entry[0] for entry in records], ['start', 'end', 'start', 'end'])
        self.assertGreaterEqual(records[2][1], records[1][1])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux descendant containment path')
    def test_detached_descendant_stops_before_lease_reuse(self):
        layout = self.layout()
        pid_file = self.root / 'detached.pid'
        code = ("import os,time; from pathlib import Path; pid=os.fork(); "
                "\nif pid == 0:\n os.setsid(); os.close(1); os.close(2); time.sleep(30); os._exit(0)\n"
                f"Path({str(pid_file)!r}).write_text(str(pid))")
        process = self.start(self.wrapper(layout, code))
        output, error = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, error.decode())
        self.assertFalse(Path('/proc').joinpath(pid_file.read_text()).exists())
        with shared.shared_environment_lease(layout.storage_root, layout.lease_paths,
                                             deadline_epoch=time.time() + 5):
            pass

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux cancellation containment path')
    def test_cancel_and_deadline_stop_child_before_unlock(self):
        layout = self.layout()
        for trigger in ('cancel', 'deadline'):
            with self.subTest(trigger=trigger):
                pid_file = self.root / (trigger + '.pid')
                code = ("import os,time; from pathlib import Path; "
                        f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)")
                argv = self.wrapper(layout, code, name=trigger,
                    deadline=time.time() + (1.5 if trigger == 'deadline' else 10))
                process = self.start(argv)
                self.wait_file(pid_file, process)
                if trigger == 'cancel':
                    process.send_signal(signal.SIGTERM)
                output, error = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 1)
                self.assertIn(b'Cancelled' if trigger == 'cancel' else b'TimeoutError', error)
                self.assertFalse((Path('/proc') / pid_file.read_text()).exists())
                with shared.shared_environment_lease(layout.storage_root, layout.lease_paths,
                                                     deadline_epoch=time.time() + 5):
                    pass

    @unittest.skipUnless(sys.platform.startswith('linux'), 'actual SDK Linux supervisor cancellation')
    def test_sdk_sigkill_cleanup_reconciles_exact_occupied_owner(self):
        self.assert_sdk_cleanup_reconciles_owner(settlement_notes=True)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'actual SDK Linux supervisor cancellation')
    def test_sdk_activity_cleanup_releases_real_wrapper_without_settlement_notes(self):
        self.assert_sdk_cleanup_reconciles_owner(settlement_notes=False)

    def assert_sdk_cleanup_reconciles_owner(self, *, settlement_notes):
        from dispatcher_sdk import run_supervised_subprocess
        from modport.sdk_compat import open_sdk_state_readonly, sdk_state_db_path
        from modport.sdk_workflows import open_modport_workflow_engine
        run = self.run_root('sdk-cancel')
        layout = shared.shared_environment_layout(run)
        cancelled_flag = threading.Event()
        engine = open_modport_workflow_engine(run, enable_dbos=False)
        try:
            engine.store.create_or_get_run('shared-sdk-test', 'modport_migration_workflow', {'run_id': 'shared-sdk-test'})
            source_id = f'modport-workflow-engine:{run.resolve()}'
            exec_id = 'sdk-shared-execution'
            original_owner = {
                'run_dir': str(run.resolve()), 'run_id': 'shared-sdk-test',
                'state_path': str(sdk_state_db_path(run.resolve())),
                'source_id': source_id,
                'execution_id': exec_id,
                'attempt': 1, 'fence': 1,
            }
            child_file = run / 'sdk-child.pid'
            code = ("import os,time; from pathlib import Path; "
                    f"Path({str(child_file)!r}).write_text(str(os.getpid())); time.sleep(30)")
            argv = shared.prepare_leased_command(
                [sys.executable, '-c', code], layout=layout,
                cwd=run, spec_path=run / 'shared-command.json',
                deadline_epoch=time.time() + 30, owner=original_owner,
            )

            def _run_supervised():
                res = run_supervised_subprocess(
                    argv, cwd=run, timeout_seconds=30,
                    cancel_check=cancelled_flag.is_set, receipt_dir=run / 'receipts',
                )
                engine.store.record_trace('shared-sdk-test', 'process_cleanup', payload={
                    'execution_id': exec_id, 'attempt': 1, 'fence': 1,
                    'state': 'confirmed' if res.reaped else 'unknown',
                })
                return res

            with ThreadPoolExecutor(max_workers=1) as pool:
                work = pool.submit(_run_supervised)
                until = time.monotonic() + 10
                while not child_file.exists() and time.monotonic() < until:
                    if work.done():
                        self.fail('SDK worker stopped before wrapper child started: ' + str(work.result()))
                    time.sleep(0.02)
                self.assertTrue(child_file.exists(), 'actual SDK worker did not launch child')
                cancelled_flag.set()
                work.result(timeout=10)
                self.assertFalse((Path('/proc') / child_file.read_text()).exists())

            conn = open_sdk_state_readonly(sdk_state_db_path(run))
            try:
                rows = conn.execute(
                    "SELECT event_type, payload_json FROM wf_trace WHERE run_id = ? AND event_type = 'process_cleanup'",
                    ('shared-sdk-test',),
                ).fetchall()
            finally:
                conn.close()
            self.assertTrue(any(
                json.loads(r['payload_json']).get('execution_id') == exec_id
                and json.loads(r['payload_json']).get('attempt') == 1
                and json.loads(r['payload_json']).get('fence') == 1
                and json.loads(r['payload_json']).get('state') == 'confirmed'
                for r in rows
            ), rows)

            bad_marker = shared._lock_path(layout.storage_root, layout.lease_paths[0]).with_name('occupied.json')
            bad_marker.parent.mkdir(parents=True, exist_ok=True)
            bad_marker.write_text(json.dumps({
                'cleanup_confirmed': False,
                'owner': {**original_owner, 'fence': 2},
            }))
            with self.assertRaises(shared.SharedEnvironmentOccupied):
                with shared.shared_environment_lease(layout.storage_root, layout.lease_paths,
                                                     deadline_epoch=time.time() + 10):
                    self.fail('cleanup from another SDK generation admitted reuse')
            bad_marker.write_text(json.dumps({'cleanup_confirmed': False, 'owner': original_owner}))
            if not settlement_notes:
                result = subprocess.run(self.wrapper(layout, 'print("reused after native cleanup")'),
                    cwd=self.root, capture_output=True, text=True, timeout=10)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual('reused after native cleanup', result.stdout.strip())
            with shared.shared_environment_lease(layout.storage_root, layout.lease_paths,
                                                 deadline_epoch=time.time() + 10):
                self.assertEqual(list((layout.storage_root / '.modport-shared-locks').rglob('occupied.json')), [])
        finally:
            engine.close()

    def test_activity_cleanup_requires_exact_phase_proof_without_complete_report(self):
        import sqlalchemy as sa
        from dispatcher_sdk.core.db import wf_trace
        from modport.sdk_compat import sdk_state_db_path
        from modport.sdk_workflows import open_modport_workflow_engine
        run = self.run_root('phase-proof')
        engine = open_modport_workflow_engine(run, enable_dbos=False)
        try:
            engine.store.create_or_get_run('run', 'modport_migration_workflow', {'run_id': 'run'})
            owner = {'run_dir': str(run.resolve()), 'run_id': 'run',
                'state_path': str(sdk_state_db_path(run.resolve())),
                'source_id': f'modport-workflow-engine:{run.resolve()}',
                'execution_id': 'execution', 'attempt': 2, 'fence': 3}
            self.assertFalse(shared._sdk_cleanup_confirmed(owner, time.time() + 5, lambda: True))
            base_payload = {'execution_id': 'execution', 'attempt': 2, 'fence': 3,
                            'state': 'confirmed', 'source': 'runtime_supervisor_reaped'}
            engine.store.record_trace('run', 'process_cleanup', payload=base_payload)
            self.assertTrue(shared._sdk_cleanup_confirmed(owner, time.time() + 5, lambda: True))

            for variant in [
                {'execution_id': 'another-execution', 'attempt': 2, 'fence': 3, 'state': 'confirmed'},
                {'execution_id': 'execution', 'attempt': 1, 'fence': 3, 'state': 'confirmed'},
                {'execution_id': 'execution', 'attempt': 2, 'fence': 4, 'state': 'confirmed'},
                {'execution_id': 'execution', 'attempt': 2, 'fence': 3, 'state': 'unknown'},
            ]:
                with self.subTest(variant=variant):
                    with engine.store.transaction() as conn:
                        conn.execute(sa.delete(wf_trace))
                    engine.store.record_trace('run', 'process_cleanup', payload=variant)
                    self.assertFalse(shared._sdk_cleanup_confirmed(owner, time.time() + 5, lambda: True))
            with engine.store.transaction() as conn:
                conn.execute(sa.delete(wf_trace))
            engine.store.record_trace('run', 'terminal', payload=base_payload)
            self.assertFalse(shared._sdk_cleanup_confirmed(owner, time.time() + 5, lambda: True))
        finally:
            engine.close()


# --- Source: test_shared_java_preparation.py ---
import json

import os

from pathlib import Path

import subprocess

import tempfile

import time

import unittest

from unittest.mock import Mock, patch

from modport.build_environment import step_environment
from modport.handlers import _locked_java_home

from modport.models import LockedManifest, MigrationRequest

from modport.shared_gradle import shared_layout

from modport.workflow_version import newest_workflow_version

class SharedJavaPreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        override = patch.dict(os.environ, {'MODPORT_STORAGE_ROOT': str(self.base / 'host')})
        override.start()
        self.addCleanup(override.stop)
        self.root, self.sha = make_run_root(self.base, run_id='run')
        self.request = {
            'mod_id': 'probe', 'source_repository': 'https://example.invalid/probe.git',
            'source_minecraft': '1.20.1', 'target_minecraft': '26.1.2',
            'source_loader': 'forge', 'target_loader': 'neoforge',
            'source_loader_version': '47.0.1', 'target_loader_version': '26.1.2.106',
            'source_revision': 'a' * 40, 'target_java': '25',
        }
        self.mdk = self.root / 'toolchains/mdk'
        (self.mdk / 'gradle/wrapper').mkdir(parents=True)
        (self.mdk / 'gradle/wrapper/gradle-wrapper.properties').write_text(
            'distributionUrl=https\\://services.gradle.org/distributions/gradle-9.2.1-bin.zip\n')
        (self.mdk / 'build.gradle').write_text('java { toolchain { languageVersion = JavaLanguageVersion.of(25) } }\n')
        self.command = SimpleNamespace(
            run_id='run', task_id='environment', stage_id='environment', command_id='prepare:java',
            run_dir=str(self.root), payload={'request': self.request},
            options={'workflow_version': newest_workflow_version(), 'deadline_epoch': time.time() + 120},
        )

    def lock(self, version=59, gradle='9.2.1'):
        value = LockedManifest(request=MigrationRequest.from_mapping(self.request),
            minecraft_version='26.1.2', neoforge_version='26.1.2.106',
            source_commit='a' * 40, java_version='25', gradle_version=gradle,
            java_toolchain={'executable': 'jdks/install-release-vendor-arch/bin/java'},
            workflow_version=version).to_dict()
        (self.root / 'artifacts/locked-manifest.json').write_text(json.dumps(value))
        return value

    def executable(self, home):
        path = home / 'jdks/install-release-vendor-arch/bin/java'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('disposable launcher fixture; never executed')
        return path

    def test_handler_bootstrap_probe_and_manifest_use_actual_wrapper_shared_home(self):
        selected = shared_layout(self.root, self.mdk, self.command)
        self.assertEqual(self.base / 'host/cache/gradle/9.2.1', selected.gradle_user_home)
        stale = self.executable(self.root / 'toolchains/gradle-cache')
        acquired = self.executable(selected.gradle_user_home)
        calls = []

        def execute(arguments, **kwargs):
            calls.append((arguments, kwargs))
            output = ('openjdk version "25.0.1"' if kwargs['log'].name.startswith('mdk-java-version-')
                      else 'b' * 40 if 'rev-parse' in arguments else '')
            return subprocess.CompletedProcess(arguments, 0, output, '')

        def sandbox(root, worktree, arguments, **kwargs):
            self.assertEqual(selected.gradle_user_home,
                             shared_layout(root, worktree).gradle_user_home)
            return ['bwrap', *arguments]

        ctx = make_step_context(
            self.root,
            ticket_id='environment',
            role='environment',
            base_sha=self.sha,
            input_artifacts={'source_evidence': (json.dumps({'source_commit': 'a' * 40, 'request': self.request}), '.modport/in/source.json')},
        )
        with patch('modport.build_environment._resolve_neoforge_metadata', return_value=(
                b'<metadata><versioning><versions><version>26.1.2.106</version></versions></versioning></metadata>', {})), \
                patch('modport.build_environment._host_environment_build_cache', return_value=None), \
                patch('modport.build_environment._exec', side_effect=execute), \
                patch('modport.build_environment._sandboxed_build_command', side_effect=sandbox), \
                patch('modport.build_environment._hash_sandbox_java', return_value='supplied-provenance') as bookkeeping:
            result = step_environment.fn(ctx, source={'mod_id': 'probe', 'source_commit': 'a' * 40, 'target_minecraft': '26.1.2'})
        self.assertEqual('9.2.1', result['gradle_version'])
        version_calls = [args for args, kwargs in calls if kwargs['log'].name.startswith('mdk-java-version-')]
        self.assertEqual([['bwrap', '/gradle-cache/jdks/install-release-vendor-arch/bin/java', '-version']], version_calls)
        bookkeeping.assert_called_once_with(selected.gradle_user_home, acquired.relative_to(selected.gradle_user_home))
        manifest = json.loads((self.root / 'artifacts/locked-manifest.json').read_text())
        self.assertEqual('9.2.1', manifest['gradle_version'])
        self.assertEqual(acquired.relative_to(selected.gradle_user_home).as_posix(), manifest['java_toolchain']['executable'])
        self.assertEqual(acquired.parent.parent, _locked_java_home(self.root))
        self.assertTrue(stale.is_file())

    def test_locked_latest_uses_shared_cache_and_only_carried_predecessor_can_fallback(self):
        self.lock(newest_workflow_version())
        self.executable(self.root / 'toolchains/gradle-cache')
        with self.assertRaisesRegex(RuntimeError, 'unavailable'):
            _locked_java_home(self.root)
        # Stale carried-run metadata never redirects verified lookup to private Run storage.
        archive = self.root / 'artifacts/continuations/carried/run.json'
        archive.parent.mkdir(parents=True)
        archive.write_text(json.dumps({'run_id': 'carried', 'run_dir': str(self.root),
                                       'definition': {'workflow_version': newest_workflow_version()}}))
        (self.root / 'run.json').write_text(json.dumps({
            'run_id': 'current', 'run_dir': str(self.root),
            'definition': {'workflow_version': newest_workflow_version()},
            'continuation': {'previous_run_id': 'carried'},
        }))
        with patch.dict(os.environ, {'MODPORT_CARRIED_RUN_DIR': str(self.root)}):
            with self.assertRaisesRegex(RuntimeError, 'unavailable'):
                _locked_java_home(self.root)
        shared = self.executable(self.base / 'host/cache/gradle/9.2.1')
        self.assertEqual(shared.parent.parent, _locked_java_home(self.root))



    def test_locked_lookup_rejects_relative_escape_and_symlink_before_fallback(self):
        value = self.lock(newest_workflow_version())
        self.executable(self.root / 'toolchains/gradle-cache')
        shared = self.executable(self.base / 'host/cache/gradle/9.2.1')
        shared.unlink()
        shared.symlink_to('/bin/true')
        with self.assertRaises(OSError):
            _locked_java_home(self.root)
        value['java_toolchain']['executable'] = '../escape/bin/java'
        (self.root / 'artifacts/locked-manifest.json').write_text(json.dumps(value))
        with self.assertRaisesRegex(RuntimeError, 'escapes'):
            _locked_java_home(self.root)


# --- Source: test_check_cache.py ---
from hashlib import sha256

import json

from pathlib import Path

import subprocess

import tempfile

import unittest

from unittest.mock import patch

from modport.check_cache import (
    CacheUnavailable,
    load_static_scan,
    prepare_static_scan,
    publish_static_scan,
    static_scan_config,
)

from modport.deterministic_stages import step_mod_scan
from modport.skill_runtime import TRUSTED_SCANNER

class CheckCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "worktree"
        self.workspace.mkdir()
        (self.workspace / "Example.java").write_text(
            "class Example { OldApi value; }\n", encoding="utf-8")
        self.rules = self.root / "rules.json"
        self.identities = {"source": {"java": "17"}, "target": {"java": "25"}}
        self.rules.write_text(json.dumps({
            "schema_version": 1,
            **self.identities,
            "rules": [{"id": "old-api", "files": ["*.java"]}],
            "manual_checks": [],
            "known_gaps": [],
        }), encoding="utf-8")
        self.scanner = self.root / "scanner.py"
        self.scanner.write_text("# trusted scanner fixture\n", encoding="utf-8")
        self.store = self.root / "check-cache"
        self.config = static_scan_config()
        self.candidate = {"kind": "git_commit", "value": "a" * 40}

    def key(self, **overrides):
        values = {
            "workspace": self.workspace,
            "kind": "java",
            "candidate_identity": self.candidate,
            "identities": self.identities,
            "bundle_sha256": "b" * 64,
            "rules_path": self.rules,
            "expected_rules_sha256": sha256(self.rules.read_bytes()).hexdigest(),
            "scanner_path": self.scanner,
            "config": self.config,
        }
        values.update(overrides)
        return prepare_static_scan(**values)

    def report(self):
        return {
            "schema_version": 1,
            "source": self.identities["source"],
            "target": self.identities["target"],
            "root": str(self.workspace),
            "rules_sha256": sha256(self.rules.read_bytes()).hexdigest(),
            "scan_complete": True,
            "knowledge_entries": [],
            "known_gaps": [],
            "manual_checks": [],
            "rules": [],
            "findings": [],
            "scanned_files": [{"path": "Example.java", "sha256": sha256(
                (self.workspace / "Example.java").read_bytes()).hexdigest()}],
            "skipped": [],
            "scope": {
                "excluded_directory_names": self.config["excluded_directory_names"],
                "files_without_applicable_rules": 0,
                "excluded_directories": 0,
                "max_file_bytes": self.config["max_file_bytes"],
                "max_findings": self.config["max_findings"],
            },
        }

    def test_complete_report_round_trips_as_reuse_not_execution_or_acceptance(self):
        key = self.key()
        stored = publish_static_scan(self.store, key, self.report(),
                                     workspace=self.workspace, config=self.config)
        loaded = load_static_scan(self.store, key, workspace=self.workspace,
                                  config=self.config)

        self.assertEqual(stored["status"], "stored")
        self.assertIsNotNone(loaded)
        report, observation = loaded
        self.assertEqual(report["root"], str(self.workspace))
        self.assertEqual(observation["status"], "hit")
        self.assertTrue(observation["reused_result"])
        self.assertFalse(observation["scan_executed"])
        self.assertFalse(observation["counts_as_new_execution"])
        self.assertFalse(observation["acceptance_evidence"])

    def test_fingerprint_covers_content_versions_rules_scanner_environment_and_config(self):
        original = self.key().fingerprint
        (self.workspace / "Example.java").write_text("class Example { NewApi value; }\n")
        self.assertNotEqual(original, self.key().fingerprint)
        (self.workspace / "Example.java").write_text("class Example { OldApi value; }\n")

        changed_identity = {"source": {"java": "21"}, "target": {"java": "25"}}
        self.assertNotEqual(original, self.key(identities=changed_identity).fingerprint)
        self.assertNotEqual(original, self.key(bundle_sha256="c" * 64).fingerprint)
        self.scanner.write_text("# changed trusted scanner\n")
        self.assertNotEqual(original, self.key().fingerprint)
        self.scanner.write_text("# trusted scanner fixture\n")
        changed_config = {**self.config, "max_findings": 9999}
        self.assertNotEqual(original, self.key(config=changed_config).fingerprint)
        with patch("modport.check_cache._runtime_identity",
                   return_value={"implementation": "different"}):
            self.assertNotEqual(original, self.key().fingerprint)

    def test_rules_digest_mismatch_and_workspace_symlink_disable_cache(self):
        with self.assertRaisesRegex(CacheUnavailable, "rules_digest_mismatch"):
            self.key(expected_rules_sha256="0" * 64)
        linked = self.workspace / "Linked.java"
        linked.symlink_to(self.workspace / "Example.java")
        with self.assertRaisesRegex(CacheUnavailable, "workspace_symlink_rejected"):
            self.key()

    def test_applicable_file_read_is_bounded(self):
        (self.workspace / "Huge.java").write_bytes(
            b"x" * (self.config["max_file_bytes"] + 1))
        with self.assertRaisesRegex(CacheUnavailable, "file_limit_exceeded"):
            self.key()

    def test_incomplete_report_is_never_published(self):
        report = self.report()
        report["scan_complete"] = False
        report["skipped"] = [{"path": "Example.java", "reason": "incomplete"}]
        with self.assertRaisesRegex(CacheUnavailable, "scan_incomplete"):
            publish_static_scan(self.store, self.key(), report,
                                workspace=self.workspace, config=self.config)
        self.assertFalse(self.store.exists())

    def test_tampered_cached_report_is_rejected(self):
        key = self.key()
        stored = publish_static_scan(self.store, key, self.report(),
                                     workspace=self.workspace, config=self.config)
        object_path = self.store / "static-scan-v1" / "objects" / (
            stored["report_sha256"] + ".json")
        value = json.loads(object_path.read_text())
        value["findings"] = [{"rule_id": "forged"}]
        object_path.write_text(json.dumps(value))

        with self.assertRaisesRegex(CacheUnavailable, "cache_report_digest_mismatch"):
            load_static_scan(self.store, key, workspace=self.workspace,
                             config=self.config)

    def test_digest_matching_non_object_report_is_rejected(self):
        key = self.key()
        publish_static_scan(self.store, key, self.report(),
                            workspace=self.workspace, config=self.config)
        cache_root = self.store / "static-scan-v1"
        manifest_path = cache_root / "keys" / f"java-{key.fingerprint}.json"
        manifest = json.loads(manifest_path.read_text())
        report_raw = b"[]"
        report_digest = sha256(report_raw).hexdigest()
        (cache_root / "objects" / f"{report_digest}.json").write_bytes(report_raw)
        manifest["report_sha256"] = report_digest
        manifest["report_size"] = len(report_raw)
        manifest_path.write_text(json.dumps(manifest))

        with self.assertRaisesRegex(CacheUnavailable, "cache_report_invalid"):
            load_static_scan(self.store, key, workspace=self.workspace,
                             config=self.config)

class SkillRuntimeCacheIntegrationTests(unittest.TestCase):
    def test_step_mod_scan_runs_trusted_scanner_on_ephemeral_workspace_and_reports_findings_and_incomplete_scans(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            run_root, sha = make_run_root(base, run_id="scan-run", files={"Example.java": "class Example { OldApi value; }\n"})
            identities = {"source": {"java": "17"}, "target": {"java": "25"}}
            rule = {
                "id": "old-api", "category": "api", "summary": "old",
                "recommendation": "inspect", "verification": "compile",
                "evidence": [{"source": "https://example.invalid", "locator": "v1", "supports": "fixture"}],
                "files": ["*.java"], "pattern": "OldApi", "flags": [],
                "examples": {"match": ["OldApi"], "no_match": ["NewApi"]},
            }
            rules_dir = run_root / "artifacts/skills/java"
            rules_dir.mkdir(parents=True, exist_ok=True)
            (rules_dir / "rules.json").write_text(
                json.dumps({"schema_version": 1, **identities, "rules": [rule], "manual_checks": [], "known_gaps": []}),
                encoding="utf-8",
            )
            resolved_doc = {
                "identities": {"java": identities},
                "skill_references": {"java": {"path": "artifacts/skills/java"}},
            }
            ctx = make_step_context(
                run_root,
                ticket_id="mod_scan",
                role="mod_scan",
                base_sha=sha,
                input_artifacts={"resolved_skills": (json.dumps(resolved_doc), ".modport/in/resolved-skills.json")},
            )
            out = step_mod_scan.fn(ctx, source={"source_commit": sha}, skills={})
            self.assertTrue(out["scan_complete"])
            self.assertEqual(sha, out["candidate_commit"])
            self.assertGreaterEqual(out["finding_count"], 1)
            report = json.loads((ctx.workspace / ".modport/out/mod-scan.json").read_text(encoding="utf-8"))
            self.assertEqual({"kind": "git_commit", "value": sha}, report["candidate_identity"])

            # Binary/NUL file causes incomplete scan
            (ctx.workspace / "Example.java").write_bytes(b"OldApi\x00")
            out2 = step_mod_scan.fn(ctx, source={"source_commit": sha}, skills={})
            self.assertFalse(out2["scan_complete"])


# --- Source: test_runtime_cow.py ---
import json

from pathlib import Path

from tempfile import TemporaryDirectory

import unittest

from modport import runtime_cow

from modport.runtime_cow import begin_runtime_tx, runtime_scope, settle_runtime_tx

def _session(root, *, status='passed', server_exit=0):
    directory = root / 'sessions' / 'one'
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'session-summary.json').write_text(json.dumps({
        'status': status, 'launch_failures': [], 'missing_sessions': [], 'missing_cases': [],
        'restart_lifecycle': [{'server_exit': server_exit, 'client_exit': 0, 'phase_marker': True,
                               'client_stop_observed': True, 'client_exit_timed_out': False}],
        'cases': [{'missing_session_completion': []}]}))

class RuntimeCowTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.environment = self.root / 'test-environments' / '26.1' / 'neoforge-1'
        self.run_root = self.root / 'run'
        self.run_root.mkdir()

    def begin(self, execution, **options):
        return begin_runtime_tx(self.environment, 'default', execution_id=execution,
                                nonce='abcdef0123456789', **options)

    def test_scope_names_are_contained(self):
        self.assertEqual(runtime_scope(), 'default')
        self.assertEqual(runtime_scope(regression_scope='scope-001'), 'scopes/scope-001')
        self.assertEqual(runtime_scope(isolated_environment='../x'), 'isolated/.._x')

    def test_clean_execution_becomes_the_next_baseline_and_keeps_world_state(self):
        tx = self.begin('run:test_execute:1')
        (tx.tx_dir / 'games').mkdir()
        (tx.tx_dir / 'games' / 'level.dat').write_text('world-1')
        _session(tx.tx_dir)
        result = settle_runtime_tx(self.run_root, tx, exit_code=0)
        self.assertEqual(result, {'outcome': 'committed', 'base_seq': 0, 'committed_seq': 1})
        second = begin_runtime_tx(self.environment, 'default', execution_id='run:test_execute:2',
                                  nonce='11111111zzzz')
        self.assertEqual(second.base_seq, 1)
        self.assertEqual((second.tx_dir / 'games' / 'level.dat').read_text(), 'world-1')

    def test_crash_is_quarantined_and_the_next_execution_gets_a_clean_baseline(self):
        good = self.begin('run:a:1')
        (good.tx_dir / 'games').mkdir()
        (good.tx_dir / 'games' / 'level.dat').write_text('clean')
        settle_runtime_tx(self.run_root, good, exit_code=0)
        bad = begin_runtime_tx(self.environment, 'default', execution_id='run:b:1', nonce='22222222zzzz')
        (bad.tx_dir / 'games' / 'level.dat').write_text('corrupt')
        (bad.tx_dir / 'games' / 'restart-mutations.jsonl').write_text('{}\n')
        result = settle_runtime_tx(self.run_root, bad, exit_code=1, timed_out=True)
        self.assertEqual(result['outcome'], 'quarantined')
        kept = self.run_root / 'artifacts/quarantined-runtime/run_b_1/22222222'
        self.assertEqual((kept / 'games' / 'level.dat').read_text(), 'corrupt')
        retry = begin_runtime_tx(self.environment, 'default', execution_id='run:b:2', nonce='33333333zzzz')
        self.assertEqual(retry.base_seq, 1)
        self.assertEqual((retry.tx_dir / 'games' / 'level.dat').read_text(), 'clean')
        self.assertFalse((retry.tx_dir / 'games' / 'restart-mutations.jsonl').exists())

    def test_zero_exit_with_an_incomplete_journal_is_not_promoted(self):
        tx = self.begin('run:c:1')
        _session(tx.tx_dir, server_exit=137)
        result = settle_runtime_tx(self.run_root, tx, exit_code=0)
        self.assertEqual(result['outcome'], 'quarantined')
        self.assertTrue(any('session did not complete cleanly' in reason for reason in result['reasons']))
        tx = self.begin('run:c:2')
        (tx.tx_dir / 'games').mkdir()
        (tx.tx_dir / 'games' / 'restart-mutations.jsonl').write_text('{}\n')
        self.assertEqual(settle_runtime_tx(self.run_root, tx, exit_code=0)['outcome'], 'quarantined')

    def test_mutable_files_are_copied_never_hard_linked(self):
        tx = self.begin('run:d:1')
        (tx.tx_dir / 'games').mkdir()
        (tx.tx_dir / 'games' / 'region.mca').write_text('A')
        settle_runtime_tx(self.run_root, tx, exit_code=0)
        later = begin_runtime_tx(self.environment, 'default', execution_id='run:d:2', nonce='44444444zzzz')
        committed = self.environment / 'default/committed/1/games/region.mca'
        self.assertNotEqual(committed.stat().st_ino, (later.tx_dir / 'games/region.mca').stat().st_ino)
        (later.tx_dir / 'games/region.mca').write_text('B')
        self.assertEqual(committed.read_text(), 'A')

    def test_flat_legacy_layout_is_adopted_once_and_readonly_never_copies(self):
        (self.environment / 'games').mkdir(parents=True)
        (self.environment / 'games' / 'level.dat').write_text('legacy')
        view = self.begin('run:e:1', readonly=True)
        self.assertTrue(view.readonly and view.tx_dir is None)
        self.assertEqual((view.mount_source / 'games' / 'level.dat').read_text(), 'legacy')
        self.assertFalse((self.environment / 'games').exists())
        self.assertEqual(settle_runtime_tx(self.run_root, view, exit_code=0)['outcome'], 'readonly')

    def test_reflink_failure_falls_back_to_a_real_copy(self):
        source, target = self.root / 'source', self.root / 'target'
        source.write_text('data')
        original = runtime_cow.fcntl.ioctl

        def refuse(*args):
            raise OSError(95, 'unsupported')
        runtime_cow.fcntl.ioctl = refuse
        try:
            runtime_cow._reflink_or_copy(source, target)
        finally:
            runtime_cow.fcntl.ioctl = original
        self.assertEqual(target.read_text(), 'data')
        self.assertNotEqual(source.stat().st_ino, target.stat().st_ino)


# --- Source: manual_dependency_gradle.py ---
from hashlib import sha256

import json

import os

from pathlib import Path

import subprocess

import tempfile

import unittest

import zipfile

from modport.dependency_cache import publish_artifact

from modport.dependency_build import prepare_dependency_seed

from modport.handlers import _sandboxed_build_command

@unittest.skipUnless(os.environ.get("MODPORT_TEST_GRADLE_HOME"), "MODPORT_TEST_GRADLE_HOME not set")
class OfflineGradleSeedTests(unittest.TestCase):
    def test_two_cold_runs_resolve_transitives_offline_and_cannot_write_seed(self):
        distribution = Path(os.environ["MODPORT_TEST_GRADLE_HOME"]).resolve()
        self.assertTrue((distribution / "bin/gradle").is_file())
        with tempfile.TemporaryDirectory(prefix="modport-offline-gradle-") as raw:
            base = Path(raw)
            store = base / "shared"
            jar = base / "artifact.jar"
            with zipfile.ZipFile(jar, "w") as archive:
                archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
            checksum = sha256(jar.read_bytes()).hexdigest()
            pom = base / "root.pom"
            pom.write_text('''<project><modelVersion>4.0.0</modelVersion>
                <groupId>seed.test</groupId><artifactId>root</artifactId><version>1.0</version>
                <dependencies><dependency><groupId>seed.test</groupId><artifactId>leaf</artifactId>
                <version>1.0</version></dependency></dependencies></project>''')
            publish_artifact(store, "seed.test:root:1.0", jar, checksum, "https://example.invalid/root.jar",
                pom_source=pom, pom_sha256=sha256(pom.read_bytes()).hexdigest(), pom_url="https://example.invalid/root.pom")
            publish_artifact(store, "seed.test:leaf:1.0", jar, checksum, "https://example.invalid/leaf.jar",
                no_transitive_dependencies=True)
            for name in ("first", "second"):
                root = base / name
                workspace = root / "worktree"
                workspace.mkdir(parents=True)
                (root / "artifacts").mkdir()
                refs = prepare_dependency_seed(store, root)
                (root / "run.json").write_text(json.dumps({"initial_refs": refs}))
                (workspace / "gradlew").write_text('exec /gradle-dist/bin/gradle "$@"\n')
                # Exercise project repositories first, then settings-only mode.
                settings = "rootProject.name='offline-seed'\n"
                repositories = "repositories { maven { url='https://www.cursemaven.com' } }\n"
                if name == "second":
                    settings += "dependencyResolutionManagement { repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS) }\n"
                    repositories = ""
                (workspace / "settings.gradle").write_text(settings)
                (workspace / "build.gradle").write_text(repositories + '''
configurations { seed }
dependencies { seed 'seed.test:root:1.0' }
tasks.register('verifySeed') {
    doLast {
        def files = configurations.seed.resolve()
        assert files.collect { it.name }.sort() == ['leaf-1.0.jar', 'root-1.0.jar']
        def leaf = new File('/modport-dependencies/repository/seed/test/leaf/1.0/leaf-1.0.jar')
        try { leaf.append('bad'); throw new GradleException('seed was writable') }
        catch (IOException expected) { println('SEED_READ_ONLY_CONFIRMED') }
        println('TWO_TRANSITIVE_ARTIFACTS_RESOLVED_OFFLINE')
    }
}
''')
                args = _sandboxed_build_command(root, workspace,
                    ["bash", "/workspace/gradlew", "--offline", "--no-daemon", "--max-workers=1", "verifySeed"])
                args[1:1] = ["--unshare-net", "--ro-bind", str(distribution), "/gradle-dist"]
                result = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        timeout=180)
                self.assertEqual(0, result.returncode, result.stdout)
                self.assertIn("TWO_TRANSITIVE_ARTIFACTS_RESOLVED_OFFLINE", result.stdout)
                self.assertIn("SEED_READ_ONLY_CONFIRMED", result.stdout)
                print(f"{distribution.name}/{name}: offline resolution and read-only seed passed")

if __name__ == '__main__':
    unittest.main()
