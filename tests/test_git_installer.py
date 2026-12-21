"""Unit tests for Git runtime discovery, non-PATH scanning, custom binding, and portable Git installer."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

from modport.desktop_i18n import language_scope
from modport.desktop_service import DesktopApplication
from modport.git_installer import (
    GitInstallCancelled,
    GitInstallProgress,
    _inspect_git_home_candidate,
    _safe_extract_git_tar_gz,
    _safe_extract_git_zip,
    _system_git_roots,
    clear_configured_git_home,
    configure_local_git_home,
    discover_git_runtime,
    ensure_git_on_path,
    install_git_runtime,
    list_git_runtimes,
    managed_gits_dir,
    resolve_git_mirror_order,
    resolve_git_platform,
    validate_local_git_directory,
)


def _write_fake_git(home: Path, version: str = "2.47.1", *, windows_layout: bool = False) -> Path:
    if windows_layout or os.name == "nt":
        cmd_dir = home / "cmd"
        cmd_dir.mkdir(parents=True, exist_ok=True)
        git_bin = cmd_dir / "git.exe"
        git_bin.write_bytes(b"MZ-fake-git")
        return home
    bin_dir = home / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    git_bin = bin_dir / "git"
    git_bin.write_text(
        f"#!/bin/sh\necho 'git version {version}'\nexit 0\n",
        encoding="utf-8",
    )
    git_bin.chmod(0o755)
    return home


def _build_fake_git_tar_gz(version: str = "2.48.0", *, with_libexec: bool = False) -> bytes:
    buf = io.BytesIO()
    script = f"#!/bin/sh\necho 'git version {version}'\nexit 0\n".encode("utf-8")
    padding = b"# " + os.urandom(2048).hex().encode("ascii") + b"\n"
    entries: list[tuple[str, bytes, int]] = [
        ("./bin/git", script + padding, 0o755),
        ("./share/git-core/templates/description", b"Unnamed repository\n", 0o644),
    ]
    if with_libexec:
        entries.append(("./libexec/git-core/git-remote-https", script + padding, 0o755))
        entries.append(("./ssl/cacert.pem", b"-----BEGIN CERTIFICATE-----\n", 0o644))
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_name, payload, mode in entries:
            info = tarfile.TarInfo(name=rel_name)
            info.size = len(payload)
            info.mode = mode
            tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def _build_fake_mingit_zip(version: str = "2.48.0") -> bytes:
    buf = io.BytesIO()
    padding = b"0" * 2048
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("cmd/git.exe", b"MZ-fake-git-" + padding)
        zf.writestr("mingw64/bin/git.exe", b"MZ-fake-mingw-git-" + padding)
        zf.writestr("etc/gitconfig", f"# git {version}\n".encode("utf-8"))
    return buf.getvalue()


class _FakeHttpResponse(io.BytesIO):
    def __init__(
        self,
        initial_bytes: bytes = b"",
        *,
        headers: dict[str, str] | None = None,
        url: str | None = None,
    ):
        super().__init__(initial_bytes)
        self.headers = headers or {}
        self._url = url

    def geturl(self) -> str:
        return self._url or ""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _make_fake_posix_github_opener(archive_bytes: bytes, *, arch_token: str = "ubuntu-x64.tar.gz"):
    calls: list[str] = []

    def opener(req, timeout=60.0):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        calls.append(url)
        if url.endswith("/releases/latest"):
            return _FakeHttpResponse(
                b"<html></html>",
                url="https://github.com/desktop/dugite-native/releases/tag/v2.48.0-1",
            )
        if "/expanded_assets/" in url:
            html = (
                f'<a href="/desktop/dugite-native/releases/download/v2.48.0-1/'
                f'dugite-native-v2.48.0-abc-{arch_token}">download</a>'
            ).encode("utf-8")
            return _FakeHttpResponse(html, url=url)
        return _FakeHttpResponse(
            archive_bytes,
            headers={"Content-Length": str(len(archive_bytes))},
            url=url,
        )

    return opener, calls


class GitInstallerTests(unittest.TestCase):
    def test_platform_and_mirror_order(self) -> None:
        self.assertEqual(resolve_git_platform(sys_platform="win32", machine="AMD64"), ("windows", "x64"))
        self.assertEqual(resolve_git_platform(sys_platform="win32", machine="ARM64"), ("windows", "arm64"))
        self.assertEqual(resolve_git_platform(sys_platform="darwin", machine="arm64"), ("mac", "arm64"))
        self.assertEqual(resolve_git_platform(sys_platform="linux", machine="x86_64"), ("linux", "x64"))

        self.assertEqual(
            resolve_git_mirror_order("auto", locale="zh-CN", sys_platform="win32"),
            ["npmmirror", "huaweicloud", "github"],
        )
        self.assertEqual(
            resolve_git_mirror_order("auto", locale="en", sys_platform="win32"),
            ["github", "npmmirror", "huaweicloud"],
        )
        self.assertEqual(resolve_git_mirror_order("auto", locale="zh-CN", sys_platform="linux"), ["github"])
        self.assertEqual(resolve_git_mirror_order("auto", locale="en", sys_platform="darwin"), ["github"])
        with self.assertRaises(RuntimeError):
            resolve_git_mirror_order("npmmirror", locale="zh-CN", sys_platform="linux")

    def test_windows_system_git_roots_cover_program_files_scoop_github_desktop_and_vs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pf = root / "Program Files"
            la = root / "AppData" / "Local"
            home = root / "UserHome"

            (pf / "Git" / "cmd").mkdir(parents=True)
            (pf / "Git" / "cmd" / "git.exe").write_bytes(b"MZ")
            gh_git = la / "GitHubDesktop" / "app-3.4.0" / "resources" / "app" / "git" / "cmd"
            gh_git.mkdir(parents=True)
            (gh_git / "git.exe").write_bytes(b"MZ")
            vs_git = (
                pf
                / "Microsoft Visual Studio"
                / "2022"
                / "Community"
                / "Common7"
                / "IDE"
                / "CommonExtensions"
                / "Microsoft"
                / "TeamFoundation"
                / "Team Explorer"
                / "Git"
                / "mingw64"
                / "bin"
            )
            vs_git.mkdir(parents=True)
            (vs_git / "git.exe").write_bytes(b"MZ")
            scoop_git = home / "scoop" / "apps" / "git" / "current" / "cmd"
            scoop_git.mkdir(parents=True)
            (scoop_git / "git.exe").write_bytes(b"MZ")

            fake_env = {"ProgramFiles": str(pf), "LOCALAPPDATA": str(la)}
            roots = _system_git_roots(fake_env, home, sys_platform="win32")
            self.assertIn(pf / "Git", roots)
            self.assertIn(la / "GitHubDesktop" / "app-3.4.0" / "resources" / "app" / "git", roots)
            self.assertIn(vs_git.parent.parent, roots)
            self.assertIn(home / "scoop" / "apps" / "git" / "current", roots)

            # Verify cmd/git.exe preference and mingw64/bin normalization on Windows layout
            discovered_pf = _inspect_git_home_candidate(pf / "Git", "system", is_windows=True)
            self.assertIsNotNone(discovered_pf)
            assert discovered_pf is not None
            self.assertEqual(discovered_pf.git_executable.parent.name.lower(), "cmd")
            self.assertEqual(discovered_pf.git_home, (pf / "Git").resolve())

            discovered_vs = _inspect_git_home_candidate(vs_git.parent.parent, "system", is_windows=True)
            self.assertIsNotNone(discovered_vs)
            assert discovered_vs is not None
            self.assertEqual(discovered_vs.git_home, vs_git.parent.parent.resolve())

    def test_discovery_priority_custom_modport_global_and_path_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_root = root / "data"
            home = root / "home"
            custom_dir = _write_fake_git(root / "custom-git", "2.49.0")
            modport_dir = _write_fake_git(managed_gits_dir(data_root) / "portable-git", "2.48.0")
            global_dir = _write_fake_git(home / ".gits" / "portable-git", "2.47.0")
            non_path_sys = _write_fake_git(root / "other-sys-git", "2.46.0")

            # Without PATH, discovers non-PATH modport / global installs
            found_mp = discover_git_runtime(
                data_root,
                which_fn=lambda _: None,
                home_dir=home,
                include_system_dirs=False,
                environ={"PATH": ""},
            )
            self.assertIsNotNone(found_mp)
            assert found_mp is not None
            self.assertEqual(found_mp.source, "modport")
            self.assertEqual(found_mp.git_home, modport_dir.resolve())

            # ensure_git_on_path injects discovered non-PATH Git into PATH
            env_copy = {"PATH": ""}
            ensured = ensure_git_on_path(
                data_root,
                environ=env_copy,
                which_fn=lambda _: None,
                home_dir=home,
                include_system_dirs=False,
            )
            self.assertIsNotNone(ensured)
            self.assertIn(str(modport_dir.resolve() / "bin"), env_copy["PATH"])

            # Custom Git overrides ModPort and Global
            bound = configure_local_git_home(data_root, custom_dir / "bin")
            self.assertEqual(bound.source, "custom")
            self.assertEqual(bound.version, "2.49.0")
            self.assertEqual(bound.git_home, custom_dir.resolve())

            runtimes = list_git_runtimes(
                data_root,
                which_fn=lambda _: str(non_path_sys / "bin" / "git"),
                home_dir=home,
                include_system_dirs=False,
                environ={"PATH": ""},
            )
            self.assertEqual([rt.source for rt in runtimes[:3]], ["custom", "modport", "global"])

            # Clear custom restores modport priority
            self.assertTrue(clear_configured_git_home(data_root))
            after_clear = discover_git_runtime(
                data_root,
                which_fn=lambda _: None,
                home_dir=home,
                include_system_dirs=False,
                environ={"PATH": ""},
            )
            self.assertIsNotNone(after_clear)
            assert after_clear is not None
            self.assertEqual(after_clear.source, "modport")
            self.assertEqual(global_dir.resolve(), runtimes[2].git_home)

    def test_validate_local_git_directory_rejects_invalid_and_accepts_bin_or_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty = root / "empty"
            empty.mkdir()
            with self.assertRaises(ValueError):
                validate_local_git_directory(empty)
            with self.assertRaises(ValueError):
                validate_local_git_directory("relative/path")

            git_dir = _write_fake_git(root / "my-git", "2.47.5")
            res = validate_local_git_directory(git_dir / "bin")
            self.assertEqual(res.git_home, git_dir.resolve())
            self.assertEqual(res.version, "2.47.5")

    def test_archive_extraction_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_zip = root / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", "evil")
            with self.assertRaises(RuntimeError):
                _safe_extract_git_zip(bad_zip, root / "out-zip")

            bad_tar = root / "bad.tar.gz"
            with tarfile.open(bad_tar, "w:gz") as tf:
                info = tarfile.TarInfo(name="../escape.txt")
                info.size = 4
                tf.addfile(info, io.BytesIO(b"evil"))
            with self.assertRaises(RuntimeError):
                _safe_extract_git_tar_gz(bad_tar, root / "out-tar")

    def test_install_git_runtime_downloads_extracts_verifies_and_activates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_root = root / "data"
            home = root / "home"
            archive = _build_fake_git_tar_gz("2.48.0", with_libexec=True)
            opener, calls = _make_fake_posix_github_opener(archive)
            stages: list[str] = []
            env_copy = {"PATH": ""}

            with patch("modport.git_installer.resolve_git_platform", return_value=("linux", "x64")):
                outcome = install_git_runtime(
                    data_root,
                    scope="modport",
                    mirror="auto",
                    locale="zh-CN",
                    home_dir=home,
                    which_fn=lambda _: None,
                    include_system_dirs=False,
                    environ=env_copy,
                    opener=opener,
                    update_os_user_env=False,
                    progress_cb=lambda p: stages.append(p.stage),
                )

            self.assertFalse(outcome.reused_existing)
            self.assertEqual(outcome.runtime.source, "modport")
            self.assertEqual(outcome.runtime.version, "2.48.0")
            self.assertTrue(outcome.runtime.git_executable.is_file())
            self.assertIn(str(outcome.runtime.git_executable.parent), env_copy["PATH"])
            self.assertGreaterEqual(len(calls), 3)
            for stage in ("checking", "resolving", "downloading", "extracting", "verifying", "configuring"):
                self.assertIn(stage, stages)

            # Second call reuses existing installation without network requests
            reused = install_git_runtime(
                data_root,
                scope="modport",
                mirror="auto",
                locale="zh-CN",
                home_dir=home,
                which_fn=lambda _: None,
                include_system_dirs=False,
                environ=env_copy,
                opener=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not download")),
                update_os_user_env=False,
            )
            self.assertTrue(reused.reused_existing)
            self.assertEqual(reused.runtime.git_home, outcome.runtime.git_home)

    def test_desktop_application_git_environment_and_setup_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_root = root / "app-data"
            app = DesktopApplication(data_root)
            try:
                with patch("modport.git_installer.discover_git_runtime", return_value=None):
                    env = app.environment()
                checks = {item["id"]: item for item in env["checks"]}
                self.assertFalse(checks["git"]["ready"])
                self.assertEqual(checks["git"]["action"], "install_git_modport")
                self.assertEqual(checks["git"]["secondary_action"], "install_git_global")
                self.assertIn("git_install", env)
                self.assertEqual(env["git_install"]["state"], "idle")

                # Local Git directory binding via /api/local-git and clear via /api/setup/git/clear-custom
                fake_git = _write_fake_git(root / "local-git", "2.49.2")
                with language_scope("zh-CN"):
                    bound = app.request("POST", "/api/local-git", {"path": str(fake_git)})
                self.assertFalse(bound["cancelled"])
                self.assertEqual(bound["version"], "2.49.2")
                self.assertIn("自定义", bound["detail"])
                git_chk = next(c for c in bound["environment"]["checks"] if c["id"] == "git")
                self.assertTrue(git_chk["ready"])
                self.assertEqual(git_chk["source"], "custom")

                with language_scope("en"):
                    cleared = app.request("POST", "/api/setup/git/clear-custom", {})
                self.assertIn("Cleared custom Git", cleared["message"])

                # Background install start + cancel lifecycle
                started_evt = threading.Event()
                release_evt = threading.Event()

                def blocking_install(*_args, **kwargs):
                    cb = kwargs.get("progress_cb")
                    cancel_ev = kwargs.get("cancel_event")
                    if cb:
                        cb(
                            GitInstallProgress(
                                stage="downloading",
                                mirror_id="github",
                                source_host="github.com",
                                downloaded_bytes=1024,
                                total_bytes=4096,
                            )
                        )
                    started_evt.set()
                    while not release_evt.is_set():
                        if cancel_ev is not None and cancel_ev.is_set():
                            raise GitInstallCancelled("cancelled")
                        time.sleep(0.02)
                    raise GitInstallCancelled("cancelled")

                with patch("modport.git_installer.install_git_runtime", side_effect=blocking_install), \
                        patch("modport.git_installer.discover_git_runtime", return_value=None):
                    resp = app.request("POST", "/api/setup/git/start", {"scope": "modport", "mirror": "auto"})
                    self.assertTrue(resp["started"])
                    self.assertTrue(resp["git_install"]["active"])
                    self.assertTrue(started_evt.wait(timeout=3.0))
                    polled = app.request("GET", "/api/setup/git")
                    self.assertEqual(polled["stage"], "downloading")
                    self.assertEqual(polled["percent"], 25.0)
                    cancelled = app.request("POST", "/api/setup/git/cancel", {})
                    self.assertIn(cancelled["state"], {"cancelling", "cancelled"})
                    release_evt.set()
                    deadline = time.time() + 3.0
                    while time.time() < deadline:
                        st = app.request("GET", "/api/setup/git")
                        if not st["active"]:
                            break
                        time.sleep(0.02)
                    final_st = app.request("GET", "/api/setup/git")
                    self.assertEqual(final_st["state"], "cancelled")
            finally:
                app.java_installer.shutdown()
                app.git_installer.shutdown()

    def test_clear_custom_git_restores_original_system_git_after_multiple_selections(self) -> None:
        orig_path = os.environ.get("PATH", "")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sys_git_a = _write_fake_git(root / "sys-a", "2.40.0")
            sys_git_b = _write_fake_git(root / "sys-b", "2.39.0")
            custom_one = _write_fake_git(root / "one", "2.49.1")
            custom_two = _write_fake_git(root / "two", "2.49.2")
            baseline_path = os.pathsep.join([str(sys_git_a / "bin"), str(sys_git_b / "bin"), orig_path])
            os.environ["PATH"] = baseline_path
            app = DesktopApplication(root / "data")
            try:
                expected_orig = shutil.which("git")
                self.assertEqual(Path(expected_orig or "").resolve(), (sys_git_a / "bin" / ("git.exe" if os.name == "nt" else "git")).resolve())

                app.request("POST", "/api/local-git", {"path": str(custom_one)})
                self.assertEqual(Path(shutil.which("git") or "").resolve(), (custom_one / "bin" / ("git.exe" if os.name == "nt" else "git")).resolve())

                app.request("POST", "/api/local-git", {"path": str(custom_two)})
                self.assertEqual(Path(shutil.which("git") or "").resolve(), (custom_two / "bin" / ("git.exe" if os.name == "nt" else "git")).resolve())

                cleared = app.request("POST", "/api/setup/git/clear-custom", {})
                self.assertEqual(shutil.which("git"), expected_orig)
                git_check = next(item for item in cleared["environment"]["checks"] if item["id"] == "git")
                self.assertEqual(git_check["source"], "system")
                self.assertNotIn(str(custom_one.resolve()), git_check["detail"])
                self.assertNotIn(str(custom_two.resolve()), git_check["detail"])
                self.assertIn(str((sys_git_a / "bin").resolve()), git_check["detail"])

                # Selecting an already-on-PATH secondary entry and clearing restores original PATH order without deleting it
                app.request("POST", "/api/local-git", {"path": str(sys_git_b)})
                self.assertEqual(Path(shutil.which("git") or "").resolve(), (sys_git_b / "bin" / ("git.exe" if os.name == "nt" else "git")).resolve())
                cleared2 = app.request("POST", "/api/setup/git/clear-custom", {})
                self.assertEqual(shutil.which("git"), expected_orig)
                path_parts = os.environ.get("PATH", "").split(os.pathsep)
                self.assertIn(str(sys_git_b / "bin"), path_parts)
                self.assertLess(path_parts.index(str(sys_git_a / "bin")), path_parts.index(str(sys_git_b / "bin")))
                git_check2 = next(item for item in cleared2["environment"]["checks"] if item["id"] == "git")
                self.assertEqual(git_check2["source"], "system")

                # Isolated environ dict calls never delete pre-existing os.environ PATH entries on clear
                from modport import git_installer as gi

                gi.configure_local_git_home(root / "data", sys_git_b)
                gi.ensure_git_on_path(root / "data", environ={"PATH": str(sys_git_a / "bin")})
                gi.clear_configured_git_home(root / "data")
                self.assertIn(str(sys_git_b / "bin"), os.environ.get("PATH", "").split(os.pathsep))

                # Simulated process restart with persisted custom Git already prepended to PATH still clears cleanly
                gi.configure_local_git_home(root / "data", custom_two)
                gi._CUSTOM_GIT_ADDED_PATHS.clear()
                gi._CUSTOM_GIT_MOVED_PATHS.clear()
                gi._PREEXISTING_OS_PATH_CUSTOM_BINS.clear()
                gi._RECENT_CLEARED_CUSTOM_GIT_BINS.clear()
                os.environ["PATH"] = os.pathsep.join([str(custom_two / "bin"), baseline_path])
                cleared3 = app.request("POST", "/api/setup/git/clear-custom", {})
                self.assertEqual(shutil.which("git"), expected_orig)
                git_check3 = next(item for item in cleared3["environment"]["checks"] if item["id"] == "git")
                self.assertEqual(git_check3["source"], "system")
                self.assertNotIn(str(custom_two.resolve()), git_check3["detail"])
            finally:
                app.java_installer.shutdown()
                app.git_installer.shutdown()
                os.environ["PATH"] = orig_path


if __name__ == "__main__":
    unittest.main()
