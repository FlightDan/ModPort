"""Data models, target contract, package identity, and TOON format tests."""
from __future__ import annotations

# --- Source: test_models.py ---
import unittest

from modport import (
    Budget,
    LockedManifest,
    MigrationRequest,
    canonical_json,
    manifest_sha256,
    select_neoforge_candidate,
    select_neoforge_version,
    validate_manifest,
)

class ModelsTests(unittest.TestCase):
    def setUp(self):
        self.request = MigrationRequest(
            mod_id="examplemod",
            source_repository="https://example.invalid/mod.git",
            source_minecraft="1.20.1",
            target_minecraft="1.21.1",
            budget=Budget(max_seconds=20, max_agent_assignments=10),
        )

    def test_request_and_budget_validate(self):
        self.request.validate()
        with self.assertRaises(ValueError):
            Budget(max_seconds=-1).validate()

    def test_local_snapshot_semantics_survive_request_serialization(self):
        from dataclasses import replace
        request = replace(self.request, source_repository='file:///tmp/local-source', source_snapshot=True)
        restored = MigrationRequest.from_mapping(request.to_dict())
        restored.validate()
        self.assertIs(restored.source_snapshot, True)
        self.assertNotIn('source_snapshot', self.request.to_dict())
        with self.assertRaisesRegex(ValueError, 'local file'):
            replace(self.request, source_snapshot=True).validate()
        with self.assertRaisesRegex(ValueError, 'boolean'):
            replace(request, source_snapshot='true').validate()

    def test_validation_scope_round_trips_and_is_migration_only(self):
        from dataclasses import replace
        request = replace(self.request, validation_scope='compile_package')
        self.assertEqual(request, MigrationRequest.from_mapping(request.to_dict()))
        with self.assertRaisesRegex(ValueError, 'validation_scope'):
            replace(request, workflow_mode='skill_generation', skill_kind='java').validate()

    def test_exact_skill_inputs_survive_request_and_manifest_round_trips(self):
        from dataclasses import replace
        request = replace(self.request, source_loader_version="47.0.1", target_loader_version="21.1.77",
            source_java="17", target_java="21", mdk_revision="a" * 40, skill_store="/tmp/skills",
            platform_skill_revision="b" * 64, java_skill_revision="c" * 64, max_parallel_coders=2)
        self.assertEqual(MigrationRequest.from_mapping(request.to_dict()), request)
        manifest = LockedManifest(request, "21.1.77", java_version="21")
        self.assertEqual(LockedManifest.from_mapping(manifest.to_dict()).request, request)
        for value in (0, True, 33):
            with self.assertRaises(ValueError):
                replace(request, max_parallel_coders=value).validate()
        with self.assertRaises(ValueError):
            replace(request, platform_skill_revision="latest").validate()

    def test_budget_uses_independent_rework_and_execution_limits(self):
        budget = Budget()
        self.assertEqual(budget.max_seconds, 43_200)
        self.assertIsNone(budget.max_agent_assignments)
        self.assertEqual(budget.max_rework_rounds, 10)
        self.assertEqual(budget.execution_max_attempts, 3)
        self.assertEqual(
            budget.to_dict(),
            {
                "max_seconds": 43_200,
                "max_agent_assignments": None,
                "max_rework_rounds": 10,
                "execution_max_attempts": 3,
                "max_tokens": None,
            },
        )
        for value in (-1, True, 1.5, None):
            with self.subTest(max_rework_rounds=value), self.assertRaises(ValueError):
                Budget(max_rework_rounds=value).validate()
        for value in (0, -1, True, 1.5, None):
            with self.subTest(execution_max_attempts=value), self.assertRaises(ValueError):
                Budget(execution_max_attempts=value).validate()

    def test_legacy_budget_field_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "max_fixes_per_signature"):
            MigrationRequest.from_mapping(
                {
                    "mod_id": "examplemod",
                    "source_repository": "https://example.invalid/mod.git",
                    "source_minecraft": "1.20.1",
                    "target_minecraft": "1.21.1",
                    "budget": {"max_fixes_per_signature": 2},
                }
            )

    def test_manifest_is_deeply_immutable(self):
        manifest = LockedManifest(
            request=self.request,
            neoforge_version="21.1.77",
            dependencies=({"id": "minecraft", "version": "1.21.1"},),
            files=("src/main/java/Example.java",),
        )
        with self.assertRaises(TypeError):
            manifest.dependencies[0]["id"] = "changed"
        with self.assertRaises(Exception):
            manifest.files += ("other",)

    def test_skill_reference_is_immutable_and_accepts_stale_digest_metadata(self):
        from modport import SkillReference
        from dataclasses import replace
        reference = SkillReference("java", "java-17-to-25", {"java": "17"}, {"java": "25"},
            "a" * 64, "artifacts/skills/java", {"rules.json": "b" * 64},
            {"verdict": "approved", "bundle_sha256": "a" * 64, "reviewer_id": "independent"})
        self.assertEqual(SkillReference.from_mapping(reference.to_dict()), reference)
        with self.assertRaises(TypeError):
            reference.source["java"] = "21"
        # Skill digests are diagnostic metadata; an isolated run may continue
        # after the referenced payload advances.
        replace(reference, bundle_sha256="c" * 64).validate()

    def test_canonical_json_is_order_independent(self):
        self.assertEqual(canonical_json({"b": 2, "a": 1}), '{"a":1,"b":2}')
        first = LockedManifest(self.request, "21.1.77")
        second = LockedManifest(self.request, "21.1.77")
        self.assertEqual(manifest_sha256(first), manifest_sha256(second))

    def test_manifest_hash_is_optional_metadata_not_a_workflow_gate(self):
        base = LockedManifest(self.request, "21.1.77")
        locked = LockedManifest(self.request, "21.1.77", manifest_sha256=manifest_sha256(base))
        validate_manifest(locked)
        restored = LockedManifest.from_dict(locked.to_dict(include_hash=True))
        validate_manifest(restored)
        self.assertEqual(restored, locked)
        updated = LockedManifest(self.request, "21.1.78", manifest_sha256=locked.manifest_sha256)
        validate_manifest(updated)
        self.assertEqual(updated.neoforge_version, "21.1.78")

    def test_manifest_uses_sdk_schema_and_rejects_old_schema(self):
        from modport.sdk_compat import SDK_VERSION
        from modport.workflow import WORKFLOW_VERSION
        manifest = LockedManifest(self.request, "21.1.77", workflow_version=WORKFLOW_VERSION)
        serialized = manifest.to_dict()
        self.assertEqual(manifest.sdk_version, SDK_VERSION)
        self.assertEqual(manifest.workflow_version, WORKFLOW_VERSION)
        self.assertEqual(manifest.schema_version, 2)
        self.assertIn("sdk_version", serialized)
        self.assertNotIn("kernel_version", serialized)
        self.assertEqual(LockedManifest.from_mapping(serialized), manifest)
        historical = dict(serialized, sdk_version="0.5.1")
        self.assertEqual(LockedManifest.from_mapping(historical).sdk_version, "0.5.1")
        unspecified = dict(serialized)
        unspecified.pop("sdk_version")
        with self.assertRaisesRegex(ValueError, "must declare sdk_version"):
            LockedManifest.from_mapping(unspecified)

        old_schema = dict(serialized, schema_version=1)
        with self.assertRaisesRegex(ValueError, "not migrated"):
            LockedManifest.from_mapping(old_schema)
        old_field = dict(serialized)
        old_field.pop("sdk_version")
        old_field["kernel_version"] = "0.2.0"
        with self.assertRaisesRegex(ValueError, "kernel_version"):
            LockedManifest.from_mapping(old_field)

    def test_stable_is_preferred_over_beta(self):
        candidates = [
            {"version": "21.1.90", "channel": "beta"},
            {"version": "21.1.77", "channel": "stable"},
            {"version": "21.1.76", "channel": "stable"},
        ]
        self.assertEqual(select_neoforge_version(candidates), "21.1.77")
        selected = select_neoforge_candidate(candidates)
        self.assertEqual(selected.channel, "stable")

    def test_beta_is_fallback(self):
        candidates = ["21.1.2-beta", "21.1.10-beta"]
        self.assertEqual(select_neoforge_version(candidates), "21.1.10-beta")


