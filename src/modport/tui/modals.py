"""Modal workflows for ModPort TUI: Instance switcher (L), Launchpad (N), Rework (r), Session /model, Artifact viewer, and Wiki distill (/wiki)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import events, on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Checkbox,
    Input,
    Label as _TextualLabel,
    OptionList,
    Static as _TextualStatic,
    TabbedContent,
    TabPane,
)
from textual.widgets.option_list import Option


class Label(_TextualLabel):
    def __init__(self, renderable: Any = "", **kwargs: Any) -> None:
        kwargs.setdefault("markup", False)
        super().__init__(renderable, **kwargs)


class Static(_TextualStatic):
    def __init__(self, content: Any = "", **kwargs: Any) -> None:
        kwargs.setdefault("markup", False)
        super().__init__(content, **kwargs)

from .backend import TuiBackend, build_model_catalog
from .i18n import tr
from .settings_screen import ActionRow, CycleSelectorRow
from .terminal_io import edit_text_in_external_editor

PROBE_VERIFIED_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("26.1.2", "26.1.2", "26.1.2.130"),
    ("26.1", "26.1", "26.1.0.19-beta"),
    ("26.1.1", "26.1.1", "26.1.1.15-beta"),
    ("26.3", "26.3", "26.3.0.119"),
    ("26.4", "26.4", "26.4.0.19-beta"),
)

START_STAGES: tuple[tuple[str, str, str], ...] = (
    ("preparation", "1. 准备与研究 (preparation)", "1. Preparation & Research"),
    ("planning", "2. 迁移规划 (planning)", "2. Migration Planning"),
    ("coding", "3. 并行编码 (coding)", "3. Parallel Coding"),
    ("verification", "4. 硬门禁验证 (verification)", "4. Hard Gate Verification"),
)


def _status_badge(status: str) -> str:
    st = status.lower()
    if st in {"running", "preparing", "preparing_workspace", "submitting", "launching"}:
        return "● RUN"
    if st == "succeeded":
        return "✓ OK "
    if st in {"failed", "interrupted", "execution_interrupted"}:
        return "! ERR"
    if st in {"cancelled", "abandoned"}:
        return "○ OFF"
    return f"· {st[:3].upper()}"


class InstanceListModal(ModalScreen[str | None]):
    """`L` key modal: focus starts inside run list; Up/Down + Enter switches active instance; N opens Launchpad."""

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("l", "close", "Close", show=False),
        Binding("n", "new_run", "New", show=False),
    ]

    DEFAULT_CSS = """
    InstanceListModal {
        align: center middle;
    }
    #inst-dialog {
        width: 88;
        max-width: 95%;
        height: 24;
        max-height: 85%;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    #inst-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    #inst-list {
        height: 1fr;
    }
    """

    def __init__(
        self,
        runs: Sequence[Mapping[str, Any]],
        *,
        active_run_id: str | None,
        language: str = "zh-CN",
    ) -> None:
        super().__init__()
        self._runs = list(runs)
        self._active_run_id = active_run_id
        self._language = language
        self._ids: list[str] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="inst-dialog"):
            yield Label(tr("instances.title", self._language), id="inst-title")
            yield OptionList(id="inst-list")

    def on_mount(self) -> None:
        olist = self.query_one("#inst-list", OptionList)
        highlight_idx = 0
        zh = self._language.startswith("zh")
        for idx, run in enumerate(self._runs):
            rid = str(run.get("id") or "")
            self._ids.append(rid)
            if rid == self._active_run_id:
                highlight_idx = idx
            badge = _status_badge(str(run.get("status") or "unknown"))
            name = str(run.get("project_name") or rid)
            src = f"{run.get('source_loader') or 'forge'} {run.get('source_minecraft') or '?'}"
            tgt = f"{run.get('target_loader') or 'neoforge'} {run.get('target_minecraft') or '?'}"
            msgs = int(run.get("message_count") or 0)
            cur_tag = " ◀ 当前" if (rid == self._active_run_id and zh) else (" ◀ active" if rid == self._active_run_id else "")
            olist.add_option(Option(Text(f"{badge}  {name:<24}  ({src} → {tgt})  [💬{msgs}]{cur_tag}"), id=f"run-{idx}"))
        new_label = "+ [N] 新建迁移实例…" if zh else "+ [N] Create new migration…"
        olist.add_option(Option(Text(new_label), id="run-create-new"))
        self._ids.append("__new__")
        olist.highlighted = highlight_idx if self._runs else 0
        olist.focus()

    def on_key(self, event: events.Key) -> None:
        olist = self.query_one("#inst-list", OptionList)
        if event.key == "j":
            event.prevent_default()
            olist.action_cursor_down()
        elif event.key == "k":
            event.prevent_default()
            olist.action_cursor_up()

    @on(OptionList.OptionSelected, "#inst-list")
    def _on_selected(self, event: OptionList.OptionSelected) -> None:
        idx = event.option_index
        if 0 <= idx < len(self._ids):
            self.dismiss(self._ids[idx])

    def action_new_run(self) -> None:
        self.dismiss("__new__")

    def action_close(self) -> None:
        self.dismiss(None)


class LaunchpadModal(ModalScreen[str | None]):
    """`N` key New Migration modal: Tab toggles Remote (GitHub/Gitee) vs Local Repo, aligned with Desktop GUI."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    DEFAULT_CSS = """
    LaunchpadModal {
        align: center middle;
    }
    #lp-dialog {
        width: 96;
        max-width: 96%;
        height: 36;
        max-height: 94%;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    #lp-title {
        text-style: bold;
        color: $accent;
    }
    #lp-scroll {
        height: 1fr;
    }
    .lp-row {
        height: 3;
        align: left middle;
    }
    .lp-label {
        width: 24;
        padding-top: 1;
        color: $text-muted;
    }
    .lp-input {
        width: 1fr;
    }
    #lp-footer {
        height: 3;
        align: left middle;
        border-top: solid $primary 35%;
    }
    #lp-status {
        width: 1fr;
        color: $warning;
    }
    """

    def __init__(self, backend: TuiBackend, bootstrap: Mapping[str, Any] | None = None) -> None:
        super().__init__()
        self.backend = backend
        self.language = backend.language
        self.bootstrap = dict(bootstrap) if bootstrap else backend.get_bootstrap()
        defaults = self.bootstrap.get("defaults") or {}
        self.source_mode: str = "remote"
        self.local_source_token: str | None = None
        self.local_git_can_branch: bool = True
        self.unlimited_budget: bool = bool(defaults.get("unlimited_budget", False))
        self.default_hours: float = round(float(defaults.get("max_seconds") or 14400) / 3600.0, 1)
        self.default_tokens: int = int(defaults.get("max_tokens") or 5_000_000)

    def compose(self) -> ComposeResult:
        zh = self.language.startswith("zh")
        target_opts = [
            *(
                (tid, f"Minecraft {mc} · NeoForge {lv} ({'已验证预设' if zh else 'Verified'})")
                for tid, mc, lv in PROBE_VERIFIED_TARGETS
            ),
            ("custom", "自定义目标版本 (Custom)" if zh else "Custom Target Version"),
        ]
        loader_opts = [("forge", "Forge"), ("neoforge", "NeoForge"), ("fabric", "Fabric")]
        ws_mode_opts = [
            ("git_worktree", "新建 Git 分支工作区 (推荐，保留原目录不动)" if zh else "New Git Worktree Branch (Recommended)"),
            ("copy", "复制为独立工作区 (不改动原目录)" if zh else "Copy to Isolated Workspace"),
            ("direct", "直接在原目录修改 (需下方确认)" if zh else "Modify Original Directory In-Place"),
        ]
        stage_opts = [(sid, l_zh if zh else l_en) for sid, l_zh, l_en in START_STAGES]
        scope_opts = [
            ("full", "完整硬门禁 (编译打包 + 清单对齐 + 双端探针)" if zh else "Full Hard Gates (Build + Manifest + Probes)"),
            ("compile_package", "仅编译与打包 (Compile & Package Only)" if zh else "Compile & Package Only"),
        ]

        with Vertical(id="lp-dialog"):
            yield Label(tr("launchpad.title", self.language), id="lp-title")
            with VerticalScroll(id="lp-scroll"):
                with TabbedContent(initial="lp-tab-remote", id="lp-source-tabs"):
                    with TabPane(tr("launchpad.tab_remote", self.language), id="lp-tab-remote"):
                        with Horizontal(classes="lp-row"):
                            yield Label("仓库地址 (URL)" if zh else "Repository URL", classes="lp-label")
                            yield Input(
                                placeholder="https://github.com/owner/mod-repo (或 Gitee)",
                                id="lp-repo-url",
                                classes="lp-input",
                            )
                        with Horizontal(classes="lp-row"):
                            yield Label("分支 / 标签 (可选)" if zh else "Branch / Tag", classes="lp-label")
                            yield Input(
                                placeholder="留空自动读取默认分支" if zh else "Blank for default branch",
                                id="lp-repo-rev",
                                classes="lp-input",
                            )
                        yield ActionRow(
                            "↻ 自动读取仓库版本与加载器信息" if zh else "↻ Detect Versions from Repository",
                            action_id="lp-act-detect-remote",
                        )

                    with TabPane(tr("launchpad.tab_local", self.language), id="lp-tab-local"):
                        with Horizontal(classes="lp-row"):
                            yield Label("本地源码目录" if zh else "Local Source Path", classes="lp-label")
                            yield Input(
                                placeholder="/path/to/your-mod (支持 ~ 展开，回车自动检测)" if zh else "/path/to/mod (press Enter to inspect)",
                                id="lp-local-path",
                                classes="lp-input",
                            )
                        yield ActionRow(
                            "↻ 检测本地目录与 Git 状态" if zh else "↻ Inspect Local Directory & Git Status",
                            action_id="lp-act-detect-local",
                        )
                        yield CycleSelectorRow(
                            "工作区隔离模式" if zh else "Workspace Mode",
                            ws_mode_opts,
                            value="git_worktree",
                            row_id="lp-ws-mode",
                        )
                        with Horizontal(classes="lp-row"):
                            yield Label("新分支名 (Worktree)" if zh else "New Branch Name", classes="lp-label")
                            yield Input(
                                value="modport/neoforge-26.1.2",
                                id="lp-branch-name",
                                classes="lp-input",
                            )
                        yield Checkbox(
                            "我确认允许直接在所选原目录内修改代码（失败不自动重置）"
                            if zh
                            else "I confirm modifying the selected directory directly in-place",
                            value=False,
                            id="lp-direct-confirm",
                        )

                with Horizontal(classes="lp-row"):
                    yield Label("项目名称 (Name)" if zh else "Project Name", classes="lp-label")
                    yield Input(placeholder="my-mod", id="lp-project-name", classes="lp-input")

                yield CycleSelectorRow(
                    "源加载器 (Source)" if zh else "Source Loader",
                    loader_opts,
                    value="forge",
                    row_id="lp-source-loader",
                )
                with Horizontal(classes="lp-row"):
                    yield Label("源 MC 版本 / 加载器版本" if zh else "Source MC / Loader Ver", classes="lp-label")
                    yield Input(placeholder="1.20.1", id="lp-source-mc", classes="lp-input")
                    yield Input(placeholder="加载器版本 (可选)" if zh else "Loader ver (opt)", id="lp-source-lv", classes="lp-input")

                yield CycleSelectorRow(
                    "目标版本预设 (Target)" if zh else "Target Version Preset",
                    target_opts,
                    value="26.1.2",
                    row_id="lp-target-preset",
                )
                with Horizontal(classes="lp-row", id="lp-custom-target-row"):
                    yield Label("自定义目标 MC / 加载器" if zh else "Custom Target MC / Ver", classes="lp-label")
                    yield Input(value="26.1.2", id="lp-target-mc", classes="lp-input")
                    yield Input(value="26.1.2.130", id="lp-target-lv", classes="lp-input")

                yield CycleSelectorRow(
                    "验收范围 (Validation)" if zh else "Validation Scope",
                    scope_opts,
                    value="full",
                    row_id="lp-val-scope",
                )
                yield CycleSelectorRow(
                    "起始阶段 (Start Stage)" if zh else "Start Stage",
                    stage_opts,
                    value="preparation",
                    row_id="lp-start-stage",
                )
                yield CycleSelectorRow(
                    "预算限制模式" if zh else "Budget Cap Mode",
                    [
                        ("capped", "启用时长与 Token 预算上限" if zh else "Enforce Time & Token Caps"),
                        ("unlimited", "无限预算 (不限总时长/Token)" if zh else "Unlimited Budget"),
                    ],
                    value="unlimited" if self.unlimited_budget else "capped",
                    row_id="lp-budget-mode",
                )
                with Horizontal(classes="lp-row"):
                    yield Label("最大小时 / 最大 Token" if zh else "Max Hours / Max Tokens", classes="lp-label")
                    yield Input(value=str(self.default_hours), id="lp-max-hours", classes="lp-input")
                    yield Input(value=str(self.default_tokens), id="lp-max-tokens", classes="lp-input")

            with Horizontal(id="lp-footer"):
                yield Label("", id="lp-status")
                yield Button("▶ 开始迁移" if zh else "▶ Start Migration", variant="primary", id="lp-btn-submit")
                yield Button("取消" if zh else "Cancel", id="lp-btn-cancel")

    def on_mount(self) -> None:
        self.query_one("#lp-custom-target-row").display = False
        self.query_one("#lp-repo-url", Input).focus()

    def _set_status(self, msg: str) -> None:
        self.query_one("#lp-status", Label).update(msg)

    @on(TabbedContent.TabActivated, "#lp-source-tabs")
    def _on_source_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        pane_id = event.pane.id or ""
        self.source_mode = "local" if pane_id == "lp-tab-local" else "remote"

    def on_key(self, event: events.Key) -> None:
        if event.key == "tab":
            tabs = self.query_one("#lp-source-tabs", TabbedContent)
            event.prevent_default()
            event.stop()
            if tabs.active == "lp-tab-remote":
                tabs.active = "lp-tab-local"
                self.source_mode = "local"
                self.query_one("#lp-local-path", Input).focus()
            else:
                tabs.active = "lp-tab-remote"
                self.source_mode = "remote"
                self.query_one("#lp-repo-url", Input).focus()
        elif event.key in {"up", "down"}:
            event.prevent_default()
            event.stop()
            if event.key == "down":
                self.focus_next()
            else:
                self.focus_previous()

    @on(CycleSelectorRow.Changed, "#lp-target-preset")
    def _on_target_preset_changed(self, event: CycleSelectorRow.Changed) -> None:
        is_custom = event.value == "custom"
        self.query_one("#lp-custom-target-row").display = is_custom
        if not is_custom:
            for tid, mc, lv in PROBE_VERIFIED_TARGETS:
                if tid == event.value:
                    self.query_one("#lp-target-mc", Input).value = mc
                    self.query_one("#lp-target-lv", Input).value = lv
                    self.query_one("#lp-branch-name", Input).value = f"modport/neoforge-{mc}"
                    break

    @on(Input.Submitted, "#lp-repo-url")
    def _on_repo_url_submitted(self) -> None:
        self._detect_remote()

    @on(Input.Submitted, "#lp-local-path")
    def _on_local_path_submitted(self) -> None:
        self._detect_local()

    @on(ActionRow.Triggered)
    def _on_action_row(self, event: ActionRow.Triggered) -> None:
        if event.action_id == "lp-act-detect-remote":
            self._detect_remote()
        elif event.action_id == "lp-act-detect-local":
            self._detect_local()

    def _detect_remote(self) -> None:
        url = self.query_one("#lp-repo-url", Input).value.strip()
        rev = self.query_one("#lp-repo-rev", Input).value.strip() or None
        if not url:
            return
        row = self.query_one("#lp-act-detect-remote", ActionRow)
        row.set_status("正在读取仓库元数据…")
        self._detect_remote_worker(url, rev)

    @work(thread=True, exclusive=True, group="lp-remote")
    def _detect_remote_worker(self, url: str, rev: str | None) -> None:
        row = self.query_one("#lp-act-detect-remote", ActionRow)
        try:
            info = self.backend.inspect_repository(url, rev)
            detected = info.get("detected") or {}
            slug = url.rstrip("/").split("/")[-1]
            if slug.endswith(".git"):
                slug = slug[:-4]

            def _apply() -> None:
                pname = self.query_one("#lp-project-name", Input)
                if not pname.value.strip():
                    pname.value = str(detected.get("mod_id") or slug)
                rev_inp = self.query_one("#lp-repo-rev", Input)
                if not rev_inp.value.strip() and info.get("default_revision"):
                    rev_inp.value = str(info["default_revision"])
                if detected.get("source_minecraft"):
                    self.query_one("#lp-source-mc", Input).value = str(detected["source_minecraft"])
                if detected.get("source_loader") in {"forge", "neoforge", "fabric"}:
                    self.query_one("#lp-source-loader", CycleSelectorRow).set_value(str(detected["source_loader"]))
                if detected.get("source_loader_version"):
                    self.query_one("#lp-source-lv", Input).value = str(detected["source_loader_version"])
                msg = f"✓ 已识别: MC {detected.get('source_minecraft') or '?'} ({detected.get('source_loader') or 'forge'})"
                row.set_status(msg)
                self._set_status(msg)

            self.app.call_from_thread(_apply)
        except Exception as exc:
            self.app.call_from_thread(row.set_status, f"✗ {exc}")
            self.app.call_from_thread(self._set_status, f"✗ {exc}")

    def _detect_local(self) -> None:
        raw_path = self.query_one("#lp-local-path", Input).value.strip()
        if not raw_path:
            return
        expanded = str(Path(raw_path).expanduser())
        row = self.query_one("#lp-act-detect-local", ActionRow)
        row.set_status("正在检测本地目录…")
        self._detect_local_worker(expanded)

    @work(thread=True, exclusive=True, group="lp-local")
    def _detect_local_worker(self, expanded: str) -> None:
        row = self.query_one("#lp-act-detect-local", ActionRow)
        try:
            res = self.backend.register_local_source(expanded)
            token = str(res.get("token") or "")
            detected = res.get("detected") or {}
            git_info = res.get("git") or {}
            can_branch = git_info.get("can_branch") is not False

            def _apply() -> None:
                self.local_source_token = token
                self.local_git_can_branch = can_branch
                pname = self.query_one("#lp-project-name", Input)
                if not pname.value.strip() and res.get("name"):
                    pname.value = str(res["name"])
                if not can_branch:
                    self.query_one("#lp-ws-mode", CycleSelectorRow).set_value("copy")
                if detected.get("source_minecraft"):
                    self.query_one("#lp-source-mc", Input).value = str(detected["source_minecraft"])
                if detected.get("source_loader") in {"forge", "neoforge", "fabric"}:
                    self.query_one("#lp-source-loader", CycleSelectorRow).set_value(str(detected["source_loader"]))
                if detected.get("source_loader_version"):
                    self.query_one("#lp-source-lv", Input).value = str(detected["source_loader_version"])
                git_tag = "Git 干净可建 worktree" if can_branch else "非干净 Git 目录 (已默认选复制工作区)"
                msg = f"✓ {res.get('display_path')} · {git_tag}"
                row.set_status(msg)
                self._set_status(msg)

            self.app.call_from_thread(_apply)
        except Exception as exc:
            self.app.call_from_thread(row.set_status, f"✗ {exc}")
            self.app.call_from_thread(self._set_status, f"✗ {exc}")

    @on(Button.Pressed, "#lp-btn-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#lp-btn-submit")
    def _on_submit(self) -> None:
        self._submit_run()

    @work(thread=True, exclusive=True, group="lp-submit")
    def _submit_run(self) -> None:
        zh = self.language.startswith("zh")
        tabs = self.query_one("#lp-source-tabs", TabbedContent)
        mode = "local" if tabs.active == "lp-tab-local" else "remote"
        project_name = self.query_one("#lp-project-name", Input).value.strip()
        src_mc = self.query_one("#lp-source-mc", Input).value.strip()
        src_lv = self.query_one("#lp-source-lv", Input).value.strip() or None
        src_loader = self.query_one("#lp-source-loader", CycleSelectorRow).current_value

        preset = self.query_one("#lp-target-preset", CycleSelectorRow).current_value
        tgt_mc = self.query_one("#lp-target-mc", Input).value.strip()
        tgt_lv = self.query_one("#lp-target-lv", Input).value.strip() or None
        if preset != "custom":
            for tid, mc, lv in PROBE_VERIFIED_TARGETS:
                if tid == preset:
                    tgt_mc = mc
                    tgt_lv = lv
                    break

        unlimited = self.query_one("#lp-budget-mode", CycleSelectorRow).current_value == "unlimited"
        try:
            hours = float(self.query_one("#lp-max-hours", Input).value.strip() or "4")
            max_seconds = max(60, int(hours * 3600))
            max_tokens = int(
                self.query_one("#lp-max-tokens", Input).value.strip().replace("_", "").replace(",", "") or "5000000"
            )
        except ValueError:
            self.app.call_from_thread(
                self._set_status,
                "✗ 预算小时或 Token 格式不正确" if zh else "✗ Invalid budget numbers",
            )
            return

        payload: dict[str, Any] = {
            "source_mode": mode,
            "source_minecraft": src_mc,
            "target_minecraft": tgt_mc,
            "source_loader": src_loader,
            "target_loader": "neoforge",
            "source_loader_version": src_lv,
            "target_loader_version": tgt_lv,
            "validation_scope": self.query_one("#lp-val-scope", CycleSelectorRow).current_value,
            "start_stage": self.query_one("#lp-start-stage", CycleSelectorRow).current_value,
            "unlimited_budget": unlimited,
            "max_seconds": max_seconds,
            "max_tokens": max_tokens,
        }

        if mode == "remote":
            repo_url = self.query_one("#lp-repo-url", Input).value.strip()
            rev = self.query_one("#lp-repo-rev", Input).value.strip() or None
            if not project_name and repo_url:
                project_name = repo_url.rstrip("/").split("/")[-1].removesuffix(".git")
            payload["source_repository"] = repo_url
            if rev:
                payload["source_revision"] = rev
        else:
            raw_local = self.query_one("#lp-local-path", Input).value.strip()
            if not self.local_source_token and raw_local:
                try:
                    reg = self.backend.register_local_source(str(Path(raw_local).expanduser()))
                    self.local_source_token = str(reg.get("token") or "")
                    if not project_name and reg.get("name"):
                        project_name = str(reg["name"])
                    if not src_mc and (reg.get("detected") or {}).get("source_minecraft"):
                        payload["source_minecraft"] = str(reg["detected"]["source_minecraft"])
                except Exception as exc:
                    self.app.call_from_thread(self._set_status, f"✗ {exc}")
                    return
            ws_mode = self.query_one("#lp-ws-mode", CycleSelectorRow).current_value
            payload["local_source_token"] = self.local_source_token
            payload["local_workspace_mode"] = ws_mode
            if ws_mode == "git_worktree":
                payload["local_branch_name"] = self.query_one("#lp-branch-name", Input).value.strip()
            elif ws_mode == "direct":
                payload["direct_workspace_confirmed"] = bool(
                    self.query_one("#lp-direct-confirm", Checkbox).value
                )

        payload["project_name"] = project_name
        self.app.call_from_thread(
            self._set_status,
            "正在创建并启动迁移实例…" if zh else "Submitting migration run…",
        )
        try:
            created = self.backend.create_run(payload)
            run_id = str(created.get("id") or "")
            self.app.call_from_thread(self.dismiss, run_id or None)
        except Exception as exc:
            self.app.call_from_thread(self._set_status, f"✗ {exc}")


class ReworkModal(ModalScreen[bool]):
    """`r` key Rework / Resume modal."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    DEFAULT_CSS = """
    ReworkModal {
        align: center middle;
    }
    #rw-dialog {
        width: 84;
        max-width: 95%;
        height: 28;
        max-height: 90%;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    #rw-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    #rw-targets-scroll {
        height: 1fr;
        border: solid $primary 30%;
        padding: 0 1;
        margin-bottom: 1;
    }
    #rw-instructions {
        margin-bottom: 1;
    }
    #rw-footer {
        height: 3;
        align: left middle;
    }
    #rw-status {
        width: 1fr;
        color: $warning;
    }
    """

    def __init__(
        self,
        backend: TuiBackend,
        run_detail: Mapping[str, Any],
        *,
        preferred_target_hint: str | None = None,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.language = backend.language
        self.run_detail = dict(run_detail)
        self.preferred_hint = (preferred_target_hint or "").strip()
        self._checkboxes: list[tuple[str, Checkbox]] = []

    def compose(self) -> ComposeResult:
        zh = self.language.startswith("zh")
        unblock = self.run_detail.get("unblock_action") or {}
        avail = unblock.get("available_targets") or []
        rec_ids = set(unblock.get("recommended_targets") or [])
        rec_inst = str(unblock.get("recommended_instructions") or "")
        if rec_inst == "user_cancelled":
            rec_inst = ""
        run_status = str(self.run_detail.get("status") or self.run_detail.get("state") or "")
        block_kind = str(unblock.get("block_kind") or "")
        budget_info = self.run_detail.get("budget") if isinstance(self.run_detail.get("budget"), Mapping) else {}
        is_budget_block = block_kind == "budget_exhausted" or unblock.get("disabled_reason") == "budget_or_quota_exhausted"
        time_exhausted = bool(budget_info.get("time_exhausted") or unblock.get("time_exhausted")) or (
            is_budget_block and not (budget_info.get("token_exhausted") or unblock.get("token_exhausted"))
        )
        token_exhausted = bool(budget_info.get("token_exhausted") or unblock.get("token_exhausted")) or (
            is_budget_block and not (budget_info.get("time_exhausted") or unblock.get("time_exhausted"))
        )
        default_add_hours = "4" if time_exhausted else "0"
        default_add_tokens = "5000000" if token_exhausted else "0"
        default_resume = (
            run_status != "succeeded"
            and not self.preferred_hint
            and not rec_ids
            and (
                run_status == "cancelled"
                or block_kind in {"user_cancelled", "driver_interrupted", "watchdog_breaker", "budget_exhausted"}
            )
        )

        with Vertical(id="rw-dialog"):
            yield Label(tr("rework.title", self.language), id="rw-title")
            if unblock.get("block_reason"):
                yield Label(f"当前原因: {unblock['block_reason']}", classes="text-muted")
            yield Checkbox(
                "原地继续执行（不回退已完成节点，resume_only）"
                if zh
                else "Resume in place (keep completed nodes, resume_only)",
                value=default_resume,
                id="rw-resume-only",
            )
            with VerticalScroll(id="rw-targets-scroll"):
                if avail:
                    for idx, tgt in enumerate(avail):
                        if not isinstance(tgt, Mapping):
                            continue
                        tid = str(tgt.get("ticket_id") or "")
                        if not tid:
                            continue
                        disp = str(tgt.get("display") or tgt.get("label") or tid)
                        role = str(tgt.get("role") or "")
                        ikey = tgt.get("instance_key")
                        canonical = f"{role}.{ikey}" if ikey else role
                        is_reworkable = bool(tgt.get("reworkable"))
                        kind_tag = (
                            ("Agent·多选" if zh else "Agent·multi")
                            if is_reworkable
                            else ("阶段重置·单选" if zh else "Stage reset·single")
                        )
                        checked = (not default_resume) and (
                            tid in rec_ids
                            or (
                                bool(self.preferred_hint)
                                and (
                                    self.preferred_hint == tid
                                    or self.preferred_hint == canonical
                                    or self.preferred_hint == disp
                                )
                            )
                        )
                        cb = Checkbox(
                            f"{disp}  [{kind_tag} · {tgt.get('state') or 'unknown'}]",
                            value=checked,
                            id=f"rw-tgt-{idx}",
                        )
                        self._checkboxes.append((tid, cb))
                        yield cb
                else:
                    yield Static(
                        "当前无单独列出的返工节点，可直接填写整体返工说明或勾选原地继续执行。"
                        if zh
                        else "No individual rework tickets listed; submit instructions or use resume_only."
                    )
            yield Checkbox(
                "切换为无限预算（不限时长与 Token）"
                if zh
                else "Switch to unlimited budget",
                value=bool(budget_info.get("unlimited_budget")),
                id="rw-unlimited-budget",
            )
            with Horizontal(classes="lp-row"):
                yield Label("追加时长(h)" if zh else "Add hours", classes="lp-label")
                yield Input(value=default_add_hours, placeholder="0", id="rw-add-hours", classes="lp-input")
                yield Label("追加 Tokens" if zh else "Add tokens", classes="lp-label")
                yield Input(value=default_add_tokens, placeholder="0", id="rw-add-tokens", classes="lp-input")
            yield Input(
                value=rec_inst,
                placeholder=(
                    "输入返工要求或修复提示（回车直接提交）…"
                    if zh
                    else "Enter rework instructions (press Enter to submit)…"
                ),
                id="rw-instructions",
            )
            with Horizontal(id="rw-footer"):
                yield Label("", id="rw-status")
                yield Button("✓ 提交返工" if zh else "✓ Submit Rework", variant="primary", id="rw-btn-submit")
                yield Button("取消" if zh else "Cancel", id="rw-btn-cancel")

    def on_mount(self) -> None:
        self.query_one("#rw-instructions", Input).focus()

    @on(Input.Submitted, "#rw-instructions")
    def _on_inst_enter(self) -> None:
        self._submit()

    @on(Button.Pressed, "#rw-btn-submit")
    def _on_btn_submit(self) -> None:
        self._submit()

    @on(Button.Pressed, "#rw-btn-cancel")
    def action_cancel(self) -> None:
        self.dismiss(False)

    def _submit(self) -> None:
        zh = self.language.startswith("zh")
        run_id = str(self.run_detail.get("id") or "")
        resume_only = bool(self.query_one("#rw-resume-only", Checkbox).value)
        selected = [tid for tid, cb in self._checkboxes if cb.value]
        instructions = self.query_one("#rw-instructions", Input).value.strip()
        unlimited_budget = bool(self.query_one("#rw-unlimited-budget", Checkbox).value)
        try:
            raw_hours = self.query_one("#rw-add-hours", Input).value.strip() or "0"
            raw_tokens = self.query_one("#rw-add-tokens", Input).value.strip().replace("_", "").replace(",", "") or "0"
            add_seconds = 0 if unlimited_budget else max(0, int(round(float(raw_hours) * 3600)))
            add_tokens = 0 if unlimited_budget else max(0, int(raw_tokens))
        except ValueError:
            self.query_one("#rw-status", Label).update(
                "✗ 追加时长或 Token 格式不正确" if zh else "✗ Invalid top-up hours or tokens"
            )
            return
        self.query_one("#rw-status", Label).update("正在提交返工请求…")
        self._submit_worker(
            run_id,
            resume_only,
            selected,
            instructions,
            additional_seconds=add_seconds or None,
            additional_tokens=add_tokens or None,
            unlimited_budget=True if unlimited_budget else None,
        )

    @work(thread=True, exclusive=True, group="rw-submit")
    def _submit_worker(
        self,
        run_id: str,
        resume_only: bool,
        selected: list[str],
        instructions: str,
        *,
        additional_seconds: int | None = None,
        additional_tokens: int | None = None,
        unlimited_budget: bool | None = None,
    ) -> None:
        status_lbl = self.query_one("#rw-status", Label)
        try:
            self.backend.rework_run(
                run_id,
                target_ticket_ids=None if resume_only else (selected or None),
                instructions=None if resume_only else (instructions or None),
                resume_only=resume_only,
                additional_seconds=additional_seconds,
                additional_tokens=additional_tokens,
                unlimited_budget=unlimited_budget,
            )
            self.app.call_from_thread(self.dismiss, True)
        except Exception as exc:
            self.app.call_from_thread(status_lbl.update, f"✗ {exc}")


class SessionModelModal(ModalScreen[dict[str, str] | None | str]):
    """`/model` modal: temporary per-thread Supervisor model override without touching global settings.

    Returns:
      - `{"model": ..., "reasoning_effort": ...}` to set temporary override
      - `"__clear__"` to revert to global Supervisor model
      - `None` on cancel
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    DEFAULT_CSS = """
    SessionModelModal {
        align: center middle;
    }
    #sm-dialog {
        width: 82;
        max-width: 95%;
        height: 24;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    #sm-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    #sm-list {
        height: 1fr;
        margin-top: 1;
    }
    """

    def __init__(
        self,
        backend: TuiBackend,
        *,
        current_override: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.language = backend.language
        self.current_override = dict(current_override) if current_override else None
        settings = backend.get_model_settings()
        self.catalog = build_model_catalog(settings.get("providers") or [])
        self._items: list[dict[str, str] | str] = []

    def compose(self) -> ComposeResult:
        zh = self.language.startswith("zh")
        with Vertical(id="sm-dialog"):
            yield Label(tr("session_model.title", self.language), id="sm-title")
            yield Input(
                placeholder="输入过滤模型，↑/↓ 选择，Enter 切换当前会话模型…"
                if zh
                else "Filter models, ↑/↓ select, Enter to switch session model…",
                id="sm-filter",
            )
            yield OptionList(id="sm-list")

    def on_mount(self) -> None:
        self._rebuild("")
        self.query_one("#sm-filter", Input).focus()

    def _rebuild(self, query_text: str) -> None:
        olist = self.query_one("#sm-list", OptionList)
        olist.clear_options()
        self._items = []
        zh = self.language.startswith("zh")
        q = query_text.strip().lower()

        default_tag = " (当前生效)" if not self.current_override and zh else (
            " (active)" if not self.current_override else ""
        )
        olist.add_option(
            Option(
                Text(
                    f"[恢复跟随全局 Supervisor 默认模型]{default_tag}"
                    if zh
                    else f"[Follow Global Supervisor Setting]{default_tag}"
                ),
                id="sm-clear",
            )
        )
        self._items.append("__clear__")

        highlight = 0
        for entry in self.catalog:
            mid = entry["id"]
            for eff in entry["efforts"]:
                label = f"{mid}  [reasoning: {eff}]"
                if q and q not in label.lower():
                    continue
                is_cur = (
                    self.current_override is not None
                    and self.current_override.get("model") == mid
                    and (self.current_override.get("reasoning_effort") or "none") == eff
                )
                idx = len(self._items)
                if is_cur:
                    highlight = idx
                cur_mark = " ◀ 当前会话" if (is_cur and zh) else (" ◀ active" if is_cur else "")
                olist.add_option(Option(Text(f"{label}{cur_mark}"), id=f"sm-{idx}"))
                self._items.append({"model": mid, "reasoning_effort": eff})

        if q and not any(isinstance(it, dict) and it["model"] == query_text.strip() for it in self._items):
            raw = query_text.strip()
            olist.add_option(Option(Text(f"[自定义临时模型] {raw}"), id="sm-custom"))
            self._items.append({"model": raw, "reasoning_effort": "medium"})

        olist.highlighted = highlight

    @on(Input.Changed, "#sm-filter")
    def _on_filter(self, event: Input.Changed) -> None:
        self._rebuild(event.value)

    def on_key(self, event: events.Key) -> None:
        olist = self.query_one("#sm-list", OptionList)
        if event.key == "down":
            event.prevent_default()
            event.stop()
            olist.action_cursor_down()
        elif event.key == "up":
            event.prevent_default()
            event.stop()
            olist.action_cursor_up()
        elif event.key == "enter":
            event.prevent_default()
            event.stop()
            idx = olist.highlighted
            if idx is not None and 0 <= idx < len(self._items):
                self.dismiss(self._items[idx])

    @on(OptionList.OptionSelected, "#sm-list")
    def _on_opt_selected(self, event: OptionList.OptionSelected) -> None:
        if 0 <= event.option_index < len(self._items):
            self.dismiss(self._items[event.option_index])

    def action_cancel(self) -> None:
        self.dismiss(None)


class ArtifactViewModal(ModalScreen[None]):
    """Read-only report/artifact viewer modal."""

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("q", "close", "Close", show=False),
    ]

    DEFAULT_CSS = """
    ArtifactViewModal {
        align: center middle;
    }
    #art-dialog {
        width: 96;
        max-width: 96%;
        height: 34;
        max-height: 92%;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    #art-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    #art-scroll {
        height: 1fr;
    }
    """

    def __init__(self, title: str, content: str) -> None:
        super().__init__()
        self._title = title
        self._content = content

    def compose(self) -> ComposeResult:
        with Vertical(id="art-dialog"):
            yield Label(f"{self._title}  (Esc / q 关闭)", id="art-title")
            with VerticalScroll(id="art-scroll"):
                yield Static(Text(self._content))

    def action_close(self) -> None:
        self.dismiss(None)


