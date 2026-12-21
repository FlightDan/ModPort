"""Unit and headless Textual Pilot tests for ModPort TUI, session model overrides, TSV billing, nano bridge, and Linux installer."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from typing import Any
import unittest
from unittest.mock import MagicMock, patch

from textual.widgets import Input, OptionList, TabbedContent

from modport.desktop_service import DesktopApplication
from modport.desktop_supervisor import _dispatch_chat
from modport.tui.app import ModPortTuiApp
from modport.tui.backend import TuiBackend
from modport.tui.cli import main as tui_cli_main
from modport.tui.modals import InstanceListModal, LaunchpadModal, WikiDistillModal
from modport.tui.paths import load_ui_language, resolve_shared_data_root, save_ui_language
from modport.tui.settings_screen import CycleSelectorRow, ModelDropdownModal, ModelItemRow, SettingsScreen
from modport.tui.supervisor_screen import SupervisorScreen
from modport.tui.terminal_io import (
    copy_osc52,
    edit_text_in_external_editor,
    format_billing_tsv,
    parse_billing_tsv,
)


class _InertOperations:
    def submit(self, request: Any, *, run_dir: Path, run_id: str, model_policy: Any) -> Any:
        from modport.contracts import FORMAT_VERSION
        from modport.sdk_compat import SDK_VERSION
        from modport.workflow import WORKFLOW_VERSION

        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        header = {
            "format_version": FORMAT_VERSION,
            "run_id": run_id,
            "run_dir": str(run_dir.resolve()),
            "started_at": 1700000000.0,
            "sdk_identity": {"source_version": SDK_VERSION},
            "definition": {"workflow_version": WORKFLOW_VERSION},
            "request": request.to_dict(),
            "model_policy": model_policy,
        }
        (run_dir / "run.json").write_text(json.dumps(header), encoding="utf-8")

        class _FakeRun:
            snapshot = {
                "run_id": run_id,
                "state": "running",
                "generation": 1,
                "revision": 1,
                "tasks": {},
                "waits": {},
                "application_state": {"acceptance_status": "unverified"},
            }

        return _FakeRun()

    def cancel(self, run_dir: Path, run_id: str) -> Any:
        class _Cancelled:
            snapshot = {
                "run_id": run_id,
                "state": "cancelled",
                "generation": 1,
                "revision": 2,
                "tasks": {},
                "waits": {},
                "application_state": {"acceptance_status": "unverified"},
            }

        return _Cancelled()


class _InertSupervisor:
    def check(self) -> tuple[bool, str]:
        return True, "systemd persistent service supervision is available"

    def launch(self, instance_id: str, *, environment: dict[str, str]) -> None:
        del instance_id, environment

    def suppress_watchdog(self, instance_id: str, *, reason: str) -> None:
        del instance_id, reason


def _seed_configured_backend(data_root: Path, *, language: str = "zh-CN") -> TuiBackend:
    app_obj = DesktopApplication(
        data_root,
        operations=_InertOperations(),
        supervisor=_InertSupervisor(),
    )
    backend = TuiBackend(data_root, language=language, application=app_obj, auto_reconcile=False)
    backend.save_model_settings(
        {
            "providers": [
                {
                    "id": "openai",
                    "name": "OpenAI",
                    "api_type": "openai-compatible",
                    "base_url": "https://api.openai.com/v1",
                    "api_key": "sk-test-key-1234567890",
                    "models": [
                        {
                            "id": "gpt-5.4",
                            "context_window": 272_000,
                            "max_output_tokens": 32_000,
                            "reasoning_efforts": ["none", "low", "medium", "high", "xhigh"],
                        },
                        {
                            "id": "gpt-5.4-mini",
                            "context_window": 100_000,
                            "max_output_tokens": 16_000,
                            "reasoning_efforts": ["none", "low", "medium"],
                        },
                    ],
                }
            ],
            "model_config": {
                "default": {"model": "openai/gpt-5.4-mini", "reasoning_effort": "medium"},
                "roles": {
                    "planner": {"model": "openai/gpt-5.4", "reasoning_effort": "high"},
                    "coder": {"model": "openai/gpt-5.4-mini", "reasoning_effort": "medium"},
                },
                "stages": {},
            },
            "unlimited_budget": False,
        }
    )
    return backend


def _seed_fake_instance(backend: TuiBackend, project_name: str = "scaling-health") -> str:
    slug = project_name.strip().lower().replace(" ", "-")
    with patch.object(backend.application, "environment", return_value={"ready": True, "checks": []}):
        created = backend.create_run(
            {
                "project_name": project_name.strip(),
                "source_repository": f"https://github.com/example/{slug}",
                "source_minecraft": "1.20.1",
                "target_minecraft": "26.1.2",
                "max_seconds": 14400,
                "max_tokens": 5_000_000,
                "async_submit": False,
            }
        )
    return str(created["id"])


class TuiCoreAndBackendTests(unittest.TestCase):
    def test_shared_data_root_and_language_store_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "shared-data"
            with patch.dict(os.environ, {"MODPORT_DESKTOP_DATA_ROOT": str(root)}, clear=False):
                self.assertEqual(resolve_shared_data_root(), root)
            saved = save_ui_language(root, "zh_CN.UTF-8")
            self.assertEqual(saved, "zh-CN")
            self.assertEqual(load_ui_language(root), "zh-CN")
            save_ui_language(root, "en_US")
            self.assertEqual(load_ui_language(root), "en")

    def test_session_chat_model_override_does_not_mutate_global_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / "data"
            backend = _seed_configured_backend(data_root)
            try:
                inst_id = _seed_fake_instance(backend, "demo-mod")
                with patch.object(backend.application, "_spawn_ondemand_chat"):
                    resp = backend.send_chat(
                        inst_id,
                        "Check entity renderer mixin",
                        thread_id="thread-custom1",
                        model_override={"model": "openai/gpt-5.4-mini", "reasoning_effort": "low"},
                    )
                self.assertEqual(resp["thread_id"], "thread-custom1")
                self.assertEqual(
                    resp["model_override"],
                    {"model": "openai/gpt-5.4-mini", "reasoning_effort": "low"},
                )

                queued = backend.application.state.queued_message(inst_id, message_id=resp["id"])
                self.assertIsNotNone(queued)
                fake_agent_app = MagicMock()
                fake_agent_app.ask.return_value = MagicMock(output_text="Checked with mini model.")
                header = json.loads((backend.application.state.run_dir(inst_id) / "run.json").read_text(encoding="utf-8"))
                ok = _dispatch_chat(
                    backend.application.state,
                    fake_agent_app,
                    queued,
                    header,
                    {"state": "running", "tasks": {}},
                    {},
                    instance_id=inst_id,
                )
                self.assertTrue(ok)
                sent_payload = fake_agent_app.ask.call_args.args[1]
                self.assertEqual(
                    sent_payload["chat_model_override"],
                    {"model": "openai/gpt-5.4-mini", "reasoning": "low"},
                )
                # Global supervisor setting remains untouched (still inherits planner gpt-5.4)
                global_cfg = backend.get_model_settings()["model_config"]
                self.assertNotIn("supervisor", global_cfg.get("roles", {}))
            finally:
                backend.close()

    def test_billing_tsv_roundtrip_and_external_editor_bridge(self) -> None:
        providers = [
            {
                "id": "openai",
                "models": [
                    {"id": "gpt-5.4"},
                    {"id": "very-long-organization-custom-reasoning-model-v2"},
                ],
            }
        ]
        initial_billing = {
            "currency": "USD",
            "soft_alert_usd": 15.0,
            "default_max_hours": 4.0,
            "default_max_tokens": 5_000_000,
            "prices": {
                "openai/gpt-5.4": {
                    "input": 2.5,
                    "cache_read": 0.25,
                    "cache_write": 2.5,
                    "output": 15.0,
                    "tiers": [
                        {
                            "min_context_tokens": 272_000,
                            "input": 5.0,
                            "cache_read": 0.5,
                            "cache_write": 5.0,
                            "output": 22.5,
                        }
                    ],
                    "off_peak": {
                        "windows": [{"start_utc": "14:00", "end_utc": "00:00", "weekdays": [1, 2, 3, 4, 5, 6, 7]}],
                        "input": 1.25,
                        "cache_read": 0.125,
                        "cache_write": 1.25,
                        "output": 7.5,
                    },
                }
            },
        }
        tsv = format_billing_tsv(providers, initial_billing)
        # Short model names get at least double-tab padding
        self.assertIn("openai/gpt-5.4\t\t", tsv)
        parsed = parse_billing_tsv(tsv, initial_billing)
        self.assertEqual(parsed["currency"], "USD")
        self.assertEqual(parsed["prices"]["openai/gpt-5.4"]["tiers"][0]["min_context_tokens"], 272_000)
        self.assertEqual(parsed["prices"]["openai/gpt-5.4"]["off_peak"]["output"], 7.5)

        with tempfile.TemporaryDirectory() as tmp:
            editor_script = Path(tmp) / "fake_nano.py"
            editor_script.write_text(
                "import pathlib, sys\n"
                "p = pathlib.Path(sys.argv[1])\n"
                "txt = p.read_text(encoding='utf-8').replace('@meta currency\\t\\tUSD', '@meta currency\\t\\tCNY')\n"
                "p.write_text(txt, encoding='utf-8')\n",
                encoding="utf-8",
            )
            changed, edited = edit_text_in_external_editor(
                None,
                tsv,
                suffix=".tsv",
                editor_cmd=[sys.executable, str(editor_script)],
            )
            self.assertTrue(changed)
            reparsed = parse_billing_tsv(edited, initial_billing)
            self.assertEqual(reparsed["currency"], "CNY")

    def test_osc52_clipboard_sequence(self) -> None:
        import io

        buf = io.StringIO()
        with patch.dict(os.environ, {"TMUX": ""}, clear=False):
            self.assertTrue(copy_osc52("/tmp/demo.jar", stream=buf))
        self.assertTrue(buf.getvalue().startswith("\x1b]52;c;"))

    def test_cli_help_exposes_only_tui_and_preserves_internal_wiki_forwarding(self) -> None:
        import io
        from contextlib import redirect_stdout

        out = io.StringIO()
        with redirect_stdout(out):
            code = tui_cli_main(["--help"])
        self.assertEqual(code, 0)
        help_text = out.getvalue()
        self.assertIn("--data-root", help_text)
        self.assertNotIn("reopen", help_text)
        self.assertNotIn("watchdog-reevaluate", help_text)

        with patch("modport.cli.main", return_value=0) as legacy_main:
            rc = tui_cli_main(["wiki", "drafts"])
        self.assertEqual(rc, 0)
        legacy_main.assert_called_once_with(["wiki", "drafts"])

    def test_desktop_bundle_tui_launcher_and_linux_install_script(self) -> None:
        scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
        sys.path.insert(0, str(scripts_dir))
        try:
            import build_desktop
        finally:
            sys.path.remove(str(scripts_dir))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            linux_bundle = root / "ModPort-linux-x64"
            (linux_bundle / "python" / "bin").mkdir(parents=True)
            (linux_bundle / "python" / "bin" / "python3").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (linux_bundle / "python" / "bin" / "python3").chmod(0o755)
            build_desktop._install_tui_launcher("linux", linux_bundle)
            self.assertTrue((linux_bundle / "modport-tui").is_file())
            self.assertTrue(os.access(linux_bundle / "modport-tui", os.X_OK))

            win_bundle = root / "ModPort-windows-x64"
            win_bundle.mkdir()
            build_desktop._install_tui_launcher("windows", win_bundle)
            self.assertTrue((win_bundle / "modport-tui.cmd").is_file())

            if sys.platform.startswith("linux"):
                archive = root / "ModPort-linux-x64.tar.gz"
                with tarfile.open(archive, "w:gz") as tf:
                    tf.add(linux_bundle, arcname="ModPort-linux-x64")
                prefix = root / "local-prefix"
                installer = scripts_dir / "install_linux.sh"
                res = subprocess.run(
                    ["bash", str(installer), "--archive", str(archive), "--prefix", str(prefix)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertIn("ModPort TUI installed", res.stdout)
                self.assertTrue((prefix / "bin" / "modport").is_file())
                self.assertTrue((prefix / "bin" / "modport-tui").is_file())
                launch_ok = subprocess.run([str(prefix / "bin" / "modport")], capture_output=True, text=True, check=False)
                self.assertEqual(0, launch_ok.returncode)

                corrupted = root / "truncated.tar.gz"
                corrupted.write_bytes(archive.read_bytes()[:16])
                bad_upgrade = subprocess.run(
                    ["bash", str(installer), "--archive", str(corrupted), "--prefix", str(prefix)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(0, bad_upgrade.returncode)
                still_ok = subprocess.run([str(prefix / "bin" / "modport")], capture_output=True, text=True, check=False)
                self.assertEqual(0, still_ok.returncode)
                self.assertEqual([], list((prefix / "share").glob(".modport-tui-*")))

                empty_bundle = root / "EmptyBundle"
                empty_bundle.mkdir()
                (empty_bundle / "README.txt").write_text("not a bundle\n", encoding="utf-8")
                invalid_archive = root / "invalid.tar.gz"
                with tarfile.open(invalid_archive, "w:gz") as tf:
                    tf.add(empty_bundle, arcname="ModPort-linux-x64")
                invalid_upgrade = subprocess.run(
                    ["bash", str(installer), "--archive", str(invalid_archive), "--prefix", str(prefix)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(0, invalid_upgrade.returncode)
                still_ok2 = subprocess.run([str(prefix / "bin" / "modport")], capture_output=True, text=True, check=False)
                self.assertEqual(0, still_ok2.returncode)
                self.assertEqual([], list((prefix / "share").glob(".modport-tui-*")))

                # Read-only subdirectories inside installed bundle are cleaned up on valid upgrade and uninstall
                ro_installed = prefix / "share" / "modport-tui" / "frozen_meta"
                ro_installed.mkdir(parents=True, exist_ok=True)
                (ro_installed / "manifest.json").write_text("{}", encoding="utf-8")
                (ro_installed / "manifest.json").chmod(0o444)
                ro_installed.chmod(0o555)
                subprocess.run(
                    ["bash", str(installer), "--archive", str(archive), "--prefix", str(prefix)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual([], list((prefix / "share").glob(".modport-tui-*")))
                ro_installed2 = prefix / "share" / "modport-tui" / "frozen_meta"
                ro_installed2.mkdir(parents=True, exist_ok=True)
                (ro_installed2 / "manifest.json").write_text("{}", encoding="utf-8")
                (ro_installed2 / "manifest.json").chmod(0o444)
                ro_installed2.chmod(0o555)

                subprocess.run(
                    ["bash", str(installer), "--uninstall", "--prefix", str(prefix)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertFalse((prefix / "bin" / "modport-tui").exists())
                self.assertFalse((prefix / "share" / "modport-tui").exists())


class TuiPilotInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_unconfigured_startup_pushes_onboarding_probe_dropdown_and_role_inheritance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / "fresh-root"
            backend = TuiBackend(data_root, language="zh-CN", auto_reconcile=False)
            self.addCleanup(backend.close)
            self.assertTrue(backend.needs_onboarding())

            app = ModPortTuiApp(backend)
            async with app.run_test(size=(120, 38)) as pilot:
                await pilot.pause()
                self.assertIsInstance(app.screen, SettingsScreen)
                settings_scr = app.screen
                assert isinstance(settings_scr, SettingsScreen)

                # Fill API key and mock probing /models
                pid = str(settings_scr.current_provider["id"])
                key_inp = settings_scr.query_one("#inp-api-key", Input)
                key_inp.value = "sk-onboard-key-123456"
                with patch.object(
                    backend,
                    "probe_provider",
                    return_value={
                        "ok": True,
                        "status": 200,
                        "latency_ms": 42,
                        "models": ["gpt-5.4", "gpt-5.4-mini", "o4-mini"],
                        "detail": "OK",
                    },
                ):
                    settings_scr._run_probe()
                    await app.workers.wait_for_complete()
                    await pilot.pause()

                self.assertEqual(settings_scr.probed_models[pid], ["gpt-5.4", "gpt-5.4-mini", "o4-mini"])

                # Focus first ModelItemRow, cycle right with arrow key, and open dropdown with Enter
                model_row = settings_scr.query_one(ModelItemRow)
                model_row.focus()
                initial_model_id = model_row.spec["id"]
                await pilot.press("right")
                self.assertNotEqual(model_row.spec["id"], initial_model_id)

                await pilot.press("enter")
                await pilot.pause()
                self.assertIsInstance(app.screen, ModelDropdownModal)
                await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                self.assertIsInstance(app.screen, SettingsScreen)

                # Verify subagent role row defaults to following coder (`__inherit_coder__`)
                sub_row = settings_scr.query_one("#role-onb-subagent", CycleSelectorRow)
                self.assertEqual(sub_row.current_value, "__inherit_coder__")

                # Save onboarding settings -> returns to Main Monitor
                settings_scr.action_save_all()
                await pilot.pause()
                self.assertFalse(isinstance(app.screen, SettingsScreen))
                self.assertFalse(backend.needs_onboarding())

    async def test_main_monitor_quick_chat_enter_tab_instance_list_and_launchpad_tabs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / "configured-root"
            backend = _seed_configured_backend(data_root)
            self.addCleanup(backend.close)
            run_a = _seed_fake_instance(backend, "alpha-mod")
            run_b = _seed_fake_instance(backend, "beta-mod")

            app = ModPortTuiApp(backend, initial_run_id=run_a)
            async with app.run_test(size=(120, 38)) as pilot:
                await pilot.pause()
                self.assertEqual(app.active_run_id, run_a)
                self.assertFalse(app.quick_chat_open)

                # Press Enter on Main Monitor -> expands bottom Quick Chat Dock and focuses input
                await pilot.press("enter")
                await pilot.pause()
                self.assertTrue(app.quick_chat_open)
                quick_inp = app.query_one("#quick-chat-input", Input)
                self.assertIs(app.focused, quick_inp)

                # Press Tab while focused in Quick Chat -> collapses dock and restores stage-list focus
                await pilot.press("tab")
                await pilot.pause()
                self.assertFalse(app.quick_chat_open)
                self.assertIs(app.focused, app.query_one("#stage-list", OptionList))

                # Press L -> opens InstanceListModal with focus inside list; select second run
                await pilot.press("l")
                await pilot.pause()
                self.assertIsInstance(app.screen, InstanceListModal)
                await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                self.assertIn(app.active_run_id, {run_a, run_b})

                # Press N -> opens LaunchpadModal; Tab toggles Remote <-> Local Repo
                await pilot.press("n")
                await pilot.pause()
                self.assertIsInstance(app.screen, LaunchpadModal)
                lp = app.screen
                assert isinstance(lp, LaunchpadModal)
                tabs = lp.query_one("#lp-source-tabs", TabbedContent)
                self.assertEqual(tabs.active, "lp-tab-remote")
                await pilot.press("tab")
                await pilot.pause()
                self.assertEqual(tabs.active, "lp-tab-local")
                await pilot.press("tab")
                await pilot.pause()
                self.assertEqual(tabs.active, "lp-tab-remote")
                await pilot.press("escape")
                await pilot.pause()

    async def test_fullscreen_supervisor_slash_commands_wiki_nano_and_ctrl_c_chords(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / "sup-root"
            backend = _seed_configured_backend(data_root)
            self.addCleanup(backend.close)
            run_id = _seed_fake_instance(backend, "twilight-port")

            app = ModPortTuiApp(backend, initial_run_id=run_id)
            async with app.run_test(size=(120, 38)) as pilot:
                await pilot.pause()

                # Press `s` -> enters Fullscreen Supervisor Chat
                await pilot.press("s")
                await pilot.pause()
                self.assertIsInstance(app.screen, SupervisorScreen)
                sup = app.screen
                assert isinstance(sup, SupervisorScreen)

                # Slash command `/new` creates a new conversation thread
                sup_inp = sup.query_one("#sup-input", Input)
                sup_inp.value = "/new"
                await pilot.press("enter")
                await pilot.pause()
                self.assertNotEqual(sup.session.active_thread_id, "default")

                # Slash command `/model` sets temporary thread model override
                sup_inp.value = "/model openai/gpt-5.4-mini low"
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(
                    sup.session.current_model_override,
                    {"model": "openai/gpt-5.4-mini", "reasoning_effort": "low"},
                )

                # Slash command `/wiki` opens WikiDistillModal
                with patch.object(
                    backend,
                    "start_wiki_distill",
                    return_value={
                        "session_id": "ws-1",
                        "instance_id": run_id,
                        "state": "succeeded",
                        "draft_id": "draft-1",
                        "codemod_count": 2,
                        "entry_count": 1,
                        "json_content": '{"codemod_rules": [], "entries": []}',
                        "events": [{"seq": 1, "ts": "now", "phase": "done", "message": "Extracted 2 rules"}],
                    },
                ):
                    sup_inp.value = "/wiki"
                    await pilot.press("enter")
                    await pilot.pause(0.1)
                    self.assertIsInstance(app.screen, WikiDistillModal)
                    await pilot.press("escape")
                    await pilot.pause()

                # Ctrl+C once arms prompt; Ctrl+C twice returns to Main Monitor
                await pilot.press("ctrl+c")
                await pilot.pause()
                self.assertIsInstance(app.screen, SupervisorScreen)
                await pilot.press("ctrl+c")
                await pilot.pause()
                self.assertNotIsInstance(app.screen, SupervisorScreen)

                # Main Monitor: Ctrl+C -> Ctrl+Q stops active migration without exiting TUI
                with patch.object(backend, "cancel_run", return_value={"status": "cancelled"}) as cancel_mock:
                    await pilot.press("ctrl+c")
                    await pilot.press("ctrl+q")
                    await pilot.pause(0.1)
                    cancel_mock.assert_called_once_with(run_id)
                    self.assertTrue(app.is_running)

                # Main Monitor: Ctrl+C -> Ctrl+C exits TUI WITHOUT stopping background migration
                with patch.object(backend, "cancel_run") as cancel_mock2:
                    await pilot.press("ctrl+c")
                    await pilot.press("ctrl+c")
                    await pilot.pause()
                    cancel_mock2.assert_not_called()
            self.assertEqual(app.return_value, 0)