# --- Source: test_artifact_report_and_session.py ---
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from modport.artifact_verification import step_artifact_test_report
from modport.target_session import target_session_support_files
from tests.support.builders import make_run_root, make_step_context

class ArtifactReportAndSessionTests(unittest.TestCase):
    def test_report_publishes_unverified_acceptance_with_hard_gate_evidence(self):
        with TemporaryDirectory() as folder:
            root, sha = make_run_root(Path(folder), run_id='art-rep')
            ctx = make_step_context(
                root,
                ticket_id='artifact_test_report',
                role='artifact_test_report',
                base_sha=sha,
                input_artifacts={
                    'manifest_alignment': ('{"status":"passed"}', '.modport/in/manifest-alignment-report.json'),
                    'server_probe_report': ('{"status":"passed"}', '.modport/in/neoforge-server-probe-report.json'),
                    'client_probe_report': ('{"status":"passed","reached_title":true}', '.modport/in/neoforge-client-probe-report.json'),
                },
            )
            out = step_artifact_test_report.fn(
                ctx,
                executed={'alignment_status': 'passed', 'server_probe_status': 'passed', 'client_probe_status': 'passed'},
                source={'mod_id': 'example'},
                env={'minecraft_version': '1.21.1'},
            )
            self.assertEqual('passed', out['status'])
            self.assertEqual('unverified', out['acceptance_status'])
            report = json.loads((root / 'artifacts/artifact-verification-report.json').read_text(encoding='utf-8'))
            self.assertEqual('passed', report['hard_gates_status'])
            self.assertEqual('unverified', report['acceptance_status'])