class WikiDistillModal(ModalScreen[None]):
    """`/wiki` compact summary & submission modal with `e` -> `nano` external JSON review."""

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("e", "edit_in_nano", "Edit in nano", show=False),
        Binding("r", "restart_distill", "Re-distill", show=False),
    ]

    DEFAULT_CSS = """
    WikiDistillModal {
        align: center middle;
    }
    #wiki-dialog {
        width: 90;
        max-width: 95%;
        height: 28;
        max-height: 90%;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    #wiki-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    #wiki-summary-scroll {
        height: 1fr;
        border: solid $primary 35%;
        padding: 1;
        margin-bottom: 1;
    }
    #wiki-footer {
        height: 3;
        align: left middle;
    }
    #wiki-status {
        width: 1fr;
        color: $warning;
    }
    """

    def __init__(self, backend: TuiBackend, instance_id: str) -> None:
        super().__init__()
        self.backend = backend
        self.language = backend.language
        self.instance_id = instance_id
        self.session: dict[str, Any] = {}
        self._poll_timer: Any = None

    def compose(self) -> ComposeResult:
        zh = self.language.startswith("zh")
        with Vertical(id="wiki-dialog"):
            yield Label(tr("wiki.title", self.language), id="wiki-title")
            with VerticalScroll(id="wiki-summary-scroll"):
                yield Static("正在准备脱敏知识提炼…" if zh else "Preparing privacy-scrubbed distillation…", id="wiki-body")
            with Horizontal(id="wiki-footer"):
                yield Label("", id="wiki-status")
                yield Button("✎ [e] 用 nano 审阅编辑" if zh else "✎ [e] Review in nano", id="wiki-btn-edit")
                yield Button("✓ 提交至社区" if zh else "✓ Submit Draft", variant="primary", id="wiki-btn-submit")
                yield Button("关闭" if zh else "Close", id="wiki-btn-close")

    def on_mount(self) -> None:
        self._poll_timer = self.set_interval(1.0, self._poll_if_running)
        self._load_or_start(force=False)

    def on_unmount(self) -> None:
        if self._poll_timer is not None:
            self._poll_timer.stop()

    @work(thread=True, exclusive=True, group="wiki-start")
    def _load_or_start(self, *, force: bool) -> None:
        try:
            if not force:
                existing = self.backend.get_wiki_distill()
                if (
                    existing.get("instance_id") == self.instance_id
                    and existing.get("state") in {"running", "succeeded"}
                ):
                    self.session = existing
                    self.app.call_from_thread(self._render_session)
                    return
            started = self.backend.start_wiki_distill(self.instance_id, force_restart=force)
            self.session = started
            self.app.call_from_thread(self._render_session)
        except Exception as exc:
            self.app.call_from_thread(
                self.query_one("#wiki-status", Label).update,
                f"✗ {exc}",
            )

    def _poll_if_running(self) -> None:
        if self.session.get("state") != "running":
            return
        sid = self.session.get("session_id")
        try:
            self.session = self.backend.get_wiki_distill(str(sid) if sid else None)
            self._render_session()
        except Exception:
            pass

    def _render_session(self) -> None:
        zh = self.language.startswith("zh")
        st = str(self.session.get("state") or "idle")
        codemods = int(self.session.get("codemod_count") or 0)
        entries = int(self.session.get("entry_count") or 0)
        lines: list[str] = []

        lines.append(
            f"状态: {st} │ 机械规则: {codemods} 条 │ 语义踩坑三元组: {entries} 条"
            if zh
            else f"State: {st} │ Codemod rules: {codemods} │ Semantic entries: {entries}"
        )
        if self.session.get("receipt_id"):
            lines.append(f"✓ 提交回执 (Receipt): {self.session['receipt_id']}")
        if self.session.get("error"):
            lines.append(f"✗ 错误: {self.session['error']}")

        lines.append("")
        lines.append("── 提炼进度与脱敏总结 ──" if zh else "── Distillation Summary ──")
        for ev in self.session.get("events") or ():
            if isinstance(ev, Mapping):
                lines.append(f" • {ev.get('message')}")

        privacy = self.session.get("privacy_contract") or []
        if privacy:
            lines.append("")
            lines.append("── 隐私脱敏承诺 ──" if zh else "── Privacy Scrubbing Guarantees ──")
            for item in privacy:
                lines.append(f" · {item}")

        lines.append("")
        lines.append(
            "提示: 按 [e] 打开 nano 审阅/修改完整 JSON 草稿；按 [r] 重新提炼。"
            if zh
            else "Tip: Press [e] to review/edit JSON in nano; press [r] to re-run distillation."
        )
        self.query_one("#wiki-body", Static).update("\n".join(lines))

    @on(Button.Pressed, "#wiki-btn-edit")
    def action_edit_in_nano(self) -> None:
        draft_id = self.session.get("draft_id")
        json_content = str(self.session.get("json_content") or "").strip()
        status_lbl = self.query_one("#wiki-status", Label)
        if not draft_id or not json_content:
            status_lbl.update(
                "草稿尚未生成完成，请等待提炼结束"
                if self.language.startswith("zh")
                else "Draft JSON is not ready yet"
            )
            return
        try:
            changed, edited = edit_text_in_external_editor(
                self.app,
                json_content,
                suffix=".json",
            )
            if not changed:
                status_lbl.update("未改动草稿内容" if self.language.startswith("zh") else "No changes made")
                return
            self.backend.update_wiki_draft(str(draft_id), content=edited)
            self.session["json_content"] = edited
            sid = self.session.get("session_id")
            if sid:
                self.session = self.backend.get_wiki_distill(str(sid))
            self._render_session()
            status_lbl.update(
                "✓ 草稿已通过本地脱敏校验并保存"
                if self.language.startswith("zh")
                else "✓ Draft validated & saved"
            )
        except Exception as exc:
            status_lbl.update(f"✗ {exc}")

    def action_restart_distill(self) -> None:
        self._load_or_start(force=True)

    @on(Button.Pressed, "#wiki-btn-submit")
    def _on_submit(self) -> None:
        self._submit_wiki()

    @work(thread=True, exclusive=True, group="wiki-submit")
    def _submit_wiki(self) -> None:
        draft_id = self.session.get("draft_id")
        status_lbl = self.query_one("#wiki-status", Label)
        if not draft_id:
            self.app.call_from_thread(status_lbl.update, "✗ 草稿尚未就绪 / Draft not ready")
            return
        self.app.call_from_thread(status_lbl.update, "正在提交匿名 JSON 草稿…")
        try:
            res = self.backend.submit_wiki_draft_json(str(draft_id))
            receipt = res.get("receipt_id") or res.get("status") or "submitted"

            def _done() -> None:
                self.session["receipt_id"] = receipt
                self.session["submission_status"] = res.get("status")
                self._render_session()
                status_lbl.update(f"✓ 已提交 ({res.get('submission_mode')}: {receipt})")

            self.app.call_from_thread(_done)
        except Exception as exc:
            self.app.call_from_thread(status_lbl.update, f"✗ {exc}")

    @on(Button.Pressed, "#wiki-btn-close")
    def action_close(self) -> None:
        self.dismiss(None)
