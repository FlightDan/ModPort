"""Main ModPort Textual TUI Application: Workflow Monitor + Expandable Bottom Quick Chat Dock."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import time
from typing import Any

from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import (
    Input,
    Label as _TextualLabel,
    OptionList,
    Static as _TextualStatic,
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

from ..desktop_state import ALLOWED_RUN_ARTIFACTS
from .backend import TuiBackend, estimate_run_cost
from .i18n import tr
from .modals import (
    ArtifactViewModal,
    InstanceListModal,
    LaunchpadModal,
    ReworkModal,
    SessionModelModal,
    WikiDistillModal,
)
from .settings_screen import SettingsScreen
from .supervisor_screen import (
    RunChatSession,
    SupervisorScreen,
    ThreadPickerModal,
    format_outgoing_message_with_node,
)
from .terminal_io import copy_osc52


def _fmt_duration(seconds: float | int | None) -> str:
    if seconds is None or seconds < 0:
        return "—"
    total = int(seconds)
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}h{mins:02d}m"
    if mins > 0:
        return f"{mins}m{secs:02d}s"
    return f"{secs}s"


def _fmt_tokens(count: int | None) -> str:
    if count is None:
        return "—"
    if count >= 1_000_000:
        return f"{count / 1_000_000:.2f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}K"
    return str(count)


def _state_icon(state: str) -> str:
    s = state.lower()
    if s in {"succeeded", "completed", "passed"}:
        return "✓"
    if s in {"running", "in_progress", "preparing", "launching", "submitting"}:
        return "●"
    if s in {"failed", "error", "interrupted", "execution_interrupted", "rejected"}:
        return "!"
    if s in {"cancelled", "abandoned"}:
        return "⊘"
    return "○"


class ModPortTuiApp(App[int]):
    """Main ModPort TUI application sharing DesktopApplication state and background supervisors."""

    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("ctrl+c", "chord_ctrl_c", "Ctrl+C", show=False, priority=True),
        Binding("ctrl+q", "chord_ctrl_q", "Ctrl+Q", show=False, priority=True),
    ]

    CSS = """
    Screen {
        background: $background;
    }
    #main-header {
        dock: top;
        height: 2;
        padding: 0 2;
        background: $panel;
        border-bottom: solid $primary 40%;
    }
    #header-line1 {
        text-style: bold;
        color: $text;
    }
    #header-line2 {
        color: $text-muted;
    }
    #main-split {
        height: 1fr;
    }
    #left-pane {
        width: 44%;
        min-width: 32;
        height: 1fr;
        border-right: solid $primary 35%;
        padding: 0 1;
    }
    #left-pane-title {
        height: 1;
        padding: 0 1;
        color: $accent;
        text-style: bold;
    }
    #stage-list {
        height: 1fr;
        border: none;
    }
    #inspector-pane {
        width: 1fr;
        height: 1fr;
        padding: 0 2;
    }
    #inspector-tabs {
        height: 1;
        color: $accent;
        border-bottom: solid $primary 25%;
    }
    #inspector-scroll {
        height: 1fr;
        padding-top: 1;
    }
    #quick-chat-dock {
        height: auto;
        border-top: solid $accent 40%;
        background: $surface;
    }
    #quick-chat-collapsed {
        height: 1;
        padding: 0 2;
        color: $accent;
    }
    #quick-chat-expanded {
        height: 10;
        padding: 0 2;
    }
    #quick-chat-history {
        height: 1fr;
        overflow-y: auto;
        padding-top: 0;
    }
    #quick-chat-ctx {
        height: 1;
        color: $warning;
    }
    #quick-chat-input {
        height: 3;
    }
    #main-footer {
        dock: bottom;
        height: 1;
        padding: 0 2;
        background: $panel;
        color: $text-muted;
    }
    #main-footer.armed {
        background: $warning 35%;
        color: $text;
        text-style: bold;
    }
    """

    def __init__(
        self,
        backend: TuiBackend,
        *,
        initial_run_id: str | None = None,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.language = backend.language
        self.active_run_id: str | None = initial_run_id
        self.runs_summary: list[dict[str, Any]] = []
        self.run_detail: dict[str, Any] | None = None
        self._last_run_sig: str = ""
        self.bootstrap_cache: dict[str, Any] = {}
        self.billing_cache: dict[str, Any] = {}
        self.model_config_cache: dict[str, Any] = {}

        self.collapsed_groups: set[str] = set()
        self._stage_entries: list[dict[str, Any]] = []
        self._selected_entry_key: str = "__delivery__"
        self.inspector_tab: int = 1
        self.quick_chat_open: bool = False
        self.chat_sessions: dict[str, RunChatSession] = {}

        self._ctrl_c_armed_until: float = 0.0
        self._toast_text: str = ""
        self._toast_until: float = 0.0
        self._poll_timer: Any = None
        self._onboarding_pushed: bool = False

    def _session_for(self, run_id: str | None) -> RunChatSession:
        key = run_id or "__global__"
        return self.chat_sessions.setdefault(key, RunChatSession())

    def compose(self) -> ComposeResult:
        with Vertical(id="main-header"):
            yield Static("", id="header-line1")
            yield Static("", id="header-line2")

        with Horizontal(id="main-split"):
            with Vertical(id="left-pane"):
                yield Label(tr("stages.title", self.language), id="left-pane-title")
                yield OptionList(id="stage-list")
            with Vertical(id="inspector-pane"):
                yield Static("", id="inspector-tabs")
                with VerticalScroll(id="inspector-scroll"):
                    yield Static("", id="inspector-content")

        with Vertical(id="quick-chat-dock"):
            yield Static(tr("quick_chat.collapsed_idle", self.language), id="quick-chat-collapsed")
            with Vertical(id="quick-chat-expanded"):
                yield Static("", id="quick-chat-history")
                yield Static("", id="quick-chat-ctx")
                yield Input(
                    placeholder=tr("quick_chat.placeholder", self.language),
                    id="quick-chat-input",
                )

        yield Static(tr("footer.main_hints", self.language), id="main-footer")

    def on_mount(self) -> None:
        self.query_one("#quick-chat-expanded").display = False
        self._reload_settings_cache()
        self._initial_load_runs()
        self._render_all()
        self._poll_timer = self.set_interval(0.75, self._poll_tick)
        self.query_one("#stage-list", OptionList).focus()

        if self.backend.needs_onboarding() and not self._onboarding_pushed:
            self._onboarding_pushed = True
            self.push_screen(
                SettingsScreen(
                    self.backend,
                    onboarding=True,
                    on_saved=self._on_settings_saved,
                )
            )

    def on_unmount(self) -> None:
        if self._poll_timer is not None:
            self._poll_timer.stop()

    def _reload_settings_cache(self) -> None:
        try:
            self.bootstrap_cache = self.backend.get_bootstrap()
            ms = self.backend.get_model_settings()
            self.billing_cache = dict(ms.get("billing") or {})
            self.model_config_cache = dict(ms.get("model_config") or {})
            self.language = self.backend.language
        except Exception:
            pass

    def _on_settings_saved(self) -> None:
        self._reload_settings_cache()
        self._notify_toast(
            "✓ 配置已保存" if self.language.startswith("zh") else "✓ Settings saved"
        )
        self._render_all()

    def _initial_load_runs(self) -> None:
        try:
            self.runs_summary = self.backend.list_runs()
            if self.active_run_id:
                try:
                    self.run_detail = self.backend.get_run(self.active_run_id)
                    self._last_run_sig = self.backend.run_signature(self.run_detail)
                    return
                except Exception:
                    self.active_run_id = None
            if self.runs_summary:
                self.active_run_id = str(self.runs_summary[0]["id"])
                self.run_detail = self.backend.get_run(self.active_run_id)
                self._last_run_sig = self.backend.run_signature(self.run_detail)
        except Exception:
            pass

    def _main_query_one(self, selector: str, expect_type: Any = None) -> Any | None:
        """Query a widget on the base main screen even while a modal/overlay screen is active."""
        if not self.screen_stack:
            return None
        base_screen = self.screen_stack[0]
        try:
            if expect_type is None:
                return base_screen.query_one(selector)
            return base_screen.query_one(selector, expect_type)
        except NoMatches:
            return None

    def _notify_toast(self, message: str, seconds: float = 3.5) -> None:
        self._toast_text = message
        self._toast_until = time.monotonic() + seconds
        self._render_footer()

    def _render_footer(self) -> None:
        footer = self._main_query_one("#main-footer", Static)
        if footer is None:
            return
        now = time.monotonic()
        if now < self._ctrl_c_armed_until:
            footer.add_class("armed")
            footer.update(tr("footer.ctrl_c_armed", self.language))
        else:
            footer.remove_class("armed")
            base = tr("footer.main_hints", self.language)
            if now < self._toast_until and self._toast_text:
                footer.update(f"{self._toast_text}  │  {base}")
            else:
                footer.update(base)

    def _poll_tick(self) -> None:
        self._render_footer()
        if len(self.screen_stack) > 1 and not isinstance(self.screen, SupervisorScreen):
            return
        self._refresh_run_async()

    @work(thread=True, exclusive=True, group="poll-run")
    def _refresh_run_async(self) -> None:
        try:
            runs = self.backend.list_runs()
            rid = self.active_run_id
            if not rid and runs:
                rid = str(runs[0]["id"])
            detail = self.backend.get_run(rid) if rid else None
            sig = self.backend.run_signature(detail) if detail else ""

            def _apply() -> None:
                runs_changed = len(runs) != len(self.runs_summary) or [r.get("status") for r in runs] != [
                    r.get("status") for r in self.runs_summary
                ]
                self.runs_summary = runs
                if rid != self.active_run_id or sig != self._last_run_sig or runs_changed:
                    self.active_run_id = rid
                    self.run_detail = detail
                    self._last_run_sig = sig
                    self._render_all()

            self.app.call_from_thread(_apply)
        except Exception:
            pass

    def _switch_to_run(self, run_id: str) -> None:
        self.active_run_id = run_id
        self._last_run_sig = ""
        try:
            self.runs_summary = self.backend.list_runs()
            self.run_detail = self.backend.get_run(run_id)
            self._last_run_sig = self.backend.run_signature(self.run_detail)
        except Exception as exc:
            self._notify_toast(f"✗ {exc}")
        self._render_all()

    def _cycle_adjacent_run(self, delta: int) -> None:
        if len(self.runs_summary) <= 1:
            return
        ids = [str(r.get("id")) for r in self.runs_summary if r.get("id")]
        if not ids:
            return
        cur = ids.index(self.active_run_id) if self.active_run_id in ids else 0
        next_id = ids[(cur + delta) % len(ids)]
        self._switch_to_run(next_id)

    def _render_all(self) -> None:
        self._render_header()
        self._rebuild_stage_list()
        self._render_inspector()
        self._render_quick_chat()
        self._render_footer()

    def _render_header(self) -> None:
        zh = self.language.startswith("zh")
        l1 = self._main_query_one("#header-line1", Static)
        l2 = self._main_query_one("#header-line2", Static)
        if l1 is None or l2 is None:
            return
        if not self.run_detail:
            l1.update(f"ModPort TUI v2.0.0  │  {tr('header.no_run', self.language)}")
            l2.update(
                f"实例总数: {len(self.runs_summary)}  │  按 [N] 新建迁移  │  按 [Enter] 输入 /setting 配置模型"
                if zh
                else f"Runs: {len(self.runs_summary)}  │  Press [N] New Migration  │  Press [Enter] and type /setting"
            )
            return

        d = self.run_detail
        proj = str(d.get("project_name") or d.get("id") or "migration")
        req = d.get("request") or {}
        src = f"{req.get('source_loader') or 'forge'} {req.get('source_minecraft') or '?'}"
        tgt = f"{req.get('target_loader') or 'neoforge'} {req.get('target_minecraft') or '?'}"
        status = str(d.get("status") or "unknown").upper()
        dh = d.get("driver_health") or {}
        proc_status = str(dh.get("status") or ("alive" if dh.get("lease_held") else "unknown"))
        l1.update(
            f"ModPort TUI v2.0.0 │ {proj} ({src} → {tgt}) │ {status} ({tr('header.proc', self.language)}: {proc_status})"
        )

        budget = d.get("budget") or {}
        elapsed = _fmt_duration(d.get("elapsed_seconds"))
        max_sec = budget.get("max_seconds")
        time_cap = _fmt_duration(max_sec) if max_sec else tr("header.budget_unlimited", self.language)
        used_tok = _fmt_tokens(budget.get("used_tokens"))
        max_tok_raw = budget.get("max_tokens")
        tok_cap = _fmt_tokens(max_tok_raw) if max_tok_raw else "∞"

        est_cost, sym = estimate_run_cost(d, self.billing_cache, self.model_config_cache)
        cost_str = f" ({sym}{est_cost:.2f})" if est_cost is not None else ""

        delivery = d.get("delivery") or {}
        passed_g = int(delivery.get("passed_gates") or 0)
        total_g = int(delivery.get("total_gates") or 3)
        gate_str = (
            tr("header.hard_gates_passed", self.language)
            if delivery.get("all_hard_gates_passed")
            else f"硬门禁: {passed_g}/{total_g}" if zh else f"Hard gates: {passed_g}/{total_g}"
        )
        l2.update(
            f"耗时: {elapsed}/{time_cap} │ Token: {used_tok}/{tok_cap}{cost_str} │ {gate_str} │ 实例: {len(self.runs_summary)} ([L]切换 [N]新建 [r]返工 [s]对话)"
        )

    def _rebuild_stage_list(self) -> None:
        olist = self._main_query_one("#stage-list", OptionList)
        if olist is None:
            return
        olist.clear_options()
        self._stage_entries = []
        zh = self.language.startswith("zh")

        if not self.run_detail:
            olist.add_option(Option(Text("  [N] 新建迁移实例…" if zh else "  [N] Create new migration…"), id="opt-empty"))
            self._stage_entries.append({"key": "__empty__", "kind": "empty"})
            olist.highlighted = 0
            return

        d = self.run_detail
        graph_by_id: dict[str, Mapping[str, Any]] = {
            str(n.get("id")): n for n in (d.get("graph") or []) if isinstance(n, Mapping) and n.get("id")
        }

        boot = d.get("bootstrap")
        if isinstance(boot, Mapping) and (boot.get("active") or boot.get("error")):
            b_state = "failed" if boot.get("error") else "running"
            olist.add_option(
                Option(
                    Text(f"{_state_icon(b_state)} [启动引导] {boot.get('phase') or 'preparing'}"),
                    id="opt-bootstrap",
                )
            )
            self._stage_entries.append({"key": "__bootstrap__", "kind": "bootstrap", "data": boot})

        stages_map = d.get("stages") or {}
        for group_key, group in stages_map.items():
            if not isinstance(group, Mapping):
                continue
            items = [it for it in (group.get("items") or []) if isinstance(it, Mapping)]
            done_cnt = sum(1 for it in items if str(it.get("state") or "") in {"succeeded", "completed"})
            g_label = str(group.get("label") or group_key)
            g_state = str(group.get("state") or "pending")
            collapsed = group_key in self.collapsed_groups
            arrow = "▶" if collapsed else "▼"
            entry_key = f"group:{group_key}"
            olist.add_option(
                Option(
                    Text(f"{arrow} {_state_icon(g_state)} {g_label} ({done_cnt}/{len(items)})"),
                    id=f"opt-grp-{group_key}",
                )
            )
            self._stage_entries.append(
                {
                    "key": entry_key,
                    "kind": "group",
                    "group_key": group_key,
                    "data": group,
                }
            )
            if collapsed:
                continue
            for idx, item in enumerate(items):
                it_id = str(item.get("id") or f"{group_key}.{idx}")
                it_state = str(item.get("state") or "pending")
                it_label = str(item.get("label") or it_id)
                wp = item.get("worker_process")
                proc_tag = ""
                if isinstance(wp, Mapping) and it_state == "running":
                    proc_tag = f" [proc:{wp.get('state') or 'unknown'}]"
                agents_cnt = item.get("active_agents")
                ag_tag = ""
                if it_state not in {"pending", "not_started"}:
                    if isinstance(agents_cnt, int):
                        if agents_cnt > 0:
                            ag_tag = f" [A:{agents_cnt}]"
                    elif it_state == "running":
                        ag_tag = " [A:未知]" if zh else " [A:?]"
                olist.add_option(
                    Option(
                        Text(f"   {_state_icon(it_state)} {it_label}{ag_tag}{proc_tag}"),
                        id=f"opt-item-{group_key}-{idx}",
                    )
                )
                self._stage_entries.append(
                    {
                        "key": f"task:{it_id}",
                        "kind": "task",
                        "group_key": group_key,
                        "task_id": it_id,
                        "item": item,
                        "graph_node": graph_by_id.get(it_id),
                    }
                )

        if not stages_map and graph_by_id:
            for nid, gnode in graph_by_id.items():
                nst = str(gnode.get("state") or "pending")
                olist.add_option(Option(Text(f" {_state_icon(nst)} {gnode.get('label') or nid}"), id=f"opt-gn-{nid}"))
                self._stage_entries.append(
                    {
                        "key": f"task:{nid}",
                        "kind": "task",
                        "task_id": nid,
                        "item": gnode,
                        "graph_node": gnode,
                    }
                )

        deliv = d.get("delivery") or {}
        deliv_icon = "✓" if deliv.get("all_hard_gates_passed") else "★"
        olist.add_option(
            Option(
                Text(f"{deliv_icon} {tr('stages.delivery_node', self.language)}"),
                id="opt-delivery",
            )
        )
        self._stage_entries.append({"key": "__delivery__", "kind": "delivery"})

        sel_idx = next(
            (i for i, e in enumerate(self._stage_entries) if e["key"] == self._selected_entry_key),
            0,
        )
        olist.highlighted = sel_idx
        self._selected_entry_key = self._stage_entries[sel_idx]["key"]

    def _current_selected_entry(self) -> dict[str, Any] | None:
        olist = self._main_query_one("#stage-list", OptionList)
        idx = olist.highlighted if olist is not None else None
        if idx is not None and 0 <= idx < len(self._stage_entries):
            return self._stage_entries[idx]
        return self._stage_entries[0] if self._stage_entries else None

    @on(OptionList.OptionHighlighted, "#stage-list")
    def _on_stage_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        idx = event.option_index
        if 0 <= idx < len(self._stage_entries):
            self._selected_entry_key = self._stage_entries[idx]["key"]
            self._render_inspector()

    def _render_inspector(self) -> None:
        zh = self.language.startswith("zh")
        tabs_lbl = self._main_query_one("#inspector-tabs", Static)
        box = self._main_query_one("#inspector-content", Static)
        if tabs_lbl is None or box is None:
            return
        t1 = tr("inspector.tab_detail", self.language)
        t2 = tr("inspector.tab_artifacts", self.language)
        t3 = tr("inspector.tab_events", self.language)
        tab_txt = Text()
        for idx_tab, (i, name) in enumerate(((1, t1), (2, t2), (3, t3))):
            if idx_tab > 0:
                tab_txt.append("  │  ", style="dim")
            if self.inspector_tab == i:
                tab_txt.append(f"▸ [{i}] {name}", style="bold yellow")
            else:
                tab_txt.append(f"  [{i}] {name}", style="dim")
        tabs_lbl.update(tab_txt)

        if not self.run_detail:
            box.update(tr("stages.empty", self.language))
            return

        d = self.run_detail
        entry = self._current_selected_entry()

        if self.inspector_tab == 3:
            lines = ["── 最近 Agent 调度事件 (Live Events) ──" if zh else "── Live Agent Events ──", ""]
            for ev in (d.get("live_events") or [])[-30:]:
                if isinstance(ev, Mapping):
                    lines.append(f" • [{ev.get('state')}] {ev.get('agent')}  ({ev.get('id')})")
            if len(lines) == 2:
                lines.append(" (暂无实时事件记录)" if zh else " (No live events yet)")
            box.update(Text("\n".join(lines)))
            return

        if self.inspector_tab == 2 or (entry and entry.get("kind") == "delivery"):
            box.update(Text(self._format_delivery_inspector(d)))
            return

        if not entry:
            box.update("")
            return

        kind = entry.get("kind")
        if kind == "bootstrap":
            boot = entry.get("data") or {}
            lines = [
                f"启动阶段: {boot.get('phase')}",
                f"错误: {boot.get('error') or '无'}",
                "",
                "── 步骤进度 ──",
            ]
            for step in boot.get("steps") or ():
                if isinstance(step, Mapping):
                    lines.append(f" {_state_icon(str(step.get('state') or ''))} {step.get('id')}: {step.get('detail') or step.get('state')}")
            lines.append("")
            lines.append("── 启动日志 ──")
            for lg in (boot.get("logs") or [])[-20:]:
                if isinstance(lg, Mapping):
                    lines.append(f" [{lg.get('level')}] {lg.get('text')}")
            box.update(Text("\n".join(lines)))
            return

        if kind == "group":
            grp = entry.get("data") or {}
            items = grp.get("items") or []
            lines = [
                f"阶段分组: {grp.get('label')}  [状态: {grp.get('state')}]",
                f"子任务数量: {len(items)}  (按 ← 折叠分组，按 → 展开分组，↑/↓ 查看具体子任务)",
                "",
            ]
            for it in items:
                if isinstance(it, Mapping):
                    lines.append(f" {_state_icon(str(it.get('state') or ''))} {it.get('label')} — {it.get('state')}")
            box.update(Text("\n".join(lines)))
            return

        item = entry.get("item") or {}
        gnode = entry.get("graph_node") or {}
        tid = str(entry.get("task_id") or item.get("id") or "")
        sched_state = str(item.get("sdk_state") or item.get("state") or "unknown")
        biz_state = str(item.get("state") or "unknown")
        wp = item.get("worker_process") if isinstance(item.get("worker_process"), Mapping) else {}
        proc_state = str(wp.get("state") or "unknown")
        proc_reason = str(wp.get("reason") or "")
        agents_raw = item.get("active_agents")
        agents_disp = str(agents_raw) if isinstance(agents_raw, int) else ("未知" if zh else "unknown")
        attempts = item.get("attempts") or gnode.get("attempt_count") or 0

        lines = [
            f"节点: {item.get('label') or tid}  ({tid})",
            f"阶段 ID: {item.get('stage_id') or gnode.get('stage_id') or '—'}",
            f"业务/阶段状态: {biz_state}  │  SDK 调度状态: {sched_state}",
            f"宿主机工作进程: {proc_state}" + (f" ({proc_reason})" if proc_reason else ""),
            f"活动 Agent/Subagent 数: {agents_disp}  │  尝试次数: {attempts}",
        ]
        if item.get("execution_id"):
            lines.append(f"Execution ID: {item['execution_id']}")
        deps = gnode.get("dependencies") or []
        if deps:
            lines.append(f"依赖节点: {', '.join(str(x) for x in deps)}")
        if gnode.get("objective"):
            lines.extend(["", "── 任务目标 (Objective) ──", str(gnode["objective"])])
        if gnode.get("error_code"):
            lines.append(f"错误码: {gnode['error_code']}")

        detail_text = str(item.get("detail") or gnode.get("detail") or "").strip()
        lines.extend(["", "── 最近输出与诊断证据 ──" if zh else "── Recent Output & Diagnostics ──"])
        lines.append(detail_text or ("(暂无输出或任务尚未开始)" if zh else "(No output yet)"))

        paths = gnode.get("paths") or []
        if paths:
            lines.extend(["", "── 涉及源码路径 ──"])
            for p in paths[:20]:
                lines.append(f" • {p}")

        arts = gnode.get("artifacts") or []
        if arts:
            lines.extend(["", "── 关联产物 ([o] 查看验证报告) ──"])
            for a in arts[:12]:
                if isinstance(a, Mapping):
                    lines.append(f" • {a.get('name')}: {a.get('path')}")

        if d.get("error") or d.get("notice"):
            lines.extend(["", "── 实例提示 / 错误 ──"])
            if d.get("notice"):
                lines.append(f" 提示: {d['notice']}")
            if d.get("error"):
                lines.append(f" 错误: {d['error']}")

        lines.extend(
            [
                "",
                "[Enter] 附带此节点快速提问  │  [r] 针对此节点返工  │  [o] 查看产物报告  │  [y] 复制工作区/JAR路径"
                if zh
                else "[Enter] Quick Ask  │  [r] Rework  │  [o] View Report  │  [y] Copy Workspace/JAR Path",
            ]
        )
        box.update(Text("\n".join(lines)))

    def _format_delivery_inspector(self, d: Mapping[str, Any]) -> str:
        zh = self.language.startswith("zh")
        ws = d.get("workspace") if isinstance(d.get("workspace"), Mapping) else {}
        deliv = d.get("delivery") if isinstance(d.get("delivery"), Mapping) else {}
        acc = str(d.get("acceptance_status") or "unverified")
        hard_ok = bool(deliv.get("all_hard_gates_passed"))

        lines = [
            "══ 交付摘要与硬门禁证据 (Delivery & Hard Gates) ══" if zh else "══ Delivery & Hard Gates ══",
            f"硬门禁整体状态: {'✓ 全部通过 (passed)' if hard_ok else '进行中 / 未全部通过'}"
            + f"  │  目标游戏语义验收 (acceptance_status): {acc}",
            f"工作目录: {ws.get('path') or '—'}  (模式: {ws.get('mode') or '—'}, 分支: {ws.get('branch') or d.get('workspace_branch') or '—'})",
            f"产物目录: {d.get('artifacts_dir') or '—'}",
            "",
            "── 硬门禁明细 (Hard Gates) ──",
        ]
        for g in deliv.get("gates") or ():
            if isinstance(g, Mapping):
                icon = _state_icon(str(g.get("status") or "pending"))
                lines.append(f" {icon} [{g.get('status')}] {g.get('id')} ({g.get('artifact')})")
                if g.get("summary"):
                    lines.append(f"     {g['summary']}")
                for err in (g.get("errors") or [])[:4]:
                    lines.append(f"     ✗ {err}")

        jars = deliv.get("jars") or []
        lines.extend(["", "── 构建产物 JAR ([y] 一键通过 OSC 52 复制路径到本机剪贴板) ──"])
        if jars:
            ws_path = str(ws.get("path") or "")
            for j in jars:
                if isinstance(j, Mapping):
                    rel = str(j.get("relative_path") or j.get("name") or "")
                    full = str(Path(ws_path) / rel) if ws_path and rel else rel
                    sz = j.get("size_bytes")
                    sz_str = f" ({sz / 1024:.1f} KiB)" if isinstance(sz, int) else ""
                    lines.append(f" • {full}{sz_str}")
        else:
            lines.append(" (尚未生成构建 JAR)")

        pending = deliv.get("pending_verification") or []
        lines.extend(["", "── 待人工进游戏验证清单 (pending_verification · 未由硬门禁替代) ──"])
        if pending:
            for item in pending:
                lines.append(f" [ ] {item}")
        else:
            lines.append(" (当前无待人工验证项或尚未生成清单)")

        lines.extend(
            [
                "",
                "快捷键: [y] 复制 JAR / 工作目录路径  │  [o] 打开验证报告文件  │  [w] 提炼并贡献社区 Wiki (/wiki)",
            ]
        )
        return "\n".join(lines)

    def _render_quick_chat(self) -> None:
        collapsed_bar = self._main_query_one("#quick-chat-collapsed", Static)
        expanded_box = self._main_query_one("#quick-chat-expanded", Vertical)
        if collapsed_bar is None or expanded_box is None:
            return

        if not self.run_detail:
            if not self.quick_chat_open:
                collapsed_bar.display = True
                expanded_box.display = False
                collapsed_bar.update(tr("quick_chat.collapsed_idle", self.language))
            return

        session = self._session_for(self.active_run_id)
        messages = list(self.run_detail.get("messages") or [])
        session.sync_threads_from_messages(messages)
        tid = session.active_thread_id
        thread_msgs = [
            m for m in messages if (str(m.get("thread_id") or "default").strip() or "default") == tid
        ]
        busy = bool((self.run_detail.get("supervisor") or {}).get("busy")) or any(
            m.get("state") in {"queued", "running"} for m in messages
        )

        if not self.quick_chat_open:
            collapsed_bar.display = True
            expanded_box.display = False
            if busy:
                collapsed_bar.update(tr("quick_chat.collapsed_busy", self.language))
            else:
                last_sup = next((m for m in reversed(thread_msgs) if m.get("role") == "supervisor"), None)
                if last_sup and last_sup.get("content"):
                    one_line = " ".join(str(last_sup["content"]).split())[:76]
                    collapsed_bar.update(tr("quick_chat.collapsed_latest", self.language, preview=one_line))
                else:
                    collapsed_bar.update(tr("quick_chat.collapsed_idle", self.language))
            return

        collapsed_bar.display = False
        expanded_box.display = True

        hist_lines: list[str] = []
        for m in thread_msgs[-3:]:
            role_tag = "You" if m.get("role") == "user" else "Supervisor"
            st = m.get("state")
            st_tag = f" ({st}…)" if st in {"queued", "running"} else ""
            snippet = " ".join(str(m.get("content") or "").split())[:130]
            hist_lines.append(f" {role_tag}{st_tag}: {snippet}")
        if busy:
            hist_lines.append(" ⠋ Supervisor 正在思考…")
        if not hist_lines:
            hist_lines.append(f" [Thread #{tid}] 直接输入问题按 Enter 发送；按 Tab 折叠收起；按 Ctrl+F 切全屏对话")
        hist_widget = self._main_query_one("#quick-chat-history", Static)
        if hist_widget is not None:
            hist_widget.update("\n".join(hist_lines))

        ctx_bits: list[str] = [f"Thread #{tid}"]
        if session.current_model_override:
            ctx_bits.append(f"临时模型: {session.current_model_override['model']}")
        if session.current_node:
            ctx_bits.append(f"[@{session.current_node}] (空输入按退格移除)")
        ctx_widget = self._main_query_one("#quick-chat-ctx", Static)
        if ctx_widget is not None:
            ctx_widget.update(" │ ".join(ctx_bits))

    def _expand_quick_chat(self) -> None:
        self.quick_chat_open = True
        session = self._session_for(self.active_run_id)
        entry = self._current_selected_entry()
        if entry and entry.get("kind") == "task" and entry.get("task_id"):
            session.current_node = str(entry["task_id"])
        self._render_quick_chat()
        inp = self.query_one("#quick-chat-input", Input)
        inp.value = session.current_draft
        inp.focus()
        inp.cursor_position = len(inp.value)

    def _collapse_quick_chat(self) -> None:
        if not self.quick_chat_open:
            return
        session = self._session_for(self.active_run_id)
        session.current_draft = self.query_one("#quick-chat-input", Input).value
        self.quick_chat_open = False
        self._render_quick_chat()
        self.query_one("#stage-list", OptionList).focus()

    @on(Input.Changed, "#quick-chat-input")
    def _on_quick_chat_changed(self, event: Input.Changed) -> None:
        self._session_for(self.active_run_id).current_draft = event.value

    @on(Input.Submitted, "#quick-chat-input")
    def _on_quick_chat_submitted(self, event: Input.Submitted) -> None:
        raw = event.value.strip()
        if not raw:
            return
        if raw.startswith("/") and self._handle_quick_slash(raw):
            inp = self.query_one("#quick-chat-input", Input)
            inp.value = ""
            self._session_for(self.active_run_id).current_draft = ""
            return
        if not self.active_run_id:
            self._notify_toast("请先按 N 创建或按 L 选择一个迁移实例")
            return
        self._send_quick_chat(raw)

    def _handle_quick_slash(self, raw: str) -> bool:
        parts = raw.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        session = self._session_for(self.active_run_id)

        if cmd in {"/setting", "/settings", "/config"}:
            self._open_settings()
            return True
        if cmd in {"/full", "/s", "/supervisor"}:
            self._open_fullscreen_supervisor()
            return True
        if cmd == "/new":
            tid = session.start_new_thread()
            self._render_quick_chat()
            self._notify_toast(f"✓ 已切换至新对话线程 #{tid}")
            return True
        if cmd == "/threads":
            self.push_screen(
                ThreadPickerModal(session.known_threads, session.active_thread_id, language=self.language),
                lambda chosen: (
                    session.start_new_thread()
                    if chosen == "__new__"
                    else setattr(session, "active_thread_id", chosen)
                    if chosen
                    else None,
                    self._render_quick_chat(),
                ),
            )
            return True
        if cmd == "/model":
            if arg:
                if arg.lower() in {"default", "reset", "clear"}:
                    session.current_model_override = None
                else:
                    sub = arg.split()
                    session.current_model_override = {
                        "model": sub[0],
                        "reasoning_effort": sub[1] if len(sub) > 1 else "high",
                    }
                self._render_quick_chat()
                return True

            def _picked(res: dict[str, str] | str | None) -> None:
                if res == "__clear__":
                    session.current_model_override = None
                elif isinstance(res, dict):
                    session.current_model_override = res
                self._render_quick_chat()

            self.push_screen(
                SessionModelModal(self.backend, current_override=session.current_model_override),
                _picked,
            )
            return True
        if cmd == "/wiki" and self.active_run_id:
            self.push_screen(WikiDistillModal(self.backend, self.active_run_id))
            return True
        if cmd == "/rework" and self.run_detail:
            self._open_rework()
            return True
        if cmd == "/cancel" and self.active_run_id:
            self._stop_active_migration()
            return True
        if cmd == "/clear":
            session.current_node = None
            session.current_images.clear()
            self._render_quick_chat()
            return True
        return False

    @work(thread=True, exclusive=True, group="quick-send")
    def _send_quick_chat(self, raw_text: str) -> None:
        if not self.active_run_id:
            return
        rid = self.active_run_id
        session = self._session_for(rid)
        payload_msg = format_outgoing_message_with_node(raw_text, session.current_node)
        try:
            self.backend.send_chat(
                rid,
                payload_msg,
                thread_id=session.active_thread_id,
                model_override=session.current_model_override,
                image_paths=list(session.current_images),
            )

            def _sent() -> None:
                inp = self.query_one("#quick-chat-input", Input)
                inp.value = ""
                session.current_draft = ""
                session.current_images.clear()
                self._refresh_run_async()

            self.app.call_from_thread(_sent)
        except Exception as exc:
            self.app.call_from_thread(self._notify_toast, f"✗ {exc}")

    def _open_settings(self) -> None:
        self.push_screen(
            SettingsScreen(
                self.backend,
                onboarding=False,
                on_saved=self._on_settings_saved,
            )
        )

    def _open_instance_list(self) -> None:
        try:
            self.runs_summary = self.backend.list_runs()
        except Exception:
            pass

        def _chosen(selected: str | None) -> None:
            if not selected:
                return
            if selected == "__new__":
                self._open_launchpad()
            else:
                self._switch_to_run(selected)

        self.push_screen(
            InstanceListModal(
                self.runs_summary,
                active_run_id=self.active_run_id,
                language=self.language,
            ),
            _chosen,
        )

    def _open_launchpad(self) -> None:
        self._reload_settings_cache()

        def _created(new_run_id: str | None) -> None:
            if new_run_id:
                self._switch_to_run(new_run_id)
                self._notify_toast(f"✓ 已启动新迁移实例: {new_run_id}")

        self.push_screen(
            LaunchpadModal(self.backend, bootstrap=self.bootstrap_cache),
            _created,
        )

    def _open_rework(self) -> None:
        if not self.run_detail:
            self._notify_toast("当前没有可返工的实例")
            return
        entry = self._current_selected_entry()
        hint = str(entry.get("task_id") or "") if entry and entry.get("kind") == "task" else None

        def _done(ok: bool) -> None:
            if ok:
                self._notify_toast("✓ 返工/恢复请求已提交")
                self._refresh_run_async()

        self.push_screen(
            ReworkModal(self.backend, self.run_detail, preferred_target_hint=hint),
            _done,
        )

    def _open_fullscreen_supervisor(self) -> None:
        if not self.active_run_id:
            self._notify_toast("请先按 N 创建或按 L 选择一个迁移实例")
            return
        session = self._session_for(self.active_run_id)
        if self.quick_chat_open:
            session.current_draft = self.query_one("#quick-chat-input", Input).value

        def _returned(_: None) -> None:
            if self.quick_chat_open:
                self.query_one("#quick-chat-input", Input).value = session.current_draft
            self._render_all()

        self.push_screen(
            SupervisorScreen(
                self.backend,
                self.active_run_id,
                session,
                get_latest_run_detail=lambda: self.run_detail,
                on_refresh_requested=self._refresh_run_async,
            ),
            _returned,
        )

    def _copy_workspace_or_jar_path(self) -> None:
        if not self.run_detail:
            return
        ws = self.run_detail.get("workspace") if isinstance(self.run_detail.get("workspace"), Mapping) else {}
        ws_path = str(ws.get("path") or "")
        deliv = self.run_detail.get("delivery") if isinstance(self.run_detail.get("delivery"), Mapping) else {}
        jars = deliv.get("jars") or []
        target_path = ws_path
        if jars and isinstance(jars[0], Mapping):
            rel = str(jars[0].get("relative_path") or jars[0].get("name") or "")
            if ws_path and rel:
                target_path = str(Path(ws_path) / rel)
            elif rel:
                target_path = rel
        if not target_path:
            target_path = str(self.run_detail.get("artifacts_dir") or "")
        if not target_path:
            self._notify_toast("当前实例尚无工作区或构建产物路径")
            return
        copy_osc52(target_path)
        self._notify_toast(tr("inspector.copy_jar_ok", self.language, path=target_path))

    def _open_artifact_picker_or_viewer(self) -> None:
        if not self.active_run_id:
            return
        rid = self.active_run_id
        for fname in ALLOWED_RUN_ARTIFACTS:
            try:
                art = self.backend.read_artifact(rid, fname)
                content = str(art.get("content") or "")
                self.push_screen(ArtifactViewModal(fname, content))
                return
            except Exception:
                continue
        self._notify_toast("当前实例尚未生成可浏览的验证报告产物")

    @work(thread=True, exclusive=True, group="stop-run")
    def _stop_active_migration(self) -> None:
        if not self.active_run_id:
            self.app.call_from_thread(self._notify_toast, "当前没有正在运行的迁移实例")
            return
        rid = self.active_run_id
        try:
            self.backend.cancel_run(rid)
            self._refresh_run_async()
            self.app.call_from_thread(
                self._notify_toast,
                f"✓ 已停止迁移实例: {rid}",
            )
        except Exception as exc:
            self.app.call_from_thread(self._notify_toast, f"✗ 停止失败: {exc}")

    def action_chord_ctrl_c(self) -> None:
        if isinstance(self.screen, SupervisorScreen):
            self.screen.handle_priority_ctrl_c()
            return
        if len(self.screen_stack) > 1:
            if isinstance(self.screen, SettingsScreen) and self.screen.onboarding:
                now = time.monotonic()
                if now < self._ctrl_c_armed_until:
                    self._ctrl_c_armed_until = 0.0
                    self.exit(0)
                else:
                    self._ctrl_c_armed_until = now + 3.5
                    self.screen._set_status("再按一次 Ctrl+C 退出 ModPort TUI")
            return
        now = time.monotonic()
        if now < self._ctrl_c_armed_until:
            self._ctrl_c_armed_until = 0.0
            self.exit(0)
        else:
            self._ctrl_c_armed_until = now + 3.5
            self._render_footer()

    def action_chord_ctrl_q(self) -> None:
        if len(self.screen_stack) > 1:
            return
        now = time.monotonic()
        if now < self._ctrl_c_armed_until:
            self._ctrl_c_armed_until = 0.0
            self._render_footer()
            self._stop_active_migration()
        else:
            self._notify_toast(
                "请先按 Ctrl+C 再按 Ctrl+Q 停止迁移任务（退出界面请连按两次 Ctrl+C）"
                if self.language.startswith("zh")
                else "Press Ctrl+C then Ctrl+Q to stop migration (Ctrl+C twice to quit TUI)"
            )

    def on_key(self, event: events.Key) -> None:
        if len(self.screen_stack) > 1:
            return

        now = time.monotonic()
        if event.key == "escape" and now < self._ctrl_c_armed_until:
            event.prevent_default()
            event.stop()
            self._ctrl_c_armed_until = 0.0
            self._render_footer()
            return

        quick_inp = self.query_one("#quick-chat-input", Input)
        if self.quick_chat_open and self.focused is quick_inp:
            if event.key in {"tab", "escape"}:
                event.prevent_default()
                event.stop()
                self._collapse_quick_chat()
            elif event.key == "ctrl+f":
                event.prevent_default()
                event.stop()
                self._open_fullscreen_supervisor()
            elif event.key == "backspace" and not quick_inp.value:
                session = self._session_for(self.active_run_id)
                if session.current_node:
                    event.prevent_default()
                    event.stop()
                    session.current_node = None
                    self._render_quick_chat()
            return

        key = event.key
        if key == "enter":
            event.prevent_default()
            event.stop()
            if not self.run_detail and not self.runs_summary:
                self._expand_quick_chat()
            else:
                self._expand_quick_chat()
        elif key in {"j", "k"}:
            olist = self.query_one("#stage-list", OptionList)
            event.prevent_default()
            event.stop()
            if key == "j":
                olist.action_cursor_down()
            else:
                olist.action_cursor_up()
        elif key in {"left", "right"}:
            event.prevent_default()
            event.stop()
            entry = self._current_selected_entry()
            if entry and entry.get("kind") == "group":
                gkey = str(entry["group_key"])
                if key == "left" and gkey not in self.collapsed_groups:
                    self.collapsed_groups.add(gkey)
                    self._rebuild_stage_list()
                elif key == "right" and gkey in self.collapsed_groups:
                    self.collapsed_groups.discard(gkey)
                    self._rebuild_stage_list()
            else:
                delta = -1 if key == "left" else 1
                self.inspector_tab = ((self.inspector_tab - 1 + delta) % 3) + 1
                self._render_inspector()
        elif key in {"1", "2", "3"}:
            event.prevent_default()
            event.stop()
            self.inspector_tab = int(key)
            self._render_inspector()
        elif key in {"l", "L"}:
            event.prevent_default()
            event.stop()
            self._open_instance_list()
        elif key in {"n", "N"}:
            event.prevent_default()
            event.stop()
            self._open_launchpad()
        elif key == "r":
            event.prevent_default()
            event.stop()
            self._open_rework()
        elif key == "s":
            event.prevent_default()
            event.stop()
            self._open_fullscreen_supervisor()
        elif key == "w" and self.active_run_id:
            event.prevent_default()
            event.stop()
            self.push_screen(WikiDistillModal(self.backend, self.active_run_id))
        elif key == "y":
            event.prevent_default()
            event.stop()
            self._copy_workspace_or_jar_path()
        elif key == "o":
            event.prevent_default()
            event.stop()
            self._open_artifact_picker_or_viewer()
        elif key == "comma":
            event.prevent_default()
            event.stop()
            self._open_settings()
        elif key in {"bracketleft", "["}:
            event.prevent_default()
            event.stop()
            self._cycle_adjacent_run(-1)
        elif key in {"bracketright", "]"}:
            event.prevent_default()
            event.stop()
            self._cycle_adjacent_run(1)
