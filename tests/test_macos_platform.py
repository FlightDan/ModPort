"""Focused unit tests for macOS launchd supervision, Seatbelt sandbox, and .app desktop assembly."""
from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

from modport.desktop_driver import PersistentSupervisor, _scheduler_exit_code
from modport.desktop_service import DesktopApplication
from modport.desktop_state import DesktopState
from modport.macos_build import build_command as macos_build_command
from modport.macos_sandbox import MacOSSandboxSpec, build_seatbelt_profile
from modport.shared_environment import _enable_subreaper
from modport.windows_sandbox import SandboxMount, translate_sandbox_paths


class MacOSPlatformSupportTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_seatbelt_profile_denies_writes_and_host_home_then_allows_mounts(self) -> None:
        host_home = self.root / "Users" / "tester"
        workspace = host_home / "Projects" / "demo-mod"
        gradle_cache = host_home / ".modport" / "gradle-cache"
        java_home = host_home / ".modport" / "jdks" / "temurin-21" / "Contents" / "Home"
        out_dir = workspace / "build"
        private_root = host_home / ".modport" / "toolchains" / "macos-sandboxes" / "abc123"
        for d in (workspace, gradle_cache, java_home, out_dir, private_root):
            d.mkdir(parents=True, exist_ok=True)
        private_home = private_root / "home"
        private_tmp = private_root / "tmp"
        private_home.mkdir()
        private_tmp.mkdir()

        spec = MacOSSandboxSpec(
            argv=["/bin/bash", "/workspace/gradlew", "compileJava"],
            cwd=workspace,
            private_root=private_root,
            mounts=[
                SandboxMount(workspace, "/workspace", readonly=True),
                SandboxMount(out_dir, "/workspace-output-0", readonly=False),
                SandboxMount(gradle_cache, "/gradle-cache", readonly=False),
                SandboxMount(java_home, "/java-home", readonly=True),
            ],
            network_policy="none",
            java_home=java_home,
        )
        profile = build_seatbelt_profile(
            spec,
            host_home=host_home,
            private_home=private_home,
            private_tmp=private_tmp,
        )
        self.assertIn("(version 1)", profile)
        self.assertIn("(deny file-write*)", profile)
        self.assertIn(f'(deny file-read-data (subpath "{host_home}"))', profile)
        self.assertIn(f'(deny file-read* (subpath "{private_root}"))', profile)
        # Read-only workspace must appear before writable child mount and must not get file-write*
        self.assertIn(f'(allow file-read* (subpath "{workspace}"))', profile)
        self.assertNotIn(f'(allow file-write* (subpath "{workspace}"))', profile)
        self.assertIn(f'(allow file-write* (subpath "{out_dir}"))', profile)
        self.assertLess(
            profile.index(f'(deny file-read-data (subpath "{host_home}"))'),
            profile.index(f'(allow file-read* (subpath "{workspace}"))'),
        )
        self.assertLess(
            profile.index(f'(allow file-read* (subpath "{workspace}"))'),
            profile.index(f'(allow file-write* (subpath "{out_dir}"))'),
        )
        self.assertIn('(allow network-outbound (remote ip "localhost:*"))', profile)

        translated = translate_sandbox_paths(spec.argv, spec.mounts)
        self.assertEqual(translated, ["/bin/bash", f"{workspace}/gradlew", "compileJava"])

    def test_macos_build_command_emits_seatbelt_spec_and_mounts(self) -> None:
        run_root = self.root / "run-1"
        ws = run_root / "workspaces" / "target"
        java_home = self.root / "jdk-21" / "Contents" / "Home"
        (java_home / "bin").mkdir(parents=True)
        (java_home / "bin" / "java").write_text("#!/bin/sh\n", encoding="utf-8")
        ws.mkdir(parents=True)
        (ws / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")

        cmd = macos_build_command(
            run_root,
            ws,
            ["bash", "/workspace/gradlew", "--no-daemon", "compileJava"],
            cache_name="target-gradle-cache",
            java_home=java_home,
            timeout_seconds=120.0,
            _defer_shared_lease=True,
        )
        self.assertIn("--spec", cmd)
        spec_path = Path(cmd[cmd.index("--spec") + 1])
        self.assertTrue(spec_path.is_file())
        spec_doc = json.loads(spec_path.read_text(encoding="utf-8"))
        self.assertEqual(spec_doc["cwd"], str(ws))
        self.assertEqual(spec_doc["java_home"], str(java_home))
        mount_targets = {m["target"]: m for m in spec_doc["mounts"]}
        self.assertEqual(mount_targets["/workspace"]["source"], str(ws))
        self.assertEqual(mount_targets["/java-home"]["source"], str(java_home))
        self.assertTrue(mount_targets["/java-home"]["readonly"])

    def test_launchd_supervisor_check_launch_stop_and_exit_code(self) -> None:
        state = DesktopState(self.root / "desktop-data")
        inst_id = "desktop-" + "a" * 32
        run_dir = state.run_dir(inst_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        run_id = "run-macos-001"
        (run_dir / "run.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
        state.register(inst_id, "macOS Test")

        calls: list[list[str]] = []

        def fake_exec(argv, **kwargs):
            calls.append(list(argv))
            if argv[:2] == ["launchctl", "bootstrap"]:
                from modport.evidence import atomic_json
                from modport.platform_runtime import process_birth

                atomic_json(
                    run_dir / "desktop-watchdog-state.json",
                    {
                        "instance": inst_id,
                        "execution_run_id": run_id,
                        "pid": os.getpid(),
                        "birth": process_birth(os.getpid()),
                        "at": time.time(),
                        "state": "running",
                    },
                )
            return subprocess.CompletedProcess(argv, 0, "", "")

        sup = PersistentSupervisor(state, platform_name="Darwin", execute=fake_exec)
        with patch("modport.desktop_driver.shutil.which", return_value="/bin/launchctl"):
            ready, detail = sup.check()
        self.assertTrue(ready)
        self.assertIn("launchd", detail)

        launched = sup._launch_service(inst_id)
        self.assertEqual(launched["kind"], "launchd")
        self.assertEqual(launched["label"], f"io.github.flightdan.modport.{inst_id}")
        self.assertEqual(launched["driver_state"], "running")

        plist_path = state.root / "supervision" / f"{launched['label']}.plist"
        self.assertTrue(plist_path.is_file())
        plist_doc = plistlib.loads(plist_path.read_bytes())
        self.assertEqual(plist_doc["Label"], launched["label"])
        self.assertTrue(plist_doc["RunAtLoad"])
        self.assertEqual(plist_doc["KeepAlive"], {"SuccessfulExit": False})
        self.assertIn("--instance", plist_doc["ProgramArguments"])

        stopped = sup._stop_service(inst_id)
        self.assertEqual(stopped["state"], "stopped")
        self.assertTrue(any(c[:2] == ["launchctl", "bootout"] for c in calls))

        self.assertEqual(_scheduler_exit_code(78, platform_name="Darwin"), 0)
        self.assertEqual(_scheduler_exit_code(1, platform_name="Darwin"), 1)

    def test_darwin_environment_checks_and_subreaper(self) -> None:
        with patch("modport.shared_environment.sys.platform", "darwin"):
            _enable_subreaper()

        app = DesktopApplication(self.root / "app-data")
        with (
            patch("modport.desktop_service.platform.system", return_value="Darwin"),
            patch("modport.desktop_service.shutil.which", side_effect=lambda name: f"/usr/bin/{name}" if name in {"git", "sandbox-exec", "launchctl"} else None),
            patch.object(app.supervisor, "check", return_value=(True, "macOS launchd supervision is available; native acceptance pending")),
        ):
            env = app.environment()
        by_id = {c["id"]: c for c in env["checks"]}
        self.assertIn("sandbox", by_id)
        self.assertTrue(by_id["sandbox"]["ready"])
        self.assertIn("Seatbelt", by_id["sandbox"]["label"])

    def test_build_desktop_assembles_macos_app_bundle_layout(self) -> None:
        scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
        sys.path.insert(0, str(scripts_dir))
        try:
            import build_desktop
        finally:
            sys.path.remove(str(scripts_dir))

        fake_root = self.root / "repo"
        (fake_root / "src" / "modport").mkdir(parents=True)
        (fake_root / "src" / "modport" / "__init__.py").write_text("", encoding="utf-8")
        (fake_root / "src" / "modport" / "workflow_version.py").write_text("NEWEST_WORKFLOW_VERSION = 1\n", encoding="utf-8")
        (fake_root / "tests").mkdir()
        (fake_root / "frontend").mkdir()
        (fake_root / "src-tauri" / "icons").mkdir(parents=True)
        (fake_root / "src-tauri" / "icons" / "icon.icns").write_bytes(b"icns-demo")
        (fake_root / "src-tauri" / "tauri.conf.json").write_text(
            json.dumps({"version": "2.0.0", "identifier": "io.github.flightdan.modport"}),
            encoding="utf-8",
        )
        (fake_root / "docs").mkdir()
        (fake_root / "scripts").mkdir()
        for f in (
            "pyproject.toml", "setup.py", "MANIFEST.in", "README.md", "README.en.md",
            "LICENSE", "NOTICE", "ATTRIBUTION.md", "THIRD_PARTY_NOTICES.md",
            "CONTRIBUTING.md", "SECURITY.md",
            "scripts/build_source.py", "scripts/build_desktop.py", "scripts/export_openapi.py",
            "scripts/lint_repo_invariants.py", "scripts/run_robustness.py",
            "docs/README.md", "docs/WORKFLOW.md", "docs/EVIDENCE_PROTOCOL.md",
            "docs/DESKTOP.md", "docs/BUILDING.md", "docs/WIKI_KNOWLEDGE.md",
        ):
            p = fake_root / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# stub\n", encoding="utf-8")
        (fake_root / "pyproject.toml").write_text(
            '[project]\nname = "modport"\nversion = "2.0.0"\ndependencies = ["dispatcher-sdk==0.9.0.dev2"]\n',
            encoding="utf-8",
        )

        fake_sdk = self.root / "dispatcher-sdk"
        (fake_sdk / "src" / "dispatcher_sdk").mkdir(parents=True)
        (fake_sdk / "src" / "dispatcher_sdk" / "__init__.py").write_text("", encoding="utf-8")
        for f in ("pyproject.toml", "LICENSE", "NOTICE", "README.md", "MANIFEST.in"):
            (fake_sdk / f).write_text("# sdk\n", encoding="utf-8")
        (fake_sdk / "pyproject.toml").write_text(
            '[project]\nname = "dispatcher-sdk"\nversion = "0.9.0.dev2"\n',
            encoding="utf-8",
        )

        fake_wheel = self.root / "dispatcher_sdk-0.9.0.dev2-py3-none-any.whl"
        with zipfile.ZipFile(fake_wheel, "w") as whl:
            whl.writestr("dispatcher_sdk/__init__.py", "")
            whl.writestr(
                "dispatcher_sdk-0.9.0.dev2.dist-info/METADATA",
                "Metadata-Version: 2.1\nName: dispatcher-sdk\nVersion: 0.9.0.dev2\n",
            )

        downloads = fake_root / "build" / "desktop" / "downloads"
        downloads.mkdir(parents=True)
        py_stage = self.root / "py-stage" / "python" / "lib" / "python3.13" / "site-packages"
        py_stage.mkdir(parents=True)
        (self.root / "py-stage" / "python" / "bin").mkdir(parents=True)
        (self.root / "py-stage" / "python" / "bin" / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
        with tarfile.open(downloads / "python-macos-arm64.tar.gz", "w:gz") as tf:
            tf.add(self.root / "py-stage" / "python", arcname="python")

        fake_bin = self.root / "modport-desktop"
        fake_bin.write_bytes(b"\xcf\xfa\xed\xfe")

        dest = self.root / "out"
        with patch.object(build_desktop, "_install_runtime_requirements"):
            build_desktop.assemble(
                "macos-arm64",
                fake_root,
                dest,
                fake_sdk,
                fake_wheel,
                tauri_binary=fake_bin,
            )

        bundle = dest / "ModPort-macos-arm64"
        app = bundle / "ModPort.app"
        self.assertTrue((app / "Contents" / "MacOS" / "ModPort").is_file())
        self.assertTrue((app / "Contents" / "Info.plist").is_file())
        self.assertTrue((app / "Contents" / "Resources" / "icon.icns").is_file())
        self.assertTrue((app / "Contents" / "Resources" / "runtime" / "modport" / "__init__.py").is_file())
        self.assertTrue((app / "Contents" / "Resources" / "runtime" / "dispatcher_sdk" / "__init__.py").is_file())
        pth = app / "Contents" / "Resources" / "python" / "lib" / "python3.13" / "site-packages" / "modport-runtime.pth"
        self.assertEqual(pth.read_text(encoding="utf-8"), "../../../../runtime\n")
        first_open_note = (bundle / "首次打开说明-macOS.txt").read_text(encoding="utf-8")
        self.assertIn("xattr -dr com.apple.quarantine .", first_open_note)
        self.assertNotIn("xattr -cr ModPort.app", first_open_note)
        info = json.loads((bundle / "build-info.json").read_text(encoding="utf-8"))
        self.assertEqual(info["platform"], "macos-arm64")
        self.assertEqual(info["native_macos_acceptance"], "unverified")
        self.assertTrue((dest / "ModPort-macos-arm64.tar.gz").is_file())

    def test_tauri_cargo_default_custom_protocol_and_embedded_asset_guard(self) -> None:
        try:
            import tomllib
        except ModuleNotFoundError:
            from setuptools._vendor import tomli as tomllib

        repo_root = Path(__file__).resolve().parents[1]
        cargo_toml = tomllib.loads((repo_root / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8"))
        features = cargo_toml.get("features", {})
        self.assertIn("custom-protocol", features.get("default", []))
        self.assertIn("tauri/custom-protocol", features.get("custom-protocol", []))

        scripts_dir = repo_root / "scripts"
        sys.path.insert(0, str(scripts_dir))
        try:
            import build_desktop
        finally:
            sys.path.remove(str(scripts_dir))

        fake_root = self.root / "guard-repo"
        assets_dir = fake_root / "src" / "modport" / "ui_static" / "assets"
        assets_dir.mkdir(parents=True)
        (assets_dir / "index-BHKBbw81.js").write_text("console.log('ok');\n", encoding="utf-8")
        (assets_dir / "index-c5uvnup8.css").write_text("body{}\n", encoding="utf-8")

        dev_binary = self.root / "modport-desktop-dev"
        dev_binary.write_bytes(b"\xcf\xfa\xed\xfehttp://127.0.0.1:5173\x00")
        with self.assertRaisesRegex(ValueError, "missing embedded frontend assets"):
            build_desktop._verify_tauri_binary_embeds_frontend(dev_binary, fake_root)

        prod_binary = self.root / "modport-desktop-prod"
        prod_binary.write_bytes(
            b"\xcf\xfa\xed\xfe/assets/index-BHKBbw81.js\x00/assets/index-c5uvnup8.css\x00"
        )
        build_desktop._verify_tauri_binary_embeds_frontend(prod_binary, fake_root)


if __name__ == "__main__":
    unittest.main()
