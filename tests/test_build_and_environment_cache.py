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
        with patch("modport.atomic_resource.os.fsync",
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
from modport.development import integrate_coder_units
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
                ticket_id='target_integrate_build',
                role='target_integrate_build',
                base_sha=base_sha,
                input_artifacts={
                    'normalized_dev_plan': (json.dumps({'tasks': tasks}), '.modport/in/development-plan.json'),
                },
            )
            c1 = ctx.git.commit_synthetic(base_sha=base_sha, files={'src/A.java': 'class A { int a = 1; }\n'}, ticket_id='u1', rev=1)
            c2 = ctx.git.commit_synthetic(base_sha=c1.head_sha, files={'src/B.java': 'class B { int b = 2; }\n'}, ticket_id='u2', rev=1)
            s1 = SimpleNamespace(data={'unit': 'u1', 'touched_files': ['src/A.java']}, git_commit=c1)
            s2 = SimpleNamespace(data={'unit': 'u2', 'touched_files': ['src/B.java']}, git_commit=c2)
            out = integrate_coder_units(ctx, impl={'tasks': tasks}, coders=[s2, s1], units=['u1', 'u2'], base=base_sha)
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

from modport.dependency_cache import dependency_mounts, prepare_dependency_seed, gradle_failure_kind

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
        with patch("modport.http_transport.httpx.Client", side_effect=AssertionError("unexpected download")):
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

    @staticmethod
    def _http_status_error(url: str, status: int, headers: dict | None = None):
        import httpx
        req = httpx.Request("GET", url)
        resp = httpx.Response(status, headers=headers or {}, request=req)
        return httpx.HTTPStatusError(f"HTTP {status}", request=req, response=resp)

    def test_cache_hit_does_not_use_network(self):
        self.publish()
        with patch("modport.dependency_cache.fetch_bounded_bytes") as fetch_fn:
            fetch_artifact(self.store, self.coordinate, self.url, self.digest, no_transitive_dependencies=True)
            fetch_fn.assert_not_called()

    def test_unsafe_urls_rejected_before_network(self):
        for url in ("http://example.org/a", "https://user:secret@example.org/a", "https://example.org/a#fragment"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                fetch_artifact(self.store, self.coordinate, url, self.digest, no_transitive_dependencies=True)

    def test_long_retry_after_aborts_without_early_retry(self):
        error = self._http_status_error(self.url, 429, {"Retry-After": "120"})
        with patch("modport.dependency_cache.fetch_bounded_bytes", side_effect=error) as fetch_fn, patch("modport.dependency_cache.time.sleep") as sleep:
            with self.assertRaisesRegex(ValueError, "bounded wait"):
                fetch_artifact(self.store, self.coordinate, self.url, self.digest, no_transitive_dependencies=True)
            self.assertEqual(fetch_fn.call_count, 1)
            sleep.assert_not_called()

    def test_transient_failure_has_at_most_three_retries(self):
        import httpx
        error = self._http_status_error(self.url, 503)
        with patch("modport.dependency_cache.fetch_bounded_bytes", side_effect=error) as fetch_fn, patch("modport.dependency_cache.time.sleep") as sleep:
            with self.assertRaises(httpx.HTTPStatusError):
                fetch_artifact(self.store, self.coordinate, self.url, self.digest, no_transitive_dependencies=True)
            self.assertEqual(fetch_fn.call_count, 4)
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
        import httpx
        ok_result = (self.source.read_bytes(), 200, httpx.Headers(), self.url)
        with patch("modport.dependency_cache.fetch_bounded_bytes", return_value=ok_result) as fetch_fn:
            record = fetch_artifact(self.store, self.coordinate, self.url, self.digest,
                                    no_transitive_dependencies=True)
            fetch_fn.assert_called_once()
        with patch("modport.dependency_cache.fetch_bounded_bytes", side_effect=AssertionError("network on hit")):
            self.assertEqual(fetch_artifact(self.store, self.coordinate, self.url, self.digest,
                                           no_transitive_dependencies=True)["artifact"], record["artifact"])

    def test_retry_after_is_respected(self):
        import httpx
        ok_result = (self.source.read_bytes(), 200, httpx.Headers(), self.url)
        error = self._http_status_error(self.url, 429, {"Retry-After": "7"})
        with patch("modport.dependency_cache.fetch_bounded_bytes", side_effect=[error, ok_result]), patch("modport.dependency_cache.time.sleep") as sleep:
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
        with patch("modport.atomic_resource._pf.flock", side_effect=BlockingIOError), patch("modport.dependency_cache.LOCK_TIMEOUT_SECONDS", 0):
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
import unittest
from modport.environment_build_cache import EnvironmentBuildCache
MDK_URL = 'https://github.com/example/MDK.git'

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
            run_id='run', task_id='target', stage_id='target_verify', command_id='nested-cache:1',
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
        with patch('modport.dependency_cache.dependency_mounts',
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
            run_id=name, task_id='test', stage_id='target_verify', command_id=name + ':test', run_dir=str(root),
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
        (acquired.parent / 'javac').touch()
        (acquired.parent.parent / 'release').write_text('JAVA_VERSION="25.0.1"\n')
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


# --- Source: test_mod_scan.py ---
import json
from pathlib import Path
import tempfile
import unittest
from modport.deterministic_stages import run_mod_scan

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
                ticket_id="codemod_prepare",
                role="codemod_prepare",
                base_sha=sha,
                input_artifacts={"resolved_skills": (json.dumps(resolved_doc), ".modport/in/resolved-skills.json")},
            )
            out = run_mod_scan(ctx, source={"source_commit": sha}, resolved_doc=resolved_doc)
            self.assertTrue(out["scan_complete"])
            self.assertEqual(sha, out["candidate_commit"])
            self.assertGreaterEqual(out["finding_count"], 1)
            report = json.loads((ctx.workspace / ".modport/out/mod-scan.json").read_text(encoding="utf-8"))
            self.assertEqual({"kind": "git_commit", "value": sha}, report["candidate_identity"])

            # Binary/NUL file causes incomplete scan
            (ctx.workspace / "Example.java").write_bytes(b"OldApi\x00")
            out2 = run_mod_scan(ctx, source={"source_commit": sha}, resolved_doc=resolved_doc)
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

from modport.dependency_cache import prepare_dependency_seed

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
