"""Unit tests for Java runtime discovery, reuse, managed/user-global installation, and UI wiring."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

from modport.build_environment import _discover_bootstrap_java_home
from modport.desktop_i18n import language_scope
from modport.desktop_service import DesktopApplication
from modport.java_installer import (
    JavaInstallCancelled,
    JavaInstallProgress,
    _safe_extract_tar_gz,
    _safe_extract_zip,
    _validate_https_download_url,
    clear_configured_java_home,
    configure_local_java_home,
    discover_java_runtime,
    install_java_runtime,
    list_java_runtimes,
    resolve_adoptium_platform,
    resolve_mirror_order,
)
from modport.source_context import _tools


def _write_fake_jdk(home: Path, major: int = 21, *, include_javac: bool = True) -> Path:
    bin_dir = home / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe_name = "java.exe" if os.name == "nt" else "java"
    javac_name = "javac.exe" if os.name == "nt" else "javac"
    java_bin = bin_dir / exe_name
    if os.name == "nt":
        java_bin.write_bytes(b"MZ-fake-java")
    else:
        java_bin.write_text(
            f'#!/bin/sh\necho \'openjdk version "{major}.0.5" 2026-10-15\' >&2\nexit 0\n',
            encoding="utf-8",
        )
        java_bin.chmod(0o755)
    if include_javac:
        javac_bin = bin_dir / javac_name
        javac_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        if os.name != "nt":
            javac_bin.chmod(0o755)
    (home / "release").write_text(f'JAVA_VERSION="{major}.0.5"\n', encoding="utf-8")
    return home


def _build_fake_jdk_tar_gz(major: int = 21) -> bytes:
    buf = io.BytesIO()
    prefix = f"jdk-{major}.0.5+11"
    exe_name = "java.exe" if os.name == "nt" else "java"
    javac_name = "javac.exe" if os.name == "nt" else "javac"
    script = f'#!/bin/sh\necho \'openjdk version "{major}.0.5"\' >&2\nexit 0\n'.encode("utf-8")
    padding = b"# " + os.urandom(2048).hex().encode("ascii") + b"\n"
    release_bytes = f'JAVA_VERSION="{major}.0.5"\n'.encode("utf-8")

    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_name, payload, mode in (
            (f"{prefix}/release", release_bytes, 0o644),
            (f"{prefix}/bin/{exe_name}", script + padding, 0o755),
            (f"{prefix}/bin/{javac_name}", script + padding, 0o755),
            (f"{prefix}/lib/libjsig.so", padding, 0o644),
        ):
            info = tarfile.TarInfo(name=rel_name)
            info.size = len(payload)
            info.mode = mode
            tf.addfile(info, io.BytesIO(payload))
        sym = tarfile.TarInfo(name=f"{prefix}/lib/server/libjsig.so")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "../libjsig.so"
        tf.addfile(sym)
    return buf.getvalue()


def _build_fake_jdk_zip(major: int = 21) -> bytes:
    buf = io.BytesIO()
    prefix = f"jdk-{major}.0.5+11"
    exe_name = "java.exe" if os.name == "nt" else "java"
    javac_name = "javac.exe" if os.name == "nt" else "javac"
    script = f'#!/bin/sh\necho \'openjdk version "{major}.0.5"\' >&2\nexit 0\n'.encode("utf-8")
    padding = b"# " + os.urandom(2048).hex().encode("ascii") + b"\n"
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{prefix}/release", f'JAVA_VERSION="{major}.0.5"\n')
        zf.writestr(f"{prefix}/bin/{exe_name}", script + padding)
        zf.writestr(f"{prefix}/bin/{javac_name}", script + padding)
    return buf.getvalue()


class _FakeHttpResponse(io.BytesIO):
    def __init__(self, initial_bytes: bytes = b"", *, headers: dict[str, str] | None = None, url: str | None = None):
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


def _make_fake_adoptium_opener(archive_bytes: bytes, *, filename: str = "OpenJDK21U-jdk.tar.gz"):
    calls: list[str] = []

    def opener(req, timeout=60.0):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        calls.append(url)
        if "/v3/assets/latest/" in url:
            meta = [
                {
                    "binary": {
                        "package": {
                            "name": filename,
                            "link": f"https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21/{filename}",
                        }
                    }
                }
            ]
            return _FakeHttpResponse(json.dumps(meta).encode("utf-8"))
        return _FakeHttpResponse(archive_bytes)

    return opener, calls


class _InertSupervisor:
    def check(self):
        return True, "systemd persistent service supervision is available"


class JavaDiscoveryAndInstallerTests(unittest.TestCase):
    def test_requested_major_skips_wrong_jdk_and_same_major_jre(self):
        prior = _write_fake_jdk(self.data_root / "toolchains/jdks/temurin-21", 21)
        jre = _write_fake_jdk(self.home_dir / ".jdks/jre-17", 17, include_javac=False)
        opener, calls = _make_fake_adoptium_opener(_build_fake_jdk_tar_gz(17), filename="OpenJDK17U-jdk.tar.gz")
        env = {"PATH": "", "JAVA_HOME": str(jre)}
        options = dict(feature_version=17, home_dir=self.home_dir, which_fn=lambda _: None,
                       include_system_dirs=False, environ=env, opener=opener,
                       update_os_user_env=False, verify_runner=lambda *args: None)
        result = install_java_runtime(self.data_root, **options)
        self.assertFalse(result.reused_existing)
        self.assertTrue(result.runtime.has_javac)
        self.assertEqual(17, result.runtime.major)
        self.assertEqual({"PATH": "", "JAVA_HOME": str(jre)}, env)
        self.assertTrue((prior / "release").is_file())
        self.assertTrue(install_java_runtime(self.data_root, **options).reused_existing)
        self.assertEqual(2, len(calls))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.data_root = self.base / "modport-data"
        self.home_dir = self.base / "user-home"
        self.data_root.mkdir()
        self.home_dir.mkdir()

    def test_discovery_ranks_jdk21_and_reuses_existing_without_network(self):
        jre17 = _write_fake_jdk(self.base / "ext-jre-17", 17, include_javac=False)
        jdk17 = _write_fake_jdk(self.home_dir / ".jdks" / "temurin-17", 17, include_javac=True)
        jdk21 = _write_fake_jdk(self.data_root / "toolchains" / "jdks" / "temurin-21", 21, include_javac=True)

        env = {"JAVA_HOME": str(jre17), "PATH": ""}
        found = list_java_runtimes(
            self.data_root,
            which_fn=lambda _: None,
            home_dir=self.home_dir,
            include_system_dirs=False,
            environ=env,
        )
        self.assertEqual([item.java_home for item in found], [jdk21.resolve(), jdk17.resolve(), jre17.resolve()])
        self.assertEqual(found[0].source, "modport")
        self.assertEqual(found[1].source, "global")

        def forbidden_opener(*_args, **_kwargs):
            raise AssertionError("network download must not run when Java is already installed")

        reused = install_java_runtime(
            self.data_root,
            scope="modport",
            home_dir=self.home_dir,
            which_fn=lambda _: None,
            include_system_dirs=False,
            environ=env,
            opener=forbidden_opener,
        )
        self.assertTrue(reused.reused_existing)
        self.assertEqual(reused.runtime.java_home, jdk21.resolve())

    def test_install_to_modport_directory_is_isolated_from_user_global_env(self):
        archive = _build_fake_jdk_tar_gz(21)
        opener, calls = _make_fake_adoptium_opener(archive)
        env: dict[str, str] = {"PATH": "/usr/bin:/bin"}

        verify_calls: list[tuple[Path, int]] = []
        result = install_java_runtime(
            self.data_root,
            scope="modport",
            home_dir=self.home_dir,
            which_fn=lambda _: None,
            include_system_dirs=False,
            environ=env,
            opener=opener,
            verify_runner=lambda jh, ver: verify_calls.append((jh, ver)) if os.name == "nt" else None,
        )
        self.assertFalse(result.reused_existing)
        self.assertEqual(result.scope, "modport")
        self.assertEqual(result.runtime.source, "modport")
        self.assertEqual(result.runtime.major, 21)
        self.assertTrue(result.runtime.has_javac)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result.runtime.java_home, (self.data_root / "toolchains" / "jdks" / "temurin-21").resolve())
        self.assertNotIn("JAVA_HOME", env)
        self.assertEqual(env["PATH"], "/usr/bin:/bin")
        self.assertFalse((self.home_dir / ".jdks").exists())
        self.assertFalse((self.home_dir / ".profile").exists())

    def test_install_to_user_global_directory_configures_user_env_without_sudo(self):
        archive = _build_fake_jdk_zip(21)
        opener, calls = _make_fake_adoptium_opener(archive, filename="OpenJDK21U-jdk.zip")
        env: dict[str, str] = {"PATH": "/usr/bin:/bin"}
        existing_profile = self.home_dir / ".profile"
        existing_profile.write_text("# existing user profile\nexport EDITOR=vim\n", encoding="utf-8")

        # Unrelated binary in ~/.local/bin must never be overwritten.
        local_bin = self.home_dir / ".local" / "bin"
        local_bin.mkdir(parents=True)
        custom_keytool = local_bin / "keytool"
        custom_keytool.write_text("custom-tool", encoding="utf-8")

        result = install_java_runtime(
            self.data_root,
            scope="global",
            home_dir=self.home_dir,
            which_fn=lambda _: None,
            include_system_dirs=False,
            environ=env,
            opener=opener,
            update_os_user_env=(os.name != "nt"),
            verify_runner=(lambda _jh, _ver: None) if os.name == "nt" else None,
        )
        self.assertFalse(result.reused_existing)
        self.assertEqual(result.scope, "global")
        self.assertEqual(result.runtime.source, "global")
        self.assertEqual(result.runtime.major, 21)
        self.assertEqual(len(calls), 2)

        expected_home = (self.home_dir / ".jdks" / "temurin-21").resolve()
        self.assertEqual(result.runtime.java_home, expected_home)
        self.assertEqual(Path(env["JAVA_HOME"]).resolve(), expected_home)
        self.assertIn(str(expected_home / "bin"), env["PATH"].split(os.pathsep))

        if os.name != "nt":
            self.assertTrue(result.configured_user_env)
            self.assertTrue((local_bin / "java").is_symlink())
            self.assertEqual((local_bin / "java").resolve(), expected_home / "bin" / "java")
            self.assertEqual(custom_keytool.read_text(encoding="utf-8"), "custom-tool")
            self.assertFalse(custom_keytool.is_symlink())
            profile_text = existing_profile.read_text(encoding="utf-8")
            self.assertIn("export EDITOR=vim", profile_text)
            self.assertIn("# >>> modport-jdk >>>", profile_text)
            self.assertTrue((self.home_dir / ".jdks" / "env.sh").is_file())

    def test_url_and_archive_extraction_safety_guards(self):
        self.assertEqual(resolve_adoptium_platform(sys_platform="win32", machine="AMD64"), ("windows", "x64"))
        self.assertEqual(resolve_adoptium_platform(sys_platform="linux", machine="aarch64"), ("linux", "aarch64"))

        for bad_url in (
            "http://api.adoptium.net/v3/binary",
            "file:///etc/passwd",
            "https://127.0.0.1/jdk.tar.gz",
            "https://localhost/jdk.tar.gz",
            "https://user:secret@api.adoptium.net/jdk.tar.gz",
        ):
            with self.assertRaises(ValueError):
                _validate_https_download_url(bad_url)

        # Zip traversal rejected
        bad_zip = self.base / "bad.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../../escaped.txt", "nope")
        with self.assertRaisesRegex(RuntimeError, "Unsafe parent traversal"):
            _safe_extract_zip(bad_zip, self.base / "zip-out")
        self.assertFalse((self.base / "escaped.txt").exists())

        # Tar escaping symlink rejected
        bad_tar = self.base / "bad.tar.gz"
        with tarfile.open(bad_tar, "w:gz") as tf:
            sym = tarfile.TarInfo(name="jdk-21/bin/evil")
            sym.type = tarfile.SYMTYPE
            sym.linkname = "../../../outside"
            tf.addfile(sym)
        with self.assertRaisesRegex(RuntimeError, "Symlink escapes"):
            _safe_extract_tar_gz(bad_tar, self.base / "tar-out")

    def test_bootstrap_and_source_context_find_managed_and_user_global_jdks(self):
        managed_jdk = _write_fake_jdk(self.data_root / "toolchains" / "jdks" / "temurin-21", 21)
        instance_run_dir = self.data_root / "instances" / "desktop-1234567890abcdef1234567890abcdef"
        instance_run_dir.mkdir(parents=True)

        with patch("modport.build_environment.shutil.which", return_value=None):
            boot = _discover_bootstrap_java_home(instance_run_dir, "9.2.1")
        self.assertEqual(boot, managed_jdk.resolve())

        if os.name != "nt":
            # User-global ~/.local/bin/java outside /usr must return its JAVA_HOME for bwrap /java-home bind.
            global_jdk = _write_fake_jdk(self.home_dir / ".jdks" / "temurin-21", 21)
            local_bin = self.home_dir / ".local" / "bin"
            local_bin.mkdir(parents=True, exist_ok=True)
            java_link = local_bin / "java"
            java_link.symlink_to(global_jdk / "bin" / "java")
            with patch("modport.build_environment.shutil.which", return_value=str(java_link)):
                boot_global = _discover_bootstrap_java_home(instance_run_dir, "9.2.1")
            self.assertEqual(boot_global, global_jdk.resolve())

        # NeoFormRuntime _tools() finds managed JDK inside storage_root/toolchains/jdks when gradle/jdks is cold.
        runtime_jar = (
            self.data_root
            / "cache/gradle/9.2.1/caches/modules-2/files-2.1/net.neoforged/neoform-runtime/2.0.31/hash/neoform-runtime-2.0.31-all.jar"
        )
        runtime_jar.parent.mkdir(parents=True)
        runtime_jar.write_bytes(b"nfrt-jar")
        self.assertEqual(_tools("21", source_storage_root=self.data_root), (runtime_jar, managed_jdk))

    def test_desktop_service_exposes_two_install_options_when_missing_and_reuses_when_installed(self):
        app = DesktopApplication(self.data_root, supervisor=_InertSupervisor())
        try:
            with patch("modport.java_installer.discover_java_runtime", return_value=None):
                with language_scope("zh-CN"):
                    env_zh = app.request("GET", "/api/bootstrap")["environment"]
                with language_scope("en"):
                    env_en = app.request("GET", "/api/bootstrap")["environment"]

            java_zh = next(c for c in env_zh["checks"] if c["id"] == "java")
            java_en = next(c for c in env_en["checks"] if c["id"] == "java")
            self.assertFalse(java_zh["ready"])
            self.assertTrue(java_zh["optional"])
            self.assertEqual(env_zh["ready"], all(c["ready"] for c in env_zh["checks"]
                                                  if c["id"] != "java" and not c.get("optional")))
            self.assertEqual(java_zh["action"], "install_java_modport")
            self.assertEqual(java_zh["action_label"], "安装到 ModPort 目录（推荐）")
            self.assertEqual(java_zh["secondary_action"], "install_java_global")
            self.assertEqual(java_zh["secondary_action_label"], "安装到全局")
            self.assertEqual(java_en["action_label"], "Install to ModPort folder (Recommended)")
            self.assertEqual(java_en["secondary_action_label"], "Install globally")

            archive = _build_fake_jdk_tar_gz(21)
            opener, _ = _make_fake_adoptium_opener(archive)
            real_install = install_java_runtime
            real_discover = discover_java_runtime
            isolated_env: dict[str, str] = {}

            def isolated_install(root, *, scope="modport", which_fn=None, **_kwargs):
                return real_install(
                    root,
                    scope=scope,
                    home_dir=self.home_dir,
                    which_fn=lambda _: None,
                    include_system_dirs=False,
                    environ=isolated_env,
                    opener=opener,
                    verify_runner=(lambda _jh, _ver: None) if os.name == "nt" else None,
                )

            def isolated_discover(root, *, which_fn=None, **_kwargs):
                return real_discover(
                    root,
                    which_fn=lambda _: None,
                    home_dir=self.home_dir,
                    include_system_dirs=False,
                    environ=isolated_env,
                )

            with patch("modport.java_installer.install_java_runtime", side_effect=isolated_install), \
                    patch("modport.java_installer.discover_java_runtime", side_effect=isolated_discover):
                with language_scope("zh-CN"):
                    setup_res = app.request("POST", "/api/setup", {"action": "install_java_modport"})
                self.assertIn("Java 21 已安装到 ModPort 目录", setup_res["message"])
                java_after = next(c for c in setup_res["environment"]["checks"] if c["id"] == "java")
                self.assertTrue(java_after["ready"])
                self.assertNotIn("action", java_after)
                self.assertIn("Java 21 (ModPort)", java_after["detail"])

                # Subsequent install call reuses existing installation without re-downloading.
                with language_scope("en"):
                    reuse_res = app.request("POST", "/api/setup", {"action": "install_java_global"})
                self.assertIn("Detected existing Java installation and reused it", reuse_res["message"])
        finally:
            app.java_installer.shutdown()
            app.remote_monitor.stop()

    def test_zh_locale_prefers_tuna_mirror_and_falls_back_on_failure_or_stall(self):
        self.assertEqual(resolve_mirror_order("auto", locale="zh-CN"), ["tuna", "adoptium"])
        self.assertEqual(resolve_mirror_order("auto", locale="en"), ["adoptium", "tuna"])
        self.assertEqual(resolve_mirror_order("tuna", locale="en"), ["tuna"])
        self.assertEqual(resolve_mirror_order("adoptium", locale="zh-CN"), ["adoptium"])

        archive = _build_fake_jdk_zip(21) if os.name == "nt" else _build_fake_jdk_tar_gz(21)
        ext = ".zip" if os.name == "nt" else ".tar.gz"
        pkg_name = f"OpenJDK21U-jdk_x64_hotspot_21.0.13.1_2{ext}"
        tuna_html = (
            f'<html><body>'
            f'<a href="OpenJDK21U-jdk_x64_hotspot_21.0.9_10{ext}">old</a>'
            f'<a href="OpenJDK21U-debugimage_x64_hotspot_21.0.13.1_2{ext}">debug</a>'
            f'<a href="{pkg_name}">latest</a>'
            f'</body></html>'
        ).encode("utf-8")

        tuna_calls: list[str] = []
        progress_events: list[JavaInstallProgress] = []

        def tuna_opener(req, timeout=20.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            tuna_calls.append(url)
            if "mirrors.tuna.tsinghua.edu.cn/Adoptium/" in url and url.endswith("/"):
                return _FakeHttpResponse(tuna_html, url=url)
            if "mirrors.tuna.tsinghua.edu.cn/Adoptium/" in url:
                return _FakeHttpResponse(
                    archive,
                    headers={"Content-Length": str(len(archive))},
                    url=url,
                )
            raise AssertionError(f"Should not hit Adoptium when TUNA succeeds: {url}")

        res = install_java_runtime(
            self.data_root,
            scope="modport",
            mirror="auto",
            locale="zh-CN",
            home_dir=self.home_dir,
            which_fn=lambda _: None,
            include_system_dirs=False,
            environ={},
            opener=tuna_opener,
            verify_runner=(lambda _jh, _ver: None) if os.name == "nt" else None,
            progress_cb=progress_events.append,
        )
        self.assertEqual(res.mirror_id, "tuna")
        self.assertFalse(res.fallback_used)
        self.assertEqual(len(tuna_calls), 2)
        self.assertTrue(tuna_calls[1].endswith(pkg_name))
        stages_seen = [ev.stage for ev in progress_events]
        for expected_stage in ("checking", "resolving", "downloading", "extracting", "verifying", "configuring"):
            self.assertIn(expected_stage, stages_seen)

        # Now test automatic fallback from stalled/failing TUNA -> Adoptium on a fresh data_root
        fallback_root = self.base / "fallback-data"
        fallback_root.mkdir()
        fb_calls: list[str] = []
        adoptium_opener, _ = _make_fake_adoptium_opener(archive, filename=pkg_name)

        class _SlowResponse:
            def __init__(self, payload: bytes, url: str) -> None:
                self._buf = io.BytesIO(payload)
                self.headers = {"Content-Length": str(len(payload))}
                self._url = url

            def geturl(self) -> str:
                return self._url

            def read(self, _n: int = -1) -> bytes:
                return self._buf.read(64)

            def close(self) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        clock_now = [0.0]

        def fake_clock() -> float:
            clock_now[0] += 10.0
            return clock_now[0]

        def stalling_tuna_then_adoptium(req, timeout=20.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            fb_calls.append(url)
            if "mirrors.tuna.tsinghua.edu.cn/Adoptium/" in url and url.endswith("/"):
                return _FakeHttpResponse(tuna_html, url=url)
            if "mirrors.tuna.tsinghua.edu.cn/Adoptium/" in url:
                return _SlowResponse(archive, url)
            return adoptium_opener(req, timeout=timeout)

        fb_res = install_java_runtime(
            fallback_root,
            scope="modport",
            mirror="auto",
            locale="zh-CN",
            home_dir=self.home_dir,
            which_fn=lambda _: None,
            include_system_dirs=False,
            environ={},
            opener=stalling_tuna_then_adoptium,
            verify_runner=(lambda _jh, _ver: None) if os.name == "nt" else None,
            stall_warning_seconds=1.0,
            stall_fallback_seconds=15.0,
            stall_speed_bps=50_000.0,
            fallback_speed_bps=50_000.0,
            monotonic_fn=fake_clock,
        )
        self.assertEqual(fb_res.mirror_id, "adoptium")
        self.assertTrue(fb_res.fallback_used)
        self.assertTrue(any("mirrors.tuna.tsinghua.edu.cn" in u for u in fb_calls))
        self.assertTrue(any("api.adoptium.net" in u for u in fb_calls))

    def test_cancel_mid_download_and_truncated_archive_cleanup(self):
        cancel_ev = threading.Event()
        archive = _build_fake_jdk_tar_gz(21)

        class _CancelAfterFirstChunk:
            def __init__(self) -> None:
                self.headers = {"Content-Length": str(len(archive) * 10)}
                self._reads = 0

            def geturl(self) -> str:
                return "https://github.com/adoptium/demo.tar.gz"

            def read(self, _n: int = -1) -> bytes:
                self._reads += 1
                if self._reads == 1:
                    cancel_ev.set()
                    return archive[:512]
                return b""

            def close(self) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        adoptium_opener, _ = _make_fake_adoptium_opener(archive)

        def cancelling_opener(req, timeout=20.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/v3/assets/latest/" in url:
                return adoptium_opener(req, timeout=timeout)
            return _CancelAfterFirstChunk()

        with self.assertRaises(JavaInstallCancelled):
            install_java_runtime(
                self.data_root,
                scope="modport",
                mirror="adoptium",
                home_dir=self.home_dir,
                which_fn=lambda _: None,
                include_system_dirs=False,
                environ={},
                opener=cancelling_opener,
                cancel_event=cancel_ev,
            )
        jdks_dir = self.data_root / "toolchains" / "jdks"
        self.assertEqual([p for p in jdks_dir.iterdir() if ".jdk-" in p.name], [])

        # Truncated archive (received < Content-Length) fails before extraction
        def truncated_opener(req, timeout=20.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/v3/assets/latest/" in url:
                return adoptium_opener(req, timeout=timeout)
            return _FakeHttpResponse(archive[:2048], headers={"Content-Length": str(len(archive) + 4096)}, url=url)

        with self.assertRaisesRegex(RuntimeError, "truncated"):
            install_java_runtime(
                self.data_root,
                scope="modport",
                mirror="adoptium",
                home_dir=self.home_dir,
                which_fn=lambda _: None,
                include_system_dirs=False,
                environ={},
                opener=truncated_opener,
            )

    def test_custom_local_jdk_selection_validation_priority_and_desktop_background_api(self):
        # JRE without javac must be rejected
        jre_dir = _write_fake_jdk(self.base / "only-jre", 21, include_javac=False)
        with self.assertRaisesRegex(ValueError, "JRE without javac"):
            configure_local_java_home(self.data_root, jre_dir, verify_runner=lambda _p, m: m)

        # Accepts picking the bin/ subdirectory or single extracted parent folder
        custom_jdk = _write_fake_jdk(self.base / "unpacked-wrapper" / "jdk-21.0.5", 21, include_javac=True)
        bound = configure_local_java_home(
            self.data_root,
            custom_jdk / "bin",
            verify_runner=lambda _p, m: m,
        )
        self.assertEqual(bound.source, "custom")
        self.assertEqual(bound.java_home, custom_jdk.resolve())

        # Custom JDK wins over managed/system JDKs in discover_java_runtime
        _write_fake_jdk(self.data_root / "toolchains" / "jdks" / "temurin-21", 21, include_javac=True)
        found = discover_java_runtime(
            self.data_root,
            which_fn=lambda _: None,
            home_dir=self.home_dir,
            include_system_dirs=False,
            environ={},
        )
        self.assertIsNotNone(found)
        self.assertEqual(found.source, "custom")
        self.assertEqual(found.java_home, custom_jdk.resolve())

        # Clear restores auto-discovery
        self.assertTrue(clear_configured_java_home(self.data_root))
        found_after = discover_java_runtime(
            self.data_root,
            which_fn=lambda _: None,
            home_dir=self.home_dir,
            include_system_dirs=False,
            environ={},
        )
        self.assertIsNotNone(found_after)
        self.assertEqual(found_after.source, "modport")

        # Desktop background controller API: start -> idempotent second start -> cancel -> local-java bind
        bg_root = self.base / "desktop-bg"
        bg_root.mkdir()
        app = DesktopApplication(bg_root, supervisor=_InertSupervisor())
        try:
            started_gate = threading.Event()
            release_gate = threading.Event()

            def blocking_install(
                _root,
                *,
                scope="modport",
                mirror="auto",
                locale="zh-CN",
                progress_cb=None,
                cancel_event=None,
                **_kwargs,
            ):
                if progress_cb is not None:
                    progress_cb(
                        JavaInstallProgress(
                            stage="downloading",
                            mirror_id="tuna",
                            source_host="mirrors.tuna.tsinghua.edu.cn",
                            downloaded_bytes=1024 * 1024,
                            total_bytes=4 * 1024 * 1024,
                            speed_bps=512 * 1024.0,
                            eta_seconds=6.0,
                        )
                    )
                started_gate.set()
                while not release_gate.is_set():
                    if cancel_event is not None and cancel_event.is_set():
                        raise JavaInstallCancelled("cancelled")
                    time.sleep(0.01)
                raise RuntimeError("unreachable")

            with patch("modport.java_installer.install_java_runtime", side_effect=blocking_install), \
                    patch("modport.java_installer.discover_java_runtime", return_value=None):
                with language_scope("zh-CN"):
                    first = app.request("POST", "/api/setup/java/start", {"scope": "modport", "mirror": "auto"})
                    self.assertTrue(first["started"])
                    self.assertTrue(first["java_install"]["active"])
                    self.assertTrue(started_gate.wait(timeout=3.0))

                    # Second start while active is idempotent and does not block
                    second = app.request("POST", "/api/setup/java/start", {"scope": "modport", "mirror": "auto"})
                    self.assertFalse(second["started"])
                    self.assertEqual(second["java_install"]["stage"], "downloading")
                    self.assertEqual(second["java_install"]["percent"], 25.0)
                    self.assertEqual(second["java_install"]["mirror_id"], "tuna")

                    # Cancel stops the background job cleanly
                    app.request("POST", "/api/setup/java/cancel", {})
                    deadline = time.monotonic() + 3.0
                    st = app.request("GET", "/api/setup/java")
                    while st["active"] and time.monotonic() < deadline:
                        time.sleep(0.02)
                        st = app.request("GET", "/api/setup/java")
                    self.assertFalse(st["active"])
                    self.assertEqual(st["state"], "cancelled")

            # Host-only /api/local-java binds wrapped JDK directory and clears stale status
            with language_scope("zh-CN"):
                with patch("modport.java_installer._probe_java_executable_version", return_value=21):
                    local_res = app.request("POST", "/api/local-java", {"path": str(self.base / "unpacked-wrapper")})
                self.assertFalse(local_res["cancelled"])
                self.assertEqual(local_res["major"], 21)
                self.assertIn("自定义", local_res["detail"])
                self.assertEqual(app.request("GET", "/api/setup/java")["state"], "idle")

                cleared = app.request("POST", "/api/setup/java/clear-custom", {})
                self.assertIn("已清除自定义 JDK 配置", cleared["message"])
        finally:
            app.java_installer.shutdown()
            app.remote_monitor.stop()

    def test_windows_short_jdks_dir_and_custom_instances_marker_discovery(self):
        from modport.java_installer import managed_jdks_dir

        with patch("modport.java_installer.sys.platform", "win32"):
            self.assertEqual(managed_jdks_dir(self.data_root), self.data_root / "jdks")
        managed_jdk = _write_fake_jdk(self.data_root / "jdks" / "temurin-21", 21)
        custom_instances = self.base / "short-instances"
        custom_run = custom_instances / "desktop-abcdef0123456789abcdef0123456789"
        custom_run.mkdir(parents=True)
        (custom_run / "desktop-instance.json").write_text(
            json.dumps({"id": custom_run.name, "application_root": str(self.data_root)}),
            encoding="utf-8",
        )
        found = discover_java_runtime(
            custom_run,
            which_fn=lambda _: None,
            home_dir=self.home_dir,
            include_system_dirs=False,
            environ={},
        )
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found.java_home, managed_jdk.resolve())
        self.assertEqual(found.source, "modport")


if __name__ == "__main__":
    unittest.main()