class SharedSessionTests(unittest.TestCase):
    def test_actual_java_session_launches_once_resets_and_retains_per_case_results(self):
        if not shutil.which('javac') or not shutil.which('java'):
            self.skipTest('Java toolchain is unavailable')
        probe = r'''import modport.harness.SharedGameSession;
import java.util.*;
public class SessionProbe {
    static int starts, before, after, closed, actions, writes;
    static SharedGameSession.Adapter<Integer> adapter(boolean breakReset) {
        return new SharedGameSession.Adapter<Integer>() {
            public Integer start() { starts++; return 1; }
            public void resetBefore(Integer session, String id) { before++; }
            public void resetAfter(Integer session, String id) { after++; if (breakReset) throw new IllegalStateException("reset failed"); }
            public void close(Integer session) { closed++; }
        };
    }
    static SharedGameSession.Case<Integer> test(String id, boolean passed) {
        return new SharedGameSession.Case<Integer>(id, Arrays.asList(id + ".assertion"), session -> {
            actions++;
            return new SharedGameSession.Observation(Collections.singletonMap(id + ".assertion", passed),
                Collections.singletonMap("health", 10));
        });
    }
    public static void main(String[] args) {
        SharedGameSession<Integer> group = new SharedGameSession<>(adapter(false), (id, observation) -> writes++,
            Arrays.asList(test("one", true), test("two", false), test("three", true)), true);
        group.requirePassed("one"); group.requirePassed("three");
        try { group.requirePassed("two"); throw new RuntimeException("failed case passed"); }
        catch (AssertionError expected) { }
        try { group.requirePassed("absent"); throw new RuntimeException("missing case passed"); }
        catch (AssertionError expected) { }
        if (starts != 1 || before != 3 || after != 3 || actions != 3 || closed != 1 || writes != 2)
            throw new RuntimeException("not one isolated batch");
        SharedGameSession<Integer> broken = new SharedGameSession<>(adapter(true), (id, observation) -> writes++,
            Arrays.asList(test("four", true), test("five", true)), true);
        Map<String, SharedGameSession.Receipt> receipts = broken.run();
        if (receipts.get("four").passed || receipts.get("five").passed || actions != 4 || writes != 2)
            throw new RuntimeException("failed isolation passed or executed following case");
        System.out.println("single session; per-case failure; missing case failure; reset isolation verified");
    }
}'''
        with TemporaryDirectory() as folder:
            root = Path(folder)
            support = root / 'modport/harness/SharedGameSession.java'
            support.parent.mkdir(parents=True)
            support.write_text(target_session_support_files()['modport/harness/SharedGameSession.java'])
            (root / 'SessionProbe.java').write_text(probe)
            compiled = subprocess.run(['javac', '-d', str(root), str(support), str(root / 'SessionProbe.java')],
                                      capture_output=True, text=True, timeout=30)
            self.assertEqual(0, compiled.returncode, compiled.stderr)
            result = subprocess.run(['java', '-cp', str(root), 'SessionProbe'],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn('reset isolation verified', result.stdout)


# --- Source: test_target_package_identity.py ---
import tempfile
import unittest
from pathlib import Path
from dispatcher_sdk.workflows import DirtyWorkspaceError
from dispatcher_sdk.workspace import BlobStore, GitStore


class PackageIdentityTests(unittest.TestCase):
    def test_git_store_harvest_enforces_writable_and_ignored_paths(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            git = GitStore(root / 'repo.git')
            blobs = BlobStore(root / 'blobs')
            base = git.commit_synthetic(base_sha=None, files={'src/Example.java': 'class Example {}\n'}, ticket_id='seed', rev=1).head_sha
            ws = root / 'ws'
            git.checkout_workspace(ws, base)
            (ws / 'build/libs').mkdir(parents=True)
            (ws / 'build/libs/example.jar').write_bytes(b'packaged mod')
            # Ignored build/** output must not dirty a read-only build step!
            sealed, commit = git.harvest_and_commit(
                ws, base_sha=base, ticket_id='target_build', rev=1,
                produces_git_commit=False, writable_paths=(), ignored_paths=('build/**',),
                declared_artifacts=(), blob_store=blobs,
            )
            self.assertEqual({}, sealed)
            self.assertIsNone(commit)
            # Unexpected tracked modification during a non-git-producing build step MUST fail!
            ws2 = root / 'ws2'
            git.checkout_workspace(ws2, base)
            (ws2 / 'src/Example.java').write_text('class Example { int dirty; }\n', encoding='utf-8')
            with self.assertRaises(DirtyWorkspaceError):
                git.harvest_and_commit(
                    ws2, base_sha=base, ticket_id='target_build', rev=1,
                    produces_git_commit=False, writable_paths=(), ignored_paths=('build/**',),
                    declared_artifacts=(), blob_store=blobs,
                )


if __name__ == '__main__':
    unittest.main()
