"""Repository invariants and release packaging verification."""
from __future__ import annotations
from unittest.mock import patch

# --- Source: test_repo_invariants.py ---
from dataclasses import FrozenInstanceError

import json

from pathlib import Path

import subprocess

import sys

import tempfile

from types import SimpleNamespace

import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]

SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import lint_repo_invariants as linter  # noqa: E402

from build_source import PROJECT_FILES, copy_project_sources  # noqa: E402

def _write_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

class RepoInvariantLinterTests(unittest.TestCase):
    """Run the repository invariant linter against the live ModPort 2.0.0 tree."""

    def test_live_repository_passes_all_invariant_checks(self) -> None:
        violations = linter.run_all_checks(REPO_ROOT, check_runtime=True)
        self.assertEqual(
            [],
            [v.format() for v in violations],
            "Repository invariant violations found in current workspace",
        )

    def test_cli_entrypoint_succeeds_on_live_repository(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "lint_repo_invariants.py"), "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(0, proc.returncode, msg=proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual([], payload["violations"])
        self.assertEqual(len(linter.ALL_CHECKS), len(payload["checks"]))

class NegativeLintRuleTests(unittest.TestCase):
    """Prove every lint rule catches genuine violations using isolated temp trees."""

    def test_rule1_catches_unsolicited_hash_import_and_comparison_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/modport/client_harness.py": (
                        "import hashlib\n"
                        "JAVA = 'MessageDigest.getInstance(\"SHA-256\")'\n"
                    ),
                    "src/modport/contracts.py": (
                        "def check(record, expected_fingerprint):\n"
                        "    if record['source_fingerprint'] != expected_fingerprint:\n"
                        "        raise ValueError('mismatch')\n"
                    ),
                    "src/modport/prompts.py": (
                        "PROMPT = 'Always verify sha-256 checksum before writing evidence.'\n"
                    ),
                    "src/modport/neoforge_probe.py": (
                        "def gate(data, expected):\n"
                        "    return sha256(data).hexdigest() == expected\n"
                    ),
                },
            )
            violations = linter.check_no_unsolicited_hash_verification(root, check_runtime=False)
            by_file = {v.path for v in violations}
            self.assertIn("src/modport/client_harness.py", by_file)
            self.assertIn("src/modport/contracts.py", by_file)
            self.assertIn("src/modport/prompts.py", by_file)
            self.assertIn("src/modport/neoforge_probe.py", by_file)

    def test_rule1_allows_explicit_prohibition_prose_without_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/modport/prompts.py": (
                        "GUIDANCE = 'Do not calculate hashes or compare source_fingerprint in harnesses.'\n"
                    ),
                    "src/modport/client_harness.py": (
                        "STATE_PREFIX = 'MODPORT_CLIENT_STATE '\n"
                    ),
                },
            )
            violations = linter.check_no_unsolicited_hash_verification(root, check_runtime=False)
            self.assertEqual([], violations)

    def test_rule2_catches_public_docs_and_release_references_to_devdoc_or_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "docs/WORKFLOW.md": "See [internal plan](../devdoc/PLAN.md).\n",
                    "README.md": "Read legacy/old-guide.md for details.\n",
                    "MANIFEST.in": "recursive-include devdoc *.md\n",
                    "scripts/build_source.py": (
                        "PROJECT_FILES = ('README.md', 'LICENSE', 'NOTICE', 'devdoc/SECRET.md')\n"
                    ),
                },
            )
            violations = linter.check_public_docs_audience_boundary(root)
            by_file = {v.path for v in violations}
            self.assertIn("docs/WORKFLOW.md", by_file)
            self.assertIn("README.md", by_file)
            self.assertIn("MANIFEST.in", by_file)
            self.assertIn("scripts/build_source.py", by_file)
            self.assertTrue(any("THIRD_PARTY_NOTICES.md" in v.message for v in violations))

    def test_rule3_catches_legacy_deployments_references(self) -> None:
        legacy_dep_path = "/".join(["legacy", "deployments", "v0"])
        legacy_import = "from " + "legacy" + " import old_driver"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/modport/bad_ref.py": (
                        f"OLD = '{legacy_dep_path}'\n"
                        "from pathlib import Path\n"
                        "P = Path('legacy') / 'deployments' / 'bin'\n"
                    ),
                    "tests/test_bad_ref.py": f"{legacy_import}\n",
                },
            )
            violations = linter.check_no_legacy_deployments_references(root)
            by_file = {v.path for v in violations}
            self.assertIn("src/modport/bad_ref.py", by_file)
            self.assertIn("tests/test_bad_ref.py", by_file)

    def test_rule4_catches_direct_sqlite_writes_to_sdk_databases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/modport/bad_sdk_db.py": (
                        "import sqlite3\n"
                        "def mutate(root):\n"
                        "    conn = sqlite3.connect(root / 'kernel.db')\n"
                        "    conn.execute(\"UPDATE runs SET status='done'\")\n"
                    ),
                    "src/modport/bad_orch_db.py": (
                        "import sqlite3\n"
                        "def mutate(root):\n"
                        "    db = root / 'orchestrator.db'\n"
                        "    conn = sqlite3.connect(db)\n"
                        "    conn.execute('DELETE FROM executions')\n"
                    ),
                    "src/modport/good_readonly.py": (
                        "import sqlite3\n"
                        "def inspect(root):\n"
                        "    db = root / 'kernel.sqlite3'\n"
                        "    uri = db.resolve().as_uri() + '?mode=ro'\n"
                        "    conn = sqlite3.connect(uri, uri=True)\n"
                        "    return conn.execute('SELECT COUNT(*) FROM runs').fetchone()\n"
                    ),
                    "src/modport/good_owned.py": (
                        "import sqlite3\n"
                        "def save_desktop(root):\n"
                        "    conn = sqlite3.connect(root / 'desktop.sqlite3')\n"
                        "    conn.execute('INSERT INTO instances VALUES (1)')\n"
                    ),
                },
            )
            violations = linter.check_no_direct_sqlite_writes_to_sdk_dbs(root)
            by_file = {v.path for v in violations}
            self.assertIn("src/modport/bad_sdk_db.py", by_file)
            self.assertIn("src/modport/bad_orch_db.py", by_file)
            self.assertNotIn("src/modport/good_readonly.py", by_file)
            self.assertNotIn("src/modport/good_owned.py", by_file)

    def test_rule5_catches_workflow_version_drift_and_model_coupling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/modport/workflow_version.py": "NEWEST_WORKFLOW_VERSION = 2\n",
                    "src/modport/workflow.py": "WORKFLOW_VERSION = 2\n",
                    "src/modport/extra.py": "WORKFLOW_VERSION = 1\n",
                    "src/modport/model_policy.py": (
                        "from .workflow_version import NEWEST_WORKFLOW_VERSION\n"
                        "X = NEWEST_WORKFLOW_VERSION\n"
                    ),
                    "src/modport/sdk_compat.py": "SDK_VERSION = '0.8.1'\n",
                    "pyproject.toml": 'dependencies = ["dispatcher-sdk==0.8.2"]\n',
                    "src/modport/rules/models.json": json.dumps(
                        {
                            "workflow_version": 1,
                            "default": {"model": "m", "reasoning_effort": "high"},
                        }
                    ),
                },
            )
            violations = linter.check_single_workflow_version_source_of_truth(root, check_runtime=False)
            by_file = {v.path for v in violations}
            self.assertIn("src/modport/workflow_version.py", by_file)
            self.assertIn("src/modport/workflow.py", by_file)
            self.assertIn("src/modport/extra.py", by_file)
            self.assertIn("src/modport/model_policy.py", by_file)
            self.assertIn("src/modport/sdk_compat.py", by_file)
            self.assertIn("src/modport/rules/models.json", by_file)

    def test_rule5_catches_documented_sdk_pin_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "pyproject.toml": 'dependencies = ["dispatcher-sdk==0.8.2"]\n',
                    "THIRD_PARTY_NOTICES.md": "`dispatcher-sdk==0.8.1` is a separate project.\n",
                    "README.md": "Requires `dispatcher-sdk==0.8.2`.\n",
                    "README.en.md": "Requires dispatcher-sdk==0.7.0.\n",
                    "docs/BUILDING.md": "Depends on `dispatcher-sdk==0.8.2`.\n",
                    "docs/DESKTOP.md": "Uses dispatcher_sdk==0.9.0 internally.\n",
                },
            )
            violations = linter.check_single_workflow_version_source_of_truth(root, check_runtime=False)
            drift = {v.path for v in violations if "differs from pyproject pin" in v.message}
            self.assertEqual({"THIRD_PARTY_NOTICES.md", "README.en.md", "docs/DESKTOP.md"}, drift)

    def test_rule6_catches_mod_and_machine_hardcoding(self) -> None:
        mod_a = "hyper" + "box"
        mod_b = "infini" + "verse"
        host_run = "/" + "root" + "/modport/runs/run-1"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/modport/leaky.py": (
                        f"TARGET = '{mod_a}'\n"
                        f"ALT = '{mod_b}'\n"
                        f"RUN = '{host_run}'\n"
                    ),
                },
            )
            violations = linter.check_no_mod_specific_hardcoding(root)
            self.assertEqual(3, len(violations))

    def test_rule7_catches_impure_models_and_mutable_dataclasses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/modport/models.py": (
                        "from dataclasses import dataclass\n"
                        "import subprocess\n"
                        "import shutil\n"
                        "@dataclass\n"
                        "class MutableModel:\n"
                        "    name: str\n"
                        "    def load(self, p):\n"
                        "        return p.read_text()\n"
                    ),
                },
            )
            violations = linter.check_value_model_purity(root)
            messages = [v.message for v in violations]
            self.assertTrue(any("subprocess" in m for m in messages))
            self.assertTrue(any("shutil" in m for m in messages))
            self.assertTrue(any("read_text" in m for m in messages))
            self.assertTrue(any("frozen=True" in m for m in messages))

    def test_rule8_catches_tabs_bad_filenames_and_non_unittest_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/modport/BadCamel.py": "def f():\n\treturn 1\n",
                    "tests/test_bare.py": "def test_top_level():\n    assert True\n",
                    "tests/test_plain_class.py": (
                        "class NotUnitTest:\n"
                        "    def test_something(self):\n"
                        "        pass\n"
                    ),
                },
            )
            violations = linter.check_coding_style_and_test_conventions(root)
            messages = [v.message for v in violations]
            self.assertTrue(any("snake_case" in m for m in messages))
            self.assertTrue(any("tab indentation" in m for m in messages))
            self.assertTrue(any("top-level test function" in m for m in messages))
            self.assertTrue(any("unittest.TestCase" in m for m in messages))

    def test_rule9_catches_broken_rule_skill_paths_and_stale_request_rework(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/modport/broken_refs.py": (
                        "SKILL = 'artifacts/rules/debug-skills/nonexistent/SKILL.md'\n"
                        "RULE = 'rules/NO_SUCH_RULE.md'\n"
                    ),
                    "src/modport/rules/AGENT_RULES.md": (
                        "Always call request_rework when a defect is found.\n"
                    ),
                    "src/modport/prompts.py": (
                        "TEXT = 'Use request_rework immediately.'\n"
                    ),
                    "src/modport/rules/WORKFLOW.md": "# dead workflow\n",
                    "src/modport/rules/EVIDENCE_PROTOCOL.md": "x" * (9 * 1024),
                },
            )
            violations = linter.check_runtime_rule_and_skill_integrity(root)
            by_file = {v.path for v in violations}
            self.assertIn("src/modport/broken_refs.py", by_file)
            self.assertIn("src/modport/rules/AGENT_RULES.md", by_file)
            self.assertIn("src/modport/prompts.py", by_file)
            self.assertIn("src/modport/rules/WORKFLOW.md", by_file)
            self.assertIn("src/modport/rules/EVIDENCE_PROTOCOL.md", by_file)

