"""Shared per-run chat session state and Fullscreen Harness-style Supervisor Chat Screen."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
import time
from typing import Any
import uuid

from rich.text import Text
from textual import events, on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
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

from .backend import TuiBackend
from .i18n import tr
from .modals import ReworkModal, SessionModelModal, WikiDistillModal
from .settings_screen import SettingsScreen

SLASH_COMMANDS_HELP: tuple[tuple[str, str, str], ...] = (
    ("/new", "开启新对话线程", "Start a new conversation thread"),
    ("/threads", "切换历史对话线程", "Switch conversation threads"),
    ("/model", "临时切换当前会话模型 (不改全局设置)", "Temporarily switch session Supervisor model"),
    ("/setting", "打开 API / Agent 模型 / 计费 / 环境设置", "Open global settings"),
    ("/wiki", "脱敏提炼迁移知识并审阅提交", "Distill & submit Wiki knowledge"),
    ("/attach", "挂载图片或任务节点 (/attach <路径或@节点>)", "Attach image path or @task node"),
    ("/rework", "打开返工与恢复窗口", "Open rework / resume dialog"),
    ("/cancel", "停止当前正在运行的迁移任务", "Stop the active migration run"),
    ("/clear", "清空当前挂载附件与输入草稿", "Clear staged attachments & draft"),
)


@dataclass
class RunChatSession:
    """Shared in-memory chat session state between Main Quick Chat Dock and Fullscreen Supervisor."""

    active_thread_id: str = "default"
    known_threads: list[str] = field(default_factory=lambda: ["default"])
    drafts: dict[str, str] = field(default_factory=dict)
    thread_model_overrides: dict[str, dict[str, str]] = field(default_factory=dict)
    attached_nodes: dict[str, str | None] = field(default_factory=dict)
    attached_images: dict[str, list[str]] = field(default_factory=dict)

    @property
    def current_draft(self) -> str:
        return self.drafts.get(self.active_thread_id, "")

    @current_draft.setter
    def current_draft(self, val: str) -> None:
        self.drafts[self.active_thread_id] = val

    @property
    def current_model_override(self) -> dict[str, str] | None:
        return self.thread_model_overrides.get(self.active_thread_id)

    @current_model_override.setter
    def current_model_override(self, val: dict[str, str] | None) -> None:
        if val is None:
            self.thread_model_overrides.pop(self.active_thread_id, None)
        else:
            self.thread_model_overrides[self.active_thread_id] = dict(val)

    @property
    def current_node(self) -> str | None:
        return self.attached_nodes.get(self.active_thread_id)

    @current_node.setter
    def current_node(self, val: str | None) -> None:
        self.attached_nodes[self.active_thread_id] = val

    @property
    def current_images(self) -> list[str]:
        return self.attached_images.setdefault(self.active_thread_id, [])

    def sync_threads_from_messages(self, messages: list[Mapping[str, Any]]) -> None:
        for msg in messages:
            tid = str(msg.get("thread_id") or "default").strip() or "default"
            if tid not in self.known_threads:
                self.known_threads.append(tid)

    def start_new_thread(self) -> str:
        tid = f"thread-{uuid.uuid4().hex[:8]}"
        if tid not in self.known_threads:
            self.known_threads.append(tid)
        self.active_thread_id = tid
        return tid


def format_outgoing_message_with_node(raw_text: str, attached_node: str | None) -> str:
    text = raw_text.strip()
    if attached_node:
        prefix = f"[Context Node: {attached_node}]\n"
        if not text.startswith("[Context Node:"):
            return prefix + text
    return text


class ThreadPickerModal(ModalScreen[str | None]):
    """`/threads` modal to switch between conversation threads of the active run."""

    BINDINGS = [Binding("escape", "close", "Close", show=False)]

    DEFAULT_CSS = """
    ThreadPickerModal {
        align: center middle;
    }
    #tp-dialog {
        width: 64;
        height: 18;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    #tp-list {
        height: 1fr;
        margin-top: 1;
    }
    """

    def __init__(self, threads: list[str], active: str, *, language: str = "zh-CN") -> None:
        super().__init__()
        self._threads = list(threads)
        self._active = active
        self._language = language

    def compose(self) -> ComposeResult:
        title = "切换对话线程 (/threads)" if self._language.startswith("zh") else "Switch Conversation Thread"
        with Vertical(id="tp-dialog"):
            yield Label(title)
            yield OptionList(id="tp-list")

    def on_mount(self) -> None:
        olist = self.query_one("#tp-list", OptionList)
        hl = 0
        for idx, tid in enumerate(self._threads):
            if tid == self._active:
                hl = idx
            mark = " ◀ active" if tid == self._active else ""
            olist.add_option(Option(Text(f"#{tid}{mark}"), id=f"th-{idx}"))
        olist.add_option(Option(Text("+ /new 新建对话线程"), id="th-new"))
        olist.highlighted = hl
        olist.focus()

    @on(OptionList.OptionSelected, "#tp-list")
    def _on_sel(self, event: OptionList.OptionSelected) -> None:
        if event.option_index < len(self._threads):
            self.dismiss(self._threads[event.option_index])
        else:
            self.dismiss("__new__")

    def action_close(self) -> None:
        self.dismiss(None)


class SupervisorScreen(Screen[None]):
    """`s` key Fullscreen Harness-style Supervisor Conversation Screen."""

    BINDINGS = [
        Binding("escape", "disarm_or_clear_hint", "Esc", show=False),
    ]

    DEFAULT_CSS = """
    SupervisorScreen {
        background: $background;
    }
    #sup-header {
        dock: top;
        height: 2;
        padding: 0 2;
        background: $panel;
        border-bottom: solid $primary 40%;
    }
    #sup-scroll {
        height: 1fr;
        padding: 1 2;
    }
    #sup-slash-hints {
        height: auto;
        max-height: 8;
        padding: 0 2;
        background: $panel;
        color: $accent;
        border-top: solid $accent 35%;
    }
    #sup-context-bar {
        height: 1;
        padding: 0 2;
        background: $surface;
        color: $warning;
    }
    #sup-input-row {
        height: 3;
        padding: 0 1;
        background: $surface;
    }
    #sup-footer {
        dock: bottom;
        height: 1;
        padding: 0 2;
        background: $panel;
        color: $text-muted;
    }
    #sup-footer.armed {
        background: $warning 30%;
        color: $text;
        text-style: bold;
    }
    """

    def __init__(
        self,
        backend: TuiBackend,
        run_id: str,
        session: RunChatSession,
        *,
        get_latest_run_detail: Callable[[], dict[str, Any] | None],
        on_refresh_requested: Callable[[], None],
    ) -> None:
        super().__init__()
        self.backend = backend
        self.run_id = run_id
        self.session = session
        self._get_run_detail = get_latest_run_detail
        self._request_refresh = on_refresh_requested
        self.language = backend.language
        self._ctrl_c_armed_until: float = 0.0
        self._last_rendered_sig: str = ""
        self._poll_timer: Any = None
        self._toast_text: str = ""
        self._toast_until: float = 0.0

    def compose(self) -> ComposeResult:
        zh = self.language.startswith("zh")
        with Vertical(id="sup-header"):
            yield Static("", id="sup-header-line1")
            yield Static("", id="sup-header-line2")
        with VerticalScroll(id="sup-scroll"):
            yield Static("", id="sup-messages-view")
        yield Static("", id="sup-slash-hints")
        yield Static("", id="sup-context-bar")
        with Horizontal(id="sup-input-row"):
            yield Input(
                value=self.session.current_draft,
                placeholder=(
                    "向 Supervisor 提问，或输入 / 查看命令 (/new, /model, /setting, /wiki, /attach)…"
                    if zh
                    else "Ask Supervisor or type / for commands (/new, /model, /setting, /wiki, /attach)…"
                ),
                id="sup-input",
            )
        yield Static(tr("footer.sup_hints", self.language), id="sup-footer")

    def on_mount(self) -> None:
        self.query_one("#sup-slash-hints").display = False
        self._render_all(force_scroll_bottom=True)
        self._poll_timer = self.set_interval(0.6, self._tick)
        inp = self.query_one("#sup-input", Input)
        inp.focus()
        inp.cursor_position = len(inp.value)

    def on_unmount(self) -> None:
        if self._poll_timer is not None:
            self._poll_timer.stop()

    def _notify_bar(self, msg: str, seconds: float = 3.5) -> None:
        self._toast_text = msg
        self._toast_until = time.monotonic() + seconds
        self._update_footer()

    def _update_footer(self) -> None:
        footer = self.query_one("#sup-footer", Static)
        now = time.monotonic()
        if now < self._ctrl_c_armed_until:
            footer.add_class("armed")
            footer.update(tr("footer.sup_ctrl_c_armed", self.language))
        else:
            footer.remove_class("armed")
            if now < self._toast_until and self._toast_text:
                footer.update(f"{self._toast_text}  │  {tr('footer.sup_hints', self.language)}")
            else:
                footer.update(tr("footer.sup_hints", self.language))

    def _tick(self) -> None:
        self._update_footer()
        self._render_all(force_scroll_bottom=False)

    def _default_supervisor_model_label(self) -> str:
        try:
            cfg = self.backend.get_model_settings().get("model_config") or {}
            roles = cfg.get("roles") or {}
            sel = roles.get("supervisor") or roles.get("planner") or cfg.get("default") or {}
            return f"{sel.get('model') or 'default'} · {sel.get('reasoning_effort') or 'none'}"
        except Exception:
            return "default"

    def _render_all(self, *, force_scroll_bottom: bool = False) -> None:
        detail = self._get_run_detail() or {}
        messages = list(detail.get("messages") or [])
        self.session.sync_threads_from_messages(messages)
        tid = self.session.active_thread_id
        zh = self.language.startswith("zh")

        ov = self.session.current_model_override
        if ov:
            model_str = f"临时模型: {ov['model']} · {ov.get('reasoning_effort') or 'default'}" if zh else f"Session Model: {ov['model']} · {ov.get('reasoning_effort') or 'default'}"
        else:
            model_str = f"模型: {self._default_supervisor_model_label()}" if zh else f"Model: {self._default_supervisor_model_label()}"

        proj = str(detail.get("project_name") or self.run_id)
        st = str(detail.get("status") or "unknown").upper()
        busy = bool((detail.get("supervisor") or {}).get("busy")) or any(
            m.get("state") in {"queued", "running"} for m in messages
        )
        busy_tag = " │ ⠋ Supervisor 思考中…" if (busy and zh) else (" │ ⠋ Thinking…" if busy else "")

        self.query_one("#sup-header-line1", Static).update(
            f"Supervisor 全屏对话 │ {proj} [{st}] │ Thread: #{tid}{busy_tag}"
        )
        self.query_one("#sup-header-line2", Static).update(
            f"{model_str}  │  Ctrl+C 两次返回主监控界面"
        )

        ctx_parts: list[str] = []
        if self.session.current_node:
            ctx_parts.append(f"[@{self.session.current_node}]")
        for img_p in self.session.current_images:
            ctx_parts.append(f"[📎 {Path(img_p).name}]")
        ctx_bar = self.query_one("#sup-context-bar", Static)
        if ctx_parts:
            ctx_bar.display = True
            ctx_bar.update("已挂载上下文 (/clear 清除): " + "  ".join(ctx_parts))
        else:
            ctx_bar.display = False

        thread_msgs = [
            m for m in messages if (str(m.get("thread_id") or "default").strip() or "default") == tid
        ]
        sig = repr([(m.get("id"), m.get("state"), len(str(m.get("content") or "")), m.get("error_code")) for m in thread_msgs]) + f"|{tid}|{busy}"
        if sig == self._last_rendered_sig and not force_scroll_bottom:
            return
        self._last_rendered_sig = sig

        scroll = self.query_one("#sup-scroll", VerticalScroll)
        was_near_bottom = force_scroll_bottom or (scroll.max_scroll_y - scroll.scroll_y <= 3)

        rendered = Text()
        if not thread_msgs:
            empty_hint = (
                f"当前对话线程 #{tid} 暂无消息。\n直接输入问题向 Supervisor 咨询当前实例证据、失败诊断或迁移细节；\n输入 /new 新建对话，/model 临时切换模型，/setting 打开全局配置。"
                if zh
                else f"No messages in thread #{tid} yet.\nAsk Supervisor about diagnostics, tasks, or verification gates."
            )
            rendered.append(empty_hint, style="dim")
        else:
            for m in thread_msgs:
                role = str(m.get("role") or "user")
                state = str(m.get("state") or "completed")
                content = str(m.get("content") or "")
                atts = m.get("attachments") or []
                if role == "user":
                    rendered.append("▸ You", style="bold cyan")
                    if state in {"queued", "running"}:
                        rendered.append(f" ({state}…)", style="yellow")
                    rendered.append("\n")
                    for att in atts:
                        if isinstance(att, Mapping):
                            rendered.append(f"  [📎 {att.get('name')} ({att.get('mime_type')})]\n", style="dim cyan")
                    rendered.append(f"{content}\n\n", style="")
                else:
                    rendered.append("◆ Supervisor", style="bold green")
                    if state == "failed":
                        rendered.append(" [失败 / Failed]", style="bold red")
                    rendered.append("\n")
                    rendered.append(f"{content}\n\n", style="red" if state == "failed" else "")

        self.query_one("#sup-messages-view", Static).update(rendered)
        if was_near_bottom:
            self.call_after_refresh(scroll.scroll_end, animate=False)

    @on(Input.Changed, "#sup-input")
    def _on_input_changed(self, event: Input.Changed) -> None:
        self.session.current_draft = event.value
        val = event.value.lstrip()
        hints_box = self.query_one("#sup-slash-hints", Static)
        if val.startswith("/"):
            cmd_prefix = val.split()[0].lower()
            zh = self.language.startswith("zh")
            matched = [
                f" {cmd:<12} {desc_zh if zh else desc_en}"
                for cmd, desc_zh, desc_en in SLASH_COMMANDS_HELP
                if cmd.startswith(cmd_prefix)
            ]
            if matched:
                hints_box.display = True
                hints_box.update("\n".join(matched))
                return
        hints_box.display = False

    @on(Input.Submitted, "#sup-input")
    def _on_input_submitted(self, event: Input.Submitted) -> None:
        raw = event.value.strip()
        if not raw and not self.session.current_images:
            return
        if raw.startswith("/"):
            if self._handle_slash_command(raw):
                inp = self.query_one("#sup-input", Input)
                inp.value = ""
                self.session.current_draft = ""
                self.query_one("#sup-slash-hints").display = False
                return
        self._send_message(raw)

    def _handle_slash_command(self, raw: str) -> bool:
        parts = raw.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        zh = self.language.startswith("zh")

        if cmd == "/new":
            new_tid = self.session.start_new_thread()
            self._last_rendered_sig = ""
            self._render_all(force_scroll_bottom=True)
            self._notify_bar(f"✓ 已切换至新对话线程 #{new_tid}" if zh else f"✓ Started thread #{new_tid}")
            return True

        if cmd == "/threads":
            def _picked_thread(chosen: str | None) -> None:
                if not chosen:
                    return
                if chosen == "__new__":
                    self.session.start_new_thread()
                else:
                    self.session.active_thread_id = chosen
                inp = self.query_one("#sup-input", Input)
                inp.value = self.session.current_draft
                self._last_rendered_sig = ""
                self._render_all(force_scroll_bottom=True)

            self.app.push_screen(
                ThreadPickerModal(self.session.known_threads, self.session.active_thread_id, language=self.language),
                _picked_thread,
            )
            return True

        if cmd in {"/setting", "/settings", "/config"}:
            self.app.push_screen(
                SettingsScreen(
                    self.backend,
                    onboarding=False,
                    on_saved=lambda: self._render_all(force_scroll_bottom=False),
                )
            )
            return True

        if cmd == "/model":
            if arg:
                if arg.lower() in {"default", "reset", "clear"}:
                    self.session.current_model_override = None
                    self._notify_bar("✓ 已恢复跟随全局 Supervisor 模型")
                else:
                    sub = arg.split()
                    m_id = sub[0]
                    eff = sub[1] if len(sub) > 1 else "high"
                    self.session.current_model_override = {"model": m_id, "reasoning_effort": eff}
                    self._notify_bar(f"✓ 当前会话模型已临时切换为 {m_id} ({eff})")
                self._render_all(force_scroll_bottom=False)
                return True

            def _picked_model(res: dict[str, str] | str | None) -> None:
                if res is None:
                    return
                if res == "__clear__":
                    self.session.current_model_override = None
                    self._notify_bar("✓ 已恢复跟随全局 Supervisor 模型")
                elif isinstance(res, dict):
                    self.session.current_model_override = res
                    self._notify_bar(f"✓ 当前会话模型已临时切换为 {res['model']} ({res.get('reasoning_effort')})")
                self._render_all(force_scroll_bottom=False)

            self.app.push_screen(
                SessionModelModal(self.backend, current_override=self.session.current_model_override),
                _picked_model,
            )
            return True

        if cmd == "/wiki":
            self.app.push_screen(WikiDistillModal(self.backend, self.run_id))
            return True

        if cmd == "/rework":
            detail = self._get_run_detail()
            if detail:
                self.app.push_screen(
                    ReworkModal(self.backend, detail, preferred_target_hint=self.session.current_node),
                    lambda ok: self._request_refresh() if ok else None,
                )
            return True

        if cmd == "/attach":
            if not arg:
                self._notify_bar("用法: /attach <本地图片路径> 或 /attach @<阶段节点ID>")
                return True
            if arg.startswith("@"):
                self.session.current_node = arg[1:].strip() or None
                self._render_all()
                return True
            p = Path(arg).expanduser()
            if p.is_file() and not p.is_symlink():
                self.session.current_images.append(str(p))
                self._render_all()
                self._notify_bar(f"✓ 已附加图片: {p.name}")
            else:
                self.session.current_node = arg
                self._render_all()
                self._notify_bar(f"✓ 已绑定节点上下文: @{arg}")
            return True

        if cmd == "/clear":
            self.session.current_node = None
            self.session.current_images.clear()
            self.session.current_draft = ""
            self._render_all()
            self._notify_bar("✓ 已清除挂载上下文")
            return True

        if cmd == "/cancel":
            self._cancel_active_run()
            return True

        if cmd in {"/back", "/exit", "/quit"}:
            self.dismiss(None)
            return True

        return False

    @work(thread=True, exclusive=True, group="sup-cancel")
    def _cancel_active_run(self) -> None:
        try:
            self.backend.cancel_run(self.run_id)
            self._request_refresh()
            self.app.call_from_thread(self._notify_bar, "✓ 已发送停止迁移指令")
        except Exception as exc:
            self.app.call_from_thread(self._notify_bar, f"✗ {exc}")

    @work(thread=True, exclusive=True, group="sup-send")
    def _send_message(self, raw_text: str) -> None:
        tid = self.session.active_thread_id
        node = self.session.current_node
        imgs = list(self.session.current_images)
        override = self.session.current_model_override
        body_text = format_outgoing_message_with_node(raw_text, node)
        try:
            self.backend.send_chat(
                self.run_id,
                body_text,
                thread_id=tid,
                model_override=override,
                image_paths=imgs,
            )

            def _on_sent() -> None:
                inp = self.query_one("#sup-input", Input)
                inp.value = ""
                self.session.current_draft = ""
                self.session.current_images.clear()
                self._request_refresh()
                self._last_rendered_sig = ""
                self._render_all(force_scroll_bottom=True)

            self.app.call_from_thread(_on_sent)
        except Exception as exc:
            self.app.call_from_thread(self._notify_bar, f"✗ {exc}")

    def action_disarm_or_clear_hint(self) -> None:
        if time.monotonic() < self._ctrl_c_armed_until:
            self._ctrl_c_armed_until = 0.0
            self._update_footer()
            return
        self.query_one("#sup-slash-hints").display = False

    def handle_priority_ctrl_c(self) -> None:
        now = time.monotonic()
        if now < self._ctrl_c_armed_until:
            self._ctrl_c_armed_until = 0.0
            self.dismiss(None)
        else:
            self._ctrl_c_armed_until = now + 3.5
            self._update_footer()

    def on_key(self, event: events.Key) -> None:
        if event.key == "ctrl+c":
            event.prevent_default()
            event.stop()
            self.handle_priority_ctrl_c()