class ExecutableBehavioralInvariantTests(unittest.TestCase):
    """Executable behavioral and typed invariant checks for ModPort 2.0.0."""

    def test_workflow_version_single_source_and_model_config_decoupling(self) -> None:
        from modport import model_policy, workflow, workflow_version

        self.assertEqual(1, workflow_version.NEWEST_WORKFLOW_VERSION)
        self.assertEqual(1, workflow_version.newest_workflow_version())
        self.assertEqual(workflow_version.NEWEST_WORKFLOW_VERSION, workflow.WORKFLOW_VERSION)

        packaged_models = REPO_ROOT / "src" / "modport" / "rules" / "models.json"
        raw = json.loads(packaged_models.read_text(encoding="utf-8"))
        self.assertNotIn("workflow_version", raw)
        validated = model_policy.validate_model_config(raw)
        updated = model_policy.update_model_config(validated, "coder", "custom-model", "medium")
        self.assertEqual(("custom-model", "medium"), model_policy.resolve_model(updated, "coder"))
        self.assertEqual(1, workflow_version.NEWEST_WORKFLOW_VERSION)
        self.assertEqual(1, workflow.WORKFLOW_VERSION)

    def test_value_models_are_immutable(self) -> None:
        from modport.models import (
            Budget,
            LockedManifest,
            MigrationRequest,
            NeoForgeVersionCandidate,
            SkillReference,
        )

        budget = Budget(max_seconds=3600)
        request = MigrationRequest(
            mod_id="sample",
            source_repository="https://example.invalid/sample.git",
            source_minecraft="1.20.1",
            target_minecraft="1.21.1",
            budget=budget,
        )
        candidate = NeoForgeVersionCandidate(version="21.1.1")
        skill = SkillReference(
            kind="java",
            skill_id="java-17-21",
            source={"java": "17"},
            target={"java": "21"},
            bundle_sha256=None,
            path="skills/java",
            files={"SKILL.md": ""},
            review={"verdict": "approved", "reviewer_id": "rev-1"},
        )
        manifest = LockedManifest(request=request, neoforge_version="21.1.1")

        with self.assertRaises(FrozenInstanceError):
            budget.max_seconds = 10  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            request.mod_id = "other"  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            candidate.version = "0.0.0"  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            skill.skill_id = "changed"  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            manifest.neoforge_version = "0.0.0"  # type: ignore[misc]

    def test_source_reading_behavior_policy_and_no_source_harness_stages(self) -> None:
        from modport.models import MigrationRequest
        from modport.workflow import ARTIFACT_VERIFICATION_STAGES, MAIN_STAGES, compile_migration_workflow

        forbidden_source_harness_stages = {
            "contract_draft",
            "contract_verify",
            "source_test_execute",
            "baseline_test_execute",
            "source_harness_author",
        }
        self.assertTrue(forbidden_source_harness_stages.isdisjoint(MAIN_STAGES))
        self.assertTrue(forbidden_source_harness_stages.isdisjoint(ARTIFACT_VERIFICATION_STAGES))

        for mode, scope in (
            ("migration", "full"),
            ("migration", "compile_package"),
            ("artifact_verification", "full"),
        ):
            req = MigrationRequest(
                mod_id="fixture",
                source_repository="https://example.invalid/fixture.git",
                source_minecraft="1.20.1",
                target_minecraft="1.21.1",
                workflow_mode=mode,
                validation_scope=scope,
            )
            compiled = compile_migration_workflow(req).to_dict()
            policy = compiled["validation_policy"]
            self.assertEqual("user_confirmed_functional", policy["source_assumption"])
            self.assertEqual("source_reading", policy["source_behavior_basis"])
            self.assertIs(False, policy["source_runtime_tests"])
            self.assertEqual({"mode": "disabled", "automatic_rework": False}, compiled["gate_policy"])
            self.assertEqual("explicit_toolcall", compiled["planning_policy"]["rework_trigger"])
            stage_ids = {row["stage_id"] for row in compiled["stages"]}
            self.assertTrue(
                {"manifest_alignment", "neoforge_server_probe", "neoforge_client_probe"}
                <= set(policy["required_checks"])
                or {"manifest_alignment", "target_compile", "target_package"}
                <= set(policy["required_checks"])
            )
            self.assertTrue(forbidden_source_harness_stages.isdisjoint(stage_ids))
            self.assertTrue({"behavior_extract", "behavior_review", "behavior_freeze", "gap_review", "test_design"}.isdisjoint(stage_ids))

        base_req = MigrationRequest(
            mod_id="fixture",
            source_repository="https://example.invalid/fixture.git",
            source_minecraft="1.20.1",
            target_minecraft="1.21.1",
        )
        for bad_version in (0, 2, 99):
            with self.assertRaises(ValueError):
                compile_migration_workflow(base_req, version=bad_version)

    def test_release_packaging_excludes_internal_dirs_and_includes_license_notices(self) -> None:
        for required_notice in ("LICENSE", "NOTICE", "ATTRIBUTION.md", "THIRD_PARTY_NOTICES.md"):
            self.assertIn(required_notice, PROJECT_FILES)
        for excluded_prefix in ("devdoc/", "legacy/", ".codex/", "runs/"):
            self.assertFalse(
                any(entry.startswith(excluded_prefix) for entry in PROJECT_FILES),
                f"PROJECT_FILES must exclude {excluded_prefix}",
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "checkout"
            export = Path(tmp) / "export"
            files = {name: f"content for {name}\n" for name in PROJECT_FILES}
            files.update(
                {
                    "src/modport/__init__.py": "# modport\n",
                    "tests/test_sample.py": "# test\n",
                    "frontend/package.json": '{"name": "modport-ui"}\n',
                    "frontend/node_modules/pkg/index.js": "// excluded\n",
                    "src-tauri/Cargo.toml": '[package]\nname = "modport-desktop"\n',
                    "src-tauri/target/debug/out.rs": "// excluded\n",
                    "devdoc/INTERNAL_PLAN.md": "internal\n",
                    "legacy/old/file.py": "legacy\n",
                    ".codex/config.toml": "secret\n",
                    "runs/run-1/run.json": "{}\n",
                    "src/modport/.codex/nested.json": "{}\n",
                }
            )
            _write_files(root, files)
            copy_project_sources(root, export)
            copied = {p.relative_to(export).as_posix() for p in export.rglob("*") if p.is_file()}

            for required_notice in ("LICENSE", "NOTICE", "ATTRIBUTION.md", "THIRD_PARTY_NOTICES.md"):
                self.assertIn(required_notice, copied)
            for forbidden in ("devdoc/", "legacy/", ".codex/", "runs/"):
                self.assertFalse(
                    any(forbidden in path or path.startswith(forbidden) for path in copied),
                    f"copied source archive unexpectedly included {forbidden}",
                )


# --- Source: test_release_packaging.py ---
from contextlib import redirect_stdout

import io

import json

from pathlib import Path

import sys

import tarfile

import tempfile

import unittest

import zipfile

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'

sys.path.insert(0, str(SCRIPTS))

from build_source import PROJECT_FILES, copy_project_sources, copy_source_tree

from build_desktop import assemble, extract_sdk_wheel, workflow_version

def write_zip(path, entries):
    with zipfile.ZipFile(path, 'w') as archive:
        for name, content in entries.items():
            archive.writestr(name, content)

def write_tar(path, entries):
    with tarfile.open(path, 'w:gz') as archive:
        for name, content in entries.items():
            data = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))

class ReleasePackagingTests(unittest.TestCase):
    def test_builtin_test_scripts_are_staged_and_in_the_sdist(self):
        scripts = {'scripts/lint_repo_invariants.py', 'scripts/run_robustness.py'}
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary)
            stage = destination / 'stage'
            copy_project_sources(REPO_ROOT, stage)
            for script in scripts:
                self.assertTrue((stage / script).is_file(), script)
            result = subprocess.run(
                [sys.executable, '-c', 'from setuptools.build_meta import build_sdist; build_sdist("..")'],
                cwd=stage, capture_output=True, text=True,
            )
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            archive_path, = destination.glob('modport-*.tar.gz')
            prefix = archive_path.name.removesuffix('.tar.gz') + '/'
            with tarfile.open(archive_path) as archive:
                self.assertTrue({prefix + script for script in scripts} <= set(archive.getnames()))

    def test_clean_interpreter_verifies_native_binary_wheels_extras_and_pth_discovery(self):
        import importlib.metadata as md
        import os
        import re
        import venv
        from build_desktop import project_metadata, smoke_backend

        dist = md.distribution('dispatcher-sdk')
        sdk_base = Path(dist.locate_file('')).resolve()
        dist_info = f'dispatcher_sdk-{dist.version}.dist-info'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bundle = root / 'bundle'
            runtime = bundle / 'runtime'
            python_home = bundle / 'python'
            venv.EnvBuilder(with_pip=False, symlinks=os.name != 'nt').create(python_home)
            clean_py = (python_home / 'Scripts' / 'python.exe') if os.name == 'nt' else (python_home / 'bin' / 'python3')
            probe_clean = subprocess.run(
                [str(clean_py), '-I', '-c', 'import pydantic'],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(0, probe_clean.returncode)

            copy_source_tree(REPO_ROOT, 'src/modport', runtime / 'modport')
            sdk_wheel = root / f'dispatcher_sdk-{dist.version}-py3-none-any.whl'
            with zipfile.ZipFile(sdk_wheel, 'w') as archive:
                for rel in dist.files or ():
                    if (not rel.parts
                            or rel.parts[0] not in {'dispatcher_sdk', dist_info}
                            or '__pycache__' in rel.parts
                            or rel.suffix in {'.pyc', '.pyo'}):
                        continue
                    src = sdk_base / rel
                    if src.is_file() and not src.is_symlink():
                        archive.write(src, rel.as_posix())

            app_requirements = [
                req for req in project_metadata(REPO_ROOT).get('dependencies', [])
                if not re.match(r'dispatcher[-_]sdk\b', req.strip(), re.IGNORECASE)
            ]
            with patch('build_desktop.subprocess.run', side_effect=subprocess.CalledProcessError(1, ['pip'])):
                extract_sdk_wheel(sdk_wheel, runtime, dist.version, extra_requirements=app_requirements)

            self.assertTrue((runtime / 'psycopg_binary').is_dir())
            self.assertTrue(
                (runtime / 'greenlet').is_dir()
                or any(runtime.glob('greenlet*.so'))
                or any(runtime.glob('greenlet*.pyd'))
            )
            self.assertFalse((runtime / 'opentelemetry' / 'sdk').exists())
            self.assertFalse(any(runtime.glob('opentelemetry_sdk-*.dist-info')))

            if os.name == 'nt':
                site = python_home / 'Lib' / 'site-packages'
                pth_target = '../../../runtime\n'
            else:
                site = next((python_home / 'lib').glob('python*/site-packages'))
                pth_target = '../../../../runtime\n'
            pth_file = site / 'modport-runtime.pth'
            pth_file.write_text(pth_target, encoding='utf-8')

            smoke_backend(clean_py, runtime)

            disabled_grammar = runtime / 'tree_sitter_java.disabled'
            (runtime / 'tree_sitter_java').rename(disabled_grammar)
            try:
                with self.assertRaises(subprocess.CalledProcessError):
                    smoke_backend(clean_py, runtime)
            finally:
                disabled_grammar.rename(runtime / 'tree_sitter_java')

            pth_file.write_text('../../../../nonexistent\n', encoding='utf-8')
            with self.assertRaises(subprocess.CalledProcessError):
                smoke_backend(clean_py, runtime)

    def test_joint_sdk_and_app_requirements_resolution_and_standalone_uv_lookup(self):
        import build_desktop

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / 'dispatcher_sdk-0.7.2-py3-none-any.whl'
            metadata = (
                'Metadata-Version: 2.4\nName: dispatcher-sdk\nVersion: 0.7.2\n'
                'Requires-Dist: dbos>=3.0.0,<4\n'
                'Requires-Dist: opensandbox==0.1.16; extra == "opensandbox"\n'
            )
            write_zip(wheel, {
                'dispatcher_sdk/__init__.py': '# sdk\n',
                'dispatcher_sdk-0.7.2.dist-info/METADATA': metadata,
            })
            runtime = root / 'runtime'
            with patch('build_desktop.importlib.util.find_spec', return_value=None), \
                    patch('build_desktop.shutil.which', return_value='/usr/local/bin/uv'), \
                    patch('build_desktop.subprocess.run') as run_mock:
                extract_sdk_wheel(
                    wheel,
                    runtime,
                    '0.7.2',
                    platform='windows',
                    python_version='3.13',
                    extra_requirements=['pydantic>=2.7,<3', 'tree-sitter>=0.23,<0.26'],
                )
            self.assertEqual(1, run_mock.call_count)
            cmd = run_mock.call_args.args[0]
            self.assertEqual('/usr/local/bin/uv', cmd[0])
            self.assertIn('x86_64-pc-windows-msvc', cmd)
            self.assertIn('3.13', cmd)
            self.assertIn('dbos>=3.0.0,<4', cmd)
            self.assertIn('pydantic>=2.7,<3', cmd)
            self.assertIn('tree-sitter>=0.23,<0.26', cmd)
            self.assertNotIn('opensandbox==0.1.16; extra == "opensandbox"', cmd)

            with patch('build_desktop.importlib.util.find_spec', return_value=None), \
                    patch('build_desktop.shutil.which', return_value=None), \
                    patch('build_desktop.subprocess.run', side_effect=FileNotFoundError('uv')):
                with self.assertRaisesRegex(RuntimeError, "requires 'uv'"):
                    build_desktop._install_runtime_requirements(
                        ['pydantic>=2.7,<3'],
                        runtime,
                        platform='windows',
                        python_version='3.13',
                    )

    def test_run_robustness_defaults_report_to_build_when_devdoc_is_absent(self):
        import contextlib
        import run_robustness as runner

        with tempfile.TemporaryDirectory() as temporary:
            fake_repo = Path(temporary)
            with patch.object(runner, 'REPOSITORY', fake_repo), \
                    patch.object(runner, 'environment', return_value={'python': sys.executable}), \
                    contextlib.redirect_stdout(io.StringIO()):
                code = runner.main(['--family', 'boundary', '--match', 'boundary.source.*', '--list'])
            self.assertEqual(0, code)
            self.assertTrue((fake_repo / 'build' / 'robustness-latest.json').is_file())
            self.assertFalse((fake_repo / 'devdoc').exists())

            (fake_repo / 'devdoc' / 'validation').mkdir(parents=True)
            with patch.object(runner, 'REPOSITORY', fake_repo), \
                    patch.object(runner, 'environment', return_value={'python': sys.executable}), \
                    contextlib.redirect_stdout(io.StringIO()):
                code = runner.main(['--family', 'boundary', '--match', 'boundary.source.*', '--list'])
            self.assertEqual(0, code)
            self.assertTrue((fake_repo / 'devdoc' / 'validation' / 'robustness-latest.json').is_file())

    def test_desktop_metadata_reads_current_central_workflow_version(self):
        from modport.workflow import WORKFLOW_VERSION, compile_migration_workflow
        from modport.workflow_version import NEWEST_WORKFLOW_VERSION
        from modport.models import MigrationRequest

        root = Path(__file__).resolve().parents[1]
        request = MigrationRequest('fixture', 'https://example.invalid/fixture.git',
                                   '1.20.1', '1.21.1')
        selected = compile_migration_workflow(request).to_dict()['workflow_version']
        self.assertEqual(NEWEST_WORKFLOW_VERSION, workflow_version(root))
        self.assertEqual(selected, workflow_version(root))
        self.assertEqual(WORKFLOW_VERSION, workflow_version(root))

    def test_source_selection_excludes_local_state_and_keeps_notices(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'checkout'
            for name in PROJECT_FILES:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('public file\n')
            files = {
                'src/modport/__init__.py': '# source\n',
                'src/modport/vendor_skills/example/LICENSE': 'vendor license\n',
                'src/modport/.env.json': '{"secret": "fixture"}',
                'src/modport/private.key': 'private fixture',
                'src/modport/.aws/credentials.json': '{}',
                'tests/test_example.py': '# test\n',
                'frontend/package.json': '{"name": "modport-ui"}\n',
                'frontend/node_modules/ignored/index.js': '// ignored\n',
                'src-tauri/Cargo.toml': '[package]\nname = "modport-desktop"\n',
                'src-tauri/target/debug/bin.rs': '// ignored\n',
                'legacy/runs/private.json': '{}',
                'modport-models.json': '{}',
            }
            for name, content in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            destination = Path(temporary) / 'export'
            copy_project_sources(root, destination)
            copied = {p.relative_to(destination).as_posix() for p in destination.rglob('*') if p.is_file()}
            self.assertIn('src/modport/vendor_skills/example/LICENSE', copied)
            self.assertIn('tests/test_example.py', copied)
            self.assertIn('frontend/package.json', copied)
            self.assertIn('src-tauri/Cargo.toml', copied)
            self.assertFalse(any('node_modules' in p or 'src-tauri/target' in p for p in copied))
            self.assertFalse(any('.env' in p or 'private' in p or '.aws' in p or 'legacy/' in p for p in copied))
            self.assertNotIn('modport-models.json', copied)

    def test_export_rejects_symlinked_source_ancestor(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'checkout'
            outside = Path(temporary) / 'outside'
            root.mkdir()
            (outside / 'modport').mkdir(parents=True)
            (outside / 'modport' / '__init__.py').write_text('# outside\n')
            try:
                (root / 'src').symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest('symlink creation unavailable on this platform')
            with self.assertRaisesRegex(ValueError, 'symlink'):
                copy_source_tree(root, 'src/modport', Path(temporary) / 'export')

    def test_desktop_archives_preserve_runtime_licenses_and_corresponding_source(self):
        # Tiny runtime/SDK fixtures exercise assembly only; no native runtime or
        # unfinished real SDK is launched or packaged by this test.
        for platform in ('linux', 'windows'):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / 'checkout'
                for name in PROJECT_FILES:
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('ModPort public source\n')
                (root / 'LICENSE').write_text('ModPort AGPL fixture\n')
                (root / 'pyproject.toml').write_text(
                    '[project]\nname = "modport"\nversion = "0.2.9"\n'
                    'requires-python = ">=3.10"\ndependencies = ["dispatcher-sdk==0.7.2"]\n')
                for name in ('src/modport', 'tests', 'frontend', 'src-tauri/src'):
                    (root / name).mkdir(parents=True)
                (root / 'src-tauri/tauri.conf.json').write_text('{"version": "0.1.9"}')
                (root / 'src-tauri/src/lib.rs').write_text('pub fn run() {}\n')
                (root / 'frontend/package.json').write_text('{"name": "modport-ui"}\n')
                (root / 'src/modport/__init__.py').write_text('# ModPort source\n')
                (root / 'src/modport/workflow_version.py').write_text('NEWEST_WORKFLOW_VERSION = 42\n')
                (root / 'src/modport/.env.json').write_text('{"secret": "fixture"}')
                sdk = Path(temporary) / 'sdk'
                (sdk / 'src/dispatcher_sdk').mkdir(parents=True)
                (sdk / 'src/dispatcher_sdk/__init__.py').write_text('# SDK source\n')
                (sdk / 'src/dispatcher_sdk/py.typed').write_text('')
                (sdk / 'src/dispatcher_sdk/private.key').write_text('private fixture')
                for name in ('pyproject.toml', 'LICENSE', 'NOTICE', 'README.md', 'MANIFEST.in'):
                    (sdk / name).write_text('SDK ' + name)
                (sdk / 'pyproject.toml').write_text('[project]\nname = "dispatcher-sdk"\nversion = "0.7.2"\n')
                for name in ('setup.cfg', 'README.zh-CN.md', 'RELEASING.md', 'PROVENANCE.md', 'SOURCE_MANIFEST.json', 'PKG-INFO'):
                    (sdk / name).write_text('SDK public release ' + name)
                for name in ('docs/public.md', 'examples/use_sdk.py', 'tests/test_sdk.py',
                             'scripts/release.py', 'wiki/Home.md', 'DocsforAgents/README.md',
                             '.github/workflows/test.yml', 'tests/private.key', 'docs/.env.json'):
                    path = sdk / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('SDK public source fixture')
                metadata = ('Metadata-Version: 2.4\nName: dispatcher-sdk\nVersion: 0.7.2\n'
                            'Requires-Python: >=3.10\nProvides-Extra: opensandbox\n'
                            'Requires-Dist: opensandbox==0.1.16; extra == "opensandbox"\n'
                            '\nOfficial release description fixture.\n')
                record_csv = (
                    'dispatcher_sdk/__init__.py,,\n'
                    'dispatcher_sdk/py.typed,,\n'
                    'dispatcher_sdk-0.7.2.dist-info/METADATA,,\n'
                    'dispatcher_sdk-0.7.2.dist-info/WHEEL,,\n'
                    'dispatcher_sdk-0.7.2.dist-info/licenses/LICENSE,,\n'
                    'dispatcher_sdk-0.7.2.dist-info/RECORD,,\n'
                )
                official_entries = {
                    'dispatcher_sdk/__init__.py': '# SDK official wheel source\n',
                    'dispatcher_sdk/py.typed': '',
                    'dispatcher_sdk-0.7.2.dist-info/METADATA': metadata,
                    'dispatcher_sdk-0.7.2.dist-info/WHEEL': 'Wheel-Version: 1.0\n',
                    'dispatcher_sdk-0.7.2.dist-info/RECORD': record_csv,
                    'dispatcher_sdk-0.7.2.dist-info/licenses/LICENSE': 'Official SDK license fixture',
                }
                staged = root / 'build/sdk-release/0.7.2'
                staged.mkdir(parents=True)
                wheel = staged / 'dispatcher_sdk-0.7.2-py3-none-any.whl'
                write_zip(wheel, official_entries)
                # Exercise both staged default selection and the explicit wheel override.
                supplied_wheel = None
                if platform == 'windows':
                    supplied_wheel = Path(temporary) / 'official-sdk.whl'
                    wheel.rename(supplied_wheel)
                downloads = root / 'build/desktop/downloads'
                downloads.mkdir(parents=True)
                tauri_bin = 'modport-desktop.exe' if platform == 'windows' else 'modport-desktop'
                write_zip(downloads / f'tauri-{platform}.zip', {
                    tauri_bin: 'tauri binary fixture',
                })
                (downloads / 'opencode-LICENSE.txt').write_text('OpenCode license fixture')
                if platform == 'windows':
                    write_zip(downloads / 'opencode-windows.zip', {'opencode.exe': ''})
                    write_zip(downloads / 'python-windows.zip', {'python.exe': '', 'LICENSE.txt': 'Python license fixture'})
                else:
                    write_tar(downloads / 'opencode-linux.tar.gz', {'opencode': ''})
                    write_tar(downloads / 'python-linux.tar.gz', {
                        'python/lib/python3.13/site-packages/placeholder.py': '',
                        'python/lib/python3.13/LICENSE.txt': 'Python license fixture',
                    })
                destination = Path(temporary) / 'dist'
                # These archive fixtures contain placeholder interpreter files.
                with redirect_stdout(io.StringIO()), patch("build_desktop.subprocess.run"):
                    assemble(platform, root, destination, sdk, supplied_wheel)
                bundle = destination / f'ModPort-{platform}-x64'
                self.assertEqual((bundle / 'LICENSE').read_text(), 'ModPort AGPL fixture\n')
                self.assertTrue((bundle / ('ModPort.exe' if platform == 'windows' else 'ModPort')).is_file())
                self.assertTrue((bundle / 'source/modport/scripts/build_desktop.py').is_file())
                self.assertTrue((bundle / 'source/modport/frontend/package.json').is_file())
                self.assertTrue((bundle / 'source/modport/src-tauri/src/lib.rs').is_file())
                self.assertTrue((bundle / 'source/dispatcher-sdk/pyproject.toml').is_file())
                for name in ('setup.cfg', 'README.zh-CN.md', 'RELEASING.md', 'PROVENANCE.md',
                             'SOURCE_MANIFEST.json', 'PKG-INFO', 'docs/public.md', 'examples/use_sdk.py',
                             'tests/test_sdk.py', 'scripts/release.py', 'wiki/Home.md',
                             'DocsforAgents/README.md', '.github/workflows/test.yml'):
                    self.assertTrue((bundle / 'source/dispatcher-sdk' / name).is_file(), name)
                self.assertTrue((bundle / 'runtime/dispatcher_sdk/py.typed').is_file())
                for name, content in official_entries.items():
                    self.assertEqual((bundle / 'runtime' / name).read_text(), content)
                self.assertFalse((bundle / 'runtime/dispatcher_sdk-0.7.0.dev2.dist-info').exists())
                self.assertIn('Version: 0.2.9', (bundle / 'runtime/modport-0.2.9.dist-info/METADATA').read_text())
                info = json.loads((bundle / 'build-info.json').read_text())
                self.assertEqual({key: info[key] for key in ('application_version', 'workflow_version', 'modport_version', 'sdk_version', 'desktop_shell')},
                                 {'application_version': '0.1.9', 'workflow_version': 42, 'modport_version': '0.2.9', 'sdk_version': '0.7.2', 'desktop_shell': 'tauri-v2'})
                self.assertFalse(any(p.name in {'.env.json', 'private.key'} for p in bundle.rglob('*')))
                archive = bundle.with_suffix('.zip' if platform == 'windows' else '.tar.gz')
                self.assertTrue(archive.is_file())

    def test_sdk_wheel_rejects_unsafe_entries_and_mismatched_release_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / 'sdk.whl'
            metadata = 'Metadata-Version: 2.4\nName: dispatcher-sdk\nVersion: 0.7.2\n'
            write_zip(wheel, {'dispatcher_sdk-0.7.2.dist-info/METADATA': metadata,
                              '../outside.py': '# unsafe\n'})
            with self.assertRaisesRegex(ValueError, 'Unsafe SDK wheel entry'):
                extract_sdk_wheel(wheel, root / 'runtime', '0.7.2')
            self.assertFalse((root / 'runtime').exists())
            write_zip(wheel, {'dispatcher_sdk-0.7.2.dist-info/METADATA': metadata})
            with self.assertRaisesRegex(ValueError, 'release version'):
                extract_sdk_wheel(wheel, root / 'runtime', '0.7.3')

    def test_custom_sdk_release_must_match_modport_dependency_pin_before_assembly(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sdk = root / 'sdk'
            (sdk / 'src/dispatcher_sdk').mkdir(parents=True)
            (sdk / 'pyproject.toml').write_text('[project]\nversion = "0.7.3"\n')
            (root / 'pyproject.toml').write_text(
                '[project]\nname = "modport"\nversion = "0.2.0"\n'
                'dependencies = ["dispatcher-sdk==0.7.2"]\n')
            with self.assertRaisesRegex(ValueError, 'dependency pin'):
                assemble('linux', root, root / 'dist', sdk, root / 'custom-sdk.whl')
            self.assertFalse((root / 'dist').exists())

    def test_posix_import_safety_rule_catches_unguarded_fcntl_and_allows_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/modport/bad_runner.py": "import fcntl as _stdlib_fcntl\n",
                    "src/modport/bad_func.py": "def lock():\n    import resource\n",
                    "src/modport/good_try.py": (
                        "try:\n"
                        "    import fcntl as _stdlib_fcntl\n"
                        "except ImportError:\n"
                        "    _stdlib_fcntl = None\n"
                    ),
                    "src/modport/good_os.py": (
                        "import os\n"
                        "def lock():\n"
                        "    if os.name != 'nt':\n"
                        "        import fcntl\n"
                    ),
                },
            )
            violations = linter.check_cross_platform_posix_import_safety(root)
            flagged = {v.path for v in violations}
            self.assertEqual({"src/modport/bad_runner.py", "src/modport/bad_func.py"}, flagged)


if __name__ == '__main__':
    unittest.main()
