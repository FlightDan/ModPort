"""Claude-CLI-style first-run Onboarding and `/setting` screen for ModPort TUI."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
import re
from typing import Any

from rich.text import Text
from textual import events, on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen, Screen
from textual.widget import Widget
from textual.widgets import (
    Button,
    DataTable,
    Input,
    Label as _TextualLabel,
    OptionList,
    Static as _TextualStatic,
    Switch,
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
from .terminal_io import edit_text_in_external_editor, format_billing_tsv, parse_billing_tsv

API_TYPES: tuple[tuple[str, str], ...] = (
    ("openai-compatible", "OpenAI Compatible (/v1/chat/completions)"),
    ("openai", "OpenAI Responses (/v1/responses)"),
    ("anthropic", "Anthropic Messages (/v1/messages)"),
)

CONTEXT_PRESETS: tuple[tuple[str, int, int], ...] = (
    ("100K", 100_000, 16_000),
    ("272K", 272_000, 32_000),
    ("1M", 1_000_000, 128_000),
)

EFFORT_PROFILES: tuple[tuple[str, list[str]], ...] = (
    ("none..xhigh", ["none", "low", "medium", "high", "xhigh"]),
    ("none..max", ["none", "low", "medium", "high", "xhigh", "max"]),
    ("low..high", ["low", "medium", "high"]),
    ("none only", ["none"]),
)

ROLE_DEFINITIONS: tuple[tuple[str, str, str, str | None], ...] = (
    ("planner", "规划与困难决策 (planner)", "Planner (Hard Decisions)", None),
    ("coder", "常规并行编码 (coder)", "Coder (Parallel Implementation)", None),
    ("default", "默认与其他任务 (default)", "Default & Other Stages", "coder"),
    ("subagent", "探索与子代理 (subagent)", "Subagents (Explore/General)", "coder"),
    ("contract_review", "契约与代码独立审查 (contract_review)", "Contract & Code Reviewer", "planner"),
    ("supervisor", "监督诊断与默认对话 (supervisor)", "Supervisor & Default Chat", "planner"),
    ("fallback", "全局备用模型 (fallback)", "Global Fallback Model", "none"),
)

_PROVIDER_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def _slugify_provider_id(raw: str, existing_ids: set[str]) -> str:
    cleaned = _PROVIDER_SLUG_RE.sub("-", raw.strip().lower()).strip("-_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"provider-{cleaned}" if cleaned else "provider"
    cleaned = cleaned[:40]
    if cleaned not in existing_ids:
        return cleaned
    idx = 2
    while f"{cleaned[:36]}-{idx}" in existing_ids:
        idx += 1
    return f"{cleaned[:36]}-{idx}"


def _canonical_model_ref(provider_id: str, model_id: str) -> str:
    if "/" in model_id and model_id.split("/", 1)[0] == provider_id:
        return model_id
    return f"{provider_id}/{model_id}"


class ModelDropdownModal(ModalScreen[str | None]):
    """Searchable dropdown modal for picking a fetched model or entering a custom model ID."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    DEFAULT_CSS = """
    ModelDropdownModal {
        align: center middle;
    }
    #model-picker-dialog {
        width: 78;
        max-width: 94%;
        height: 24;
        max-height: 86%;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    #model-picker-title {
        text-style: bold;
        color: $text;
        margin-bottom: 1;
    }
    #model-picker-filter {
        margin-bottom: 1;
    }
    #model-picker-list {
        height: 1fr;
    }
    """

    def __init__(
        self,
        candidates: Sequence[str],
        *,
        current: str = "",
        language: str = "zh-CN",
        title: str | None = None,
    ) -> None:
        super().__init__()
        self._candidates = list(dict.fromkeys(c.strip() for c in candidates if c and c.strip()))
        self._current = current.strip()
        self._language = language
        self._title_override = title
        self._option_values: list[str] = []

    def compose(self) -> ComposeResult:
        title = self._title_override or tr("model_picker.title", self._language)
        placeholder = (
            "输入模型名搜索过滤，或直接输入自定义模型 ID 按回车…"
            if self._language.startswith("zh")
            else "Filter models or type a custom model ID and press Enter…"
        )
        with Vertical(id="model-picker-dialog"):
            yield Label(title, id="model-picker-title")
            yield Input(value=self._current, placeholder=placeholder, id="model-picker-filter")
            yield OptionList(id="model-picker-list")

    def on_mount(self) -> None:
        self._rebuild_options(self._current)
        inp = self.query_one("#model-picker-filter", Input)
        inp.focus()
        inp.action_select_all()

    def _rebuild_options(self, query_text: str) -> None:
        opt_list = self.query_one("#model-picker-list", OptionList)
        opt_list.clear_options()
        self._option_values = []
        q = query_text.strip()
        q_lower = q.lower()

        matched = [c for c in self._candidates if not q_lower or q_lower in c.lower()]
        if not matched and self._candidates and q == self._current:
            matched = list(self._candidates)

        if q and q not in matched:
            custom_label = (
                f"[自定义名称] {q}" if self._language.startswith("zh") else f"[Custom ID] {q}"
            )
            opt_list.add_option(Option(Text(custom_label), id="opt-custom"))
            self._option_values.append(q)

        for idx, item in enumerate(matched[:150]):
            marker = " (当前)" if item == self._current and self._language.startswith("zh") else (
                " (current)" if item == self._current else ""
            )
            opt_list.add_option(Option(Text(f"{item}{marker}"), id=f"opt-{idx}"))
            self._option_values.append(item)

        if self._option_values:
            opt_list.highlighted = 0

    @on(Input.Changed, "#model-picker-filter")
    def _on_filter_changed(self, event: Input.Changed) -> None:
        self._rebuild_options(event.value)

    def on_key(self, event: events.Key) -> None:
        opt_list = self.query_one("#model-picker-list", OptionList)
        if event.key == "down":
            event.prevent_default()
            event.stop()
            opt_list.action_cursor_down()
        elif event.key == "up":
            event.prevent_default()
            event.stop()
            opt_list.action_cursor_up()
        elif event.key == "enter":
            event.prevent_default()
            event.stop()
            self._confirm_highlighted()

    def _confirm_highlighted(self) -> None:
        opt_list = self.query_one("#model-picker-list", OptionList)
        idx = opt_list.highlighted
        if idx is not None and 0 <= idx < len(self._option_values):
            self.dismiss(self._option_values[idx])
            return
        typed = self.query_one("#model-picker-filter", Input).value.strip()
        self.dismiss(typed or None)

    @on(OptionList.OptionSelected, "#model-picker-list")
    def _on_option_selected(self, event: OptionList.OptionSelected) -> None:
        idx = event.option_index
        if 0 <= idx < len(self._option_values):
            self.dismiss(self._option_values[idx])

    def action_cancel(self) -> None:
        self.dismiss(None)


class CycleSelectorRow(Widget):
    """Keyboard-first focusable selector row supporting Left/Right cycling and Enter action."""

    can_focus = True

    DEFAULT_CSS = """
    CycleSelectorRow {
        height: 1;
        padding: 0 1;
        color: $text;
    }
    CycleSelectorRow:focus {
        background: $accent 22%;
        color: $text;
        text-style: bold;
    }
    """

    class Changed(Message):
        def __init__(self, sender: "CycleSelectorRow", row_id: str, index: int, value: str) -> None:
            super().__init__()
            self._sender = sender
            self.row_id = row_id
            self.index = index
            self.value = value

        @property
        def control(self) -> "CycleSelectorRow":
            return self._sender

    class Activated(Message):
        def __init__(self, sender: "CycleSelectorRow", row_id: str, value: str) -> None:
            super().__init__()
            self._sender = sender
            self.row_id = row_id
            self.value = value

        @property
        def control(self) -> "CycleSelectorRow":
            return self._sender

    class ExtraKey(Message):
        def __init__(self, sender: "CycleSelectorRow", row_id: str, key: str) -> None:
            super().__init__()
            self._sender = sender
            self.row_id = row_id
            self.key = key

        @property
        def control(self) -> "CycleSelectorRow":
            return self._sender

    def __init__(
        self,
        label: str,
        options: Sequence[tuple[str, str]],
        *,
        value: str | None = None,
        hint: str = "",
        row_id: str,
        extra_keys: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(id=row_id)
        self.row_label = label
        self._options: list[tuple[str, str]] = list(options) or [("", "—")]
        self.hint = hint
        self.row_id = row_id
        self._extra_keys = extra_keys
        self._index = 0
        if value is not None:
            self.set_value(value, emit=False)

    @property
    def current_value(self) -> str:
        if not self._options:
            return ""
        return self._options[self._index % len(self._options)][0]

    @property
    def current_display(self) -> str:
        if not self._options:
            return "—"
        return self._options[self._index % len(self._options)][1]

    def set_options(self, options: Sequence[tuple[str, str]], *, value: str | None = None) -> None:
        target = value if value is not None else self.current_value
        self._options = list(options) or [("", "—")]
        self.set_value(target, emit=False)
        self.refresh()

    def set_value(self, value: str, *, emit: bool = False) -> None:
        for idx, (val, _) in enumerate(self._options):
            if val == value:
                self._index = idx
                self.refresh()
                if emit:
                    self.post_message(self.Changed(self, self.row_id, self._index, val))
                return
        self._index = 0
        self.refresh()

    def render(self) -> Text:
        pointer = "▸ " if self.has_focus else "  "
        text = Text()
        text.append(pointer, style="bold cyan" if self.has_focus else "dim")
        text.append(f"{self.row_label:<28} ", style="bold" if self.has_focus else "")
        text.append("◀ ", style="cyan" if self.has_focus else "dim")
        text.append(self.current_display, style="bold yellow" if self.has_focus else "green")
        text.append(" ▶", style="cyan" if self.has_focus else "dim")
        if self.hint:
            text.append(f"   {self.hint}", style="dim")
        return text

    def on_key(self, event: events.Key) -> None:
        if event.key == "left":
            event.prevent_default()
            event.stop()
            if self._options:
                self._index = (self._index - 1) % len(self._options)
                self.refresh()
                self.post_message(self.Changed(self, self.row_id, self._index, self.current_value))
        elif event.key == "right":
            event.prevent_default()
            event.stop()
            if self._options:
                self._index = (self._index + 1) % len(self._options)
                self.refresh()
                self.post_message(self.Changed(self, self.row_id, self._index, self.current_value))
        elif event.key == "enter":
            event.prevent_default()
            event.stop()
            self.post_message(self.Activated(self, self.row_id, self.current_value))
        elif event.key in self._extra_keys:
            event.prevent_default()
            event.stop()
            self.post_message(self.ExtraKey(self, self.row_id, event.key))


class ActionRow(Widget):
    """Compact keyboard-friendly single-line action item (like `[↻ Fetch models]` or `[+ Add new model]`)."""

    can_focus = True

    DEFAULT_CSS = """
    ActionRow {
        height: 1;
        padding: 0 1;
        color: $accent;
    }
    ActionRow:focus {
        background: $accent 26%;
        color: $text;
        text-style: bold;
    }
    """

    class Triggered(Message):
        def __init__(self, sender: "ActionRow", action_id: str) -> None:
            super().__init__()
            self._sender = sender
            self.action_id = action_id

        @property
        def control(self) -> "ActionRow":
            return self._sender

    def __init__(self, label: str, *, action_id: str, status_text: str = "") -> None:
        super().__init__(id=action_id)
        self.action_id = action_id
        self.label_text = label
        self.status_text = status_text

    def set_status(self, status_text: str) -> None:
        self.status_text = status_text
        self.refresh()

    def render(self) -> Text:
        pointer = "▸ " if self.has_focus else "  "
        t = Text()
        t.append(pointer, style="bold cyan" if self.has_focus else "dim")
        t.append(f"[{self.label_text}]", style="bold cyan" if self.has_focus else "cyan")
        if self.status_text:
            t.append(f"  {self.status_text}", style="green" if "✓" in self.status_text else "yellow")
        return t

    def on_key(self, event: events.Key) -> None:
        if event.key in {"enter", "space"}:
            event.prevent_default()
            event.stop()
            self.post_message(self.Triggered(self, self.action_id))

    def on_click(self) -> None:
        self.focus()
        self.post_message(self.Triggered(self, self.action_id))


class ModelItemRow(Widget):
    """Focusable row for a single model inside a Provider: Left/Right cycles model name, Enter opens dropdown."""

    can_focus = True

    DEFAULT_CSS = """
    ModelItemRow {
        height: 1;
        padding: 0 1;
    }
    ModelItemRow:focus {
        background: $accent 24%;
        text-style: bold;
    }
    """

    class Updated(Message):
        def __init__(self, sender: "ModelItemRow", index: int, spec: dict[str, Any]) -> None:
            super().__init__()
            self._sender = sender
            self.index = index
            self.spec = spec

        @property
        def control(self) -> "ModelItemRow":
            return self._sender

    class OpenPicker(Message):
        def __init__(self, sender: "ModelItemRow", index: int) -> None:
            super().__init__()
            self._sender = sender
            self.index = index

        @property
        def control(self) -> "ModelItemRow":
            return self._sender

    class Removed(Message):
        def __init__(self, sender: "ModelItemRow", index: int) -> None:
            super().__init__()
            self._sender = sender
            self.index = index

        @property
        def control(self) -> "ModelItemRow":
            return self._sender

    def __init__(
        self,
        index: int,
        spec: Mapping[str, Any],
        candidates: Sequence[str],
        *,
        language: str = "zh-CN",
    ) -> None:
        super().__init__()
        self.model_index = index
        self.spec: dict[str, Any] = {
            "id": str(spec.get("id") or "gpt-5.4"),
            "context_window": int(spec.get("context_window") or 272_000),
            "max_output_tokens": int(spec.get("max_output_tokens") or 32_000),
            "reasoning_efforts": list(spec.get("reasoning_efforts") or ["none", "low", "medium", "high", "xhigh"]),
            "off_peak_pricing": bool(spec.get("off_peak_pricing", False)),
        }
        self.candidates = list(dict.fromkeys([self.spec["id"], *candidates]))
        self.language = language

    def _ctx_label(self) -> str:
        cw = int(self.spec["context_window"])
        for label, val, _ in CONTEXT_PRESETS:
            if cw == val:
                return label
        if cw >= 1_000_000:
            return f"{cw // 1_000_000}M"
        return f"{cw // 1000}K"

    def render(self) -> Text:
        pointer = "▸ " if self.has_focus else "  "
        effs = ",".join(self.spec["reasoning_efforts"][:4])
        if len(self.spec["reasoning_efforts"]) > 4:
            effs += f"+{len(self.spec['reasoning_efforts']) - 4}"
        hint = (
            "Enter 下拉查找 │ c 切上下文 │ e 切推理档 │ x 删除"
            if self.language.startswith("zh")
            else "Enter search │ c ctx │ e efforts │ x del"
        )
        t = Text()
        t.append(pointer, style="bold cyan" if self.has_focus else "dim")
        t.append(f"Model #{self.model_index + 1}: ", style="bold" if self.has_focus else "")
        t.append("◀ ", style="cyan" if self.has_focus else "dim")
        t.append(f"{self.spec['id']}", style="bold yellow" if self.has_focus else "green")
        t.append(" ▶", style="cyan" if self.has_focus else "dim")
        t.append(f"  [Ctx: {self._ctx_label()}]  [Effort: {effs}]", style="cyan")
        if self.has_focus:
            t.append(f"  ({hint})", style="dim")
        return t

    def on_key(self, event: events.Key) -> None:
        pool = list(dict.fromkeys([c for c in self.candidates if c] or [self.spec["id"]]))
        if event.key in {"left", "right"} and pool:
            event.prevent_default()
            event.stop()
            cur_idx = pool.index(self.spec["id"]) if self.spec["id"] in pool else 0
            delta = -1 if event.key == "left" else 1
            self.spec["id"] = pool[(cur_idx + delta) % len(pool)]
            self.refresh()
            self.post_message(self.Updated(self, self.model_index, dict(self.spec)))
        elif event.key == "enter":
            event.prevent_default()
            event.stop()
            self.post_message(self.OpenPicker(self, self.model_index))
        elif event.key == "c":
            event.prevent_default()
            event.stop()
            cur_cw = int(self.spec["context_window"])
            preset_idx = next(
                (i for i, (_, val, _) in enumerate(CONTEXT_PRESETS) if val == cur_cw),
                0,
            )
            _, next_cw, next_out = CONTEXT_PRESETS[(preset_idx + 1) % len(CONTEXT_PRESETS)]
            self.spec["context_window"] = next_cw
            self.spec["max_output_tokens"] = next_out
            self.refresh()
            self.post_message(self.Updated(self, self.model_index, dict(self.spec)))
        elif event.key == "e":
            event.prevent_default()
            event.stop()
            cur_effs = list(self.spec["reasoning_efforts"])
            p_idx = next(
                (i for i, (_, prof) in enumerate(EFFORT_PROFILES) if prof == cur_effs),
                0,
            )
            _, next_prof = EFFORT_PROFILES[(p_idx + 1) % len(EFFORT_PROFILES)]
            self.spec["reasoning_efforts"] = list(next_prof)
            self.refresh()
            self.post_message(self.Updated(self, self.model_index, dict(self.spec)))
        elif event.key in {"x", "delete"}:
            event.prevent_default()
            event.stop()
            self.post_message(self.Removed(self, self.model_index))


class SettingsScreen(Screen[bool]):
    """Unified Onboarding & `/setting` Screen supporting Up/Down/Left/Right keyboard config."""

    BINDINGS = [
        Binding("escape", "close_or_cancel", "Back", show=False),
        Binding("ctrl+s", "save_all", "Save", show=False),
    ]

    DEFAULT_CSS = """
    SettingsScreen {
        background: $background;
    }
    #settings-header {
        dock: top;
        height: 3;
        padding: 0 2;
        background: $panel;
        border-bottom: solid $primary 40%;
    }
    #settings-title {
        text-style: bold;
        color: $accent;
    }
    #settings-subtitle {
        color: $text-muted;
    }
    #settings-body {
        height: 1fr;
        padding: 0 2;
    }
    .section-title {
        margin-top: 1;
        text-style: bold;
        color: $accent;
    }
    .field-row {
        height: 3;
        align: left middle;
    }
    .field-label {
        width: 24;
        padding-top: 1;
        color: $text-muted;
    }
    .field-input {
        width: 1fr;
    }
    #models-container {
        height: auto;
        margin: 0 0 1 0;
        padding: 0 1;
        border-left: thick $accent 45%;
    }
    #roles-container {
        height: auto;
        margin: 1 0;
        padding: 0 1;
        border-left: thick $primary 45%;
    }
    #billing-table {
        height: 14;
        margin-top: 1;
    }
    #env-checks-box {
        height: auto;
        margin: 1 0;
        padding: 1;
        border: round $primary 40%;
    }
    #settings-footer {
        dock: bottom;
        height: 3;
        padding: 0 2;
        background: $panel;
        border-top: solid $primary 40%;
        align: left middle;
    }
    #settings-status {
        width: 1fr;
        color: $warning;
    }
    """

    def __init__(
        self,
        backend: TuiBackend,
        *,
        onboarding: bool = False,
        initial_tab: str = "tab-providers",
        on_saved: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.onboarding = onboarding
        self.initial_tab = initial_tab
        self._on_saved_cb = on_saved
        self.language = backend.language

        raw = backend.get_model_settings()
        self.providers: list[dict[str, Any]] = deepcopy(raw.get("providers") or [])
        if not self.providers:
            self.providers = [
                {
                    "id": "openai",
                    "name": "OpenAI",
                    "api_type": "openai-compatible",
                    "base_url": "https://api.openai.com/v1",
                    "models": [
                        {
                            "id": "gpt-5.4",
                            "context_window": 272_000,
                            "max_output_tokens": 32_000,
                            "reasoning_efforts": ["none", "low", "medium", "high", "xhigh"],
                        }
                    ],
                    "api_key_configured": False,
                }
            ]
        self.active_provider_idx = 0
        self.pending_api_keys: dict[str, str] = {}
        self.probed_models: dict[str, list[str]] = {}
        self.model_config: dict[str, Any] = deepcopy(
            raw.get("model_config")
            or {
                "default": {"model": "openai/gpt-5.4", "reasoning_effort": "medium"},
                "roles": {},
                "stages": {},
            }
        )
        self.unlimited_budget: bool = bool(raw.get("unlimited_budget", False))
        self.billing: dict[str, Any] = deepcopy(raw.get("billing") or {})
        self.preferences: dict[str, Any] = deepcopy(raw.get("preferences") or {})
        self._explicit_role_overrides: set[str] = set()
        self._normalize_initial_role_inheritance()
        self._default_inherits_coder: bool = self._detect_default_inherits_coder()
        self._java_poll_timer: Any = None

    def _normalize_initial_role_inheritance(self) -> None:
        roles = dict(self.model_config.get("roles") or {})
        if self.onboarding:
            for inherited_key in ("subagent", "contract_review", "supervisor"):
                roles.pop(inherited_key, None)
            if isinstance(roles.get("coder"), Mapping):
                self.model_config["default"] = deepcopy(roles["coder"])
            self.model_config["roles"] = roles
            return
        for role_key, _, _, inherit_from in ROLE_DEFINITIONS:
            if inherit_from not in {"coder", "planner"} or role_key == "default":
                continue
            if role_key in roles:
                parent_sel = roles.get(inherit_from) or self.model_config.get("default") or {}
                cur_sel = roles[role_key]
                if (
                    isinstance(cur_sel, Mapping)
                    and isinstance(parent_sel, Mapping)
                    and cur_sel.get("model") == parent_sel.get("model")
                    and cur_sel.get("reasoning_effort") == parent_sel.get("reasoning_effort")
                ):
                    roles.pop(role_key, None)
                else:
                    self._explicit_role_overrides.add(role_key)
        self.model_config["roles"] = roles

    def _detect_default_inherits_coder(self) -> bool:
        roles = self.model_config.get("roles") or {}
        coder = roles.get("coder")
        default_sel = self.model_config.get("default") or {}
        if not isinstance(coder, Mapping):
            return True
        return (
            coder.get("model") == default_sel.get("model")
            and coder.get("reasoning_effort") == default_sel.get("reasoning_effort")
        )

    @property
    def current_provider(self) -> dict[str, Any]:
        self.active_provider_idx = max(0, min(self.active_provider_idx, len(self.providers) - 1))
        return self.providers[self.active_provider_idx]

    def compose(self) -> ComposeResult:
        zh = self.language.startswith("zh")
        title_key = "onboarding.welcome" if self.onboarding else "settings.title"
        with Vertical(id="settings-header"):
            yield Label(tr(title_key, self.language), id="settings-title")
            yield Label(tr("onboarding.subtitle", self.language), id="settings-subtitle")

        with Vertical(id="settings-body"):
            with TabbedContent(initial=self.initial_tab, id="settings-tabs"):
                with TabPane(tr("settings.tab_providers", self.language), id="tab-providers"):
                    with VerticalScroll(id="providers-scroll"):
                        yield CycleSelectorRow(
                            "当前 API 连接" if zh else "Active API Provider",
                            self._provider_options(),
                            value=self.current_provider["id"],
                            hint=("←/→ 切换连接" if zh else "←/→ switch"),
                            row_id="row-provider-select",
                        )
                        yield ActionRow(
                            tr("settings.add_provider_btn", self.language),
                            action_id="act-add-provider",
                        )
                        yield ActionRow(
                            tr("settings.remove_provider_btn", self.language),
                            action_id="act-remove-provider",
                        )
                        yield CycleSelectorRow(
                            "接口协议 (Protocol)" if zh else "API Protocol",
                            API_TYPES,
                            value=str(self.current_provider.get("api_type") or "openai-compatible"),
                            hint=("←/→ 切换协议" if zh else "←/→ cycle"),
                            row_id="row-api-type",
                        )
                        with Horizontal(classes="field-row"):
                            yield Label("显示名称 (Name)" if zh else "Display Name", classes="field-label")
                            yield Input(
                                value=str(self.current_provider.get("name") or ""),
                                placeholder="OpenAI / DeepSeek / OpenRouter",
                                id="inp-provider-name",
                                classes="field-input",
                            )
                        with Horizontal(classes="field-row"):
                            yield Label("API 地址 (Base URL)" if zh else "API Base URL", classes="field-label")
                            yield Input(
                                value=str(self.current_provider.get("base_url") or ""),
                                placeholder="https://api.openai.com/v1",
                                id="inp-base-url",
                                classes="field-input",
                            )
                        with Horizontal(classes="field-row"):
                            yield Label("API 密钥 (API Key)" if zh else "API Key", classes="field-label")
                            yield Input(
                                value="",
                                password=True,
                                placeholder=self._api_key_placeholder(),
                                id="inp-api-key",
                                classes="field-input",
                            )
                        yield ActionRow(
                            tr("settings.probe_btn", self.language),
                            action_id="act-probe-models",
                        )
                        yield Label(
                            "已配置模型列表 (↑/↓ 选行 · ←/→ 切名称 · Enter 下拉搜索 · c 切上下文 · e 切推理档)"
                            if zh
                            else "Configured Models (↑/↓ move · ←/→ cycle ID · Enter dropdown · c ctx · e effort)",
                            classes="section-title",
                        )
                        yield Vertical(id="models-container")
                        yield ActionRow(
                            tr("settings.add_model_btn", self.language),
                            action_id="act-add-model",
                        )

                        if self.onboarding:
                            yield Label(
                                "Agent 角色模型分配 (←/→ 切换模型与默认跟随 · [/] 切推理强度)"
                                if zh
                                else "Agent Role Assignment (←/→ model/follow · [/] reasoning effort)",
                                classes="section-title",
                            )
                            yield Vertical(id="onboarding-roles-container")

                        yield ActionRow(
                            tr("settings.save_btn", self.language),
                            action_id="act-save-settings",
                        )

                with TabPane(tr("settings.tab_roles", self.language), id="tab-roles"):
                    with VerticalScroll(id="roles-scroll"):
                        yield Label(
                            "↑/↓ 选择 Agent 角色 │ ←/→ 切换模型（支持默认跟随其他 Agent） │ [ / ] 切换推理强度 │ Enter 搜索模型"
                            if zh
                            else "↑/↓ Select Role │ ←/→ Switch Model (supports following another Agent) │ [ / ] Effort │ Enter Search",
                            classes="section-title",
                        )
                        yield Vertical(id="roles-container")
                        yield ActionRow(
                            tr("settings.save_btn", self.language),
                            action_id="act-save-roles",
                        )

                with TabPane(tr("settings.tab_billing", self.language), id="tab-billing"):
                    with VerticalScroll(id="billing-scroll"):
                        yield ActionRow(
                            "↻ 自动拉取已配置模型单价与阶梯定价" if zh else "↻ Auto-fetch Model & Tiered Prices",
                            action_id="act-fetch-prices",
                        )
                        yield ActionRow(
                            "✎ 在 nano / $EDITOR 中以 Tab 对齐文本表批量编辑单价与阶梯"
                            if zh
                            else "✎ Bulk-edit Tiered Prices as Tab-Aligned Text in nano / $EDITOR",
                            action_id="act-edit-billing-tsv",
                        )
                        yield CycleSelectorRow(
                            "计费币种 (Currency)" if zh else "Billing Currency",
                            [("USD", "USD ($)"), ("CNY", "CNY (¥)")],
                            value=str(self.billing.get("currency") or "USD"),
                            row_id="row-billing-currency",
                        )
                        yield CycleSelectorRow(
                            "全局无限预算开关" if zh else "Global Unlimited Budget",
                            [("false", "关闭 (遵守预算上限)" if zh else "Off (Enforce caps)"), ("true", "开启 (解除总时长/Token 上限)" if zh else "On (Unlimited time/tokens)")],
                            value="true" if self.unlimited_budget else "false",
                            row_id="row-unlimited-budget",
                        )
                        with Horizontal(classes="field-row"):
                            yield Label("默认时长上限 (小时)" if zh else "Default Max Hours", classes="field-label")
                            yield Input(
                                value=str(self.billing.get("default_max_hours") or 4.0),
                                id="inp-default-hours",
                                classes="field-input",
                            )
                        with Horizontal(classes="field-row"):
                            yield Label("默认 Token 上限" if zh else "Default Max Tokens", classes="field-label")
                            yield Input(
                                value=str(self.billing.get("default_max_tokens") or 5_000_000),
                                id="inp-default-tokens",
                                classes="field-input",
                            )
                        yield DataTable(id="billing-table")
                        yield ActionRow(
                            "✓ 保存计费与预算配置" if zh else "✓ Save Billing & Budget Settings",
                            action_id="act-save-billing",
                        )

                with TabPane(tr("settings.tab_env", self.language), id="tab-env"):
                    with VerticalScroll(id="env-scroll"):
                        yield ActionRow(
                            "↻ 重新检测运行环境" if zh else "↻ Re-check Environment",
                            action_id="act-check-env",
                        )
                        yield ActionRow(
                            "⬇ 一键下载并配置便携 JDK (ModPort 私有)" if zh else "⬇ Auto-Download & Configure Portable JDK",
                            action_id="act-install-jdk",
                        )
                        yield ActionRow(
                            "⬇ 一键下载并配置便携 Git (ModPort 私有)" if zh else "⬇ Auto-Download & Configure Portable Git",
                            action_id="act-install-git",
                        )
                        yield ActionRow(
                            "↻ 更新社区迁移 Wiki 知识包缓存" if zh else "↻ Refresh Community Wiki Knowledge Cache",
                            action_id="act-refresh-wiki",
                        )
                        yield CycleSelectorRow(
                            "界面语言 (Language)" if zh else "UI Language",
                            [("zh-CN", "简体中文"), ("en", "English")],
                            value="zh-CN" if zh else "en",
                            row_id="row-ui-language",
                        )
                        yield Static("", id="env-checks-box")

        with Horizontal(id="settings-footer"):
            yield Label("", id="settings-status")
            yield Button(tr("settings.save_btn", self.language), variant="primary", id="btn-footer-save")
            if not self.onboarding:
                yield Button(tr("settings.cancel_btn", self.language), id="btn-footer-back")

    def on_mount(self) -> None:
        self._mount_model_rows()
        self._mount_role_rows()
        self._refresh_billing_table()
        self._refresh_env_checks()
        self._java_poll_timer = self.set_interval(1.0, self._poll_java_status_if_active)
        self._git_poll_timer = self.set_interval(1.0, self._poll_git_status_if_active)
        first = self.query_one("#inp-base-url", Input) if self.onboarding else self.query_one("#row-provider-select", CycleSelectorRow)
        first.focus()

    def on_unmount(self) -> None:
        if self._java_poll_timer is not None:
            self._java_poll_timer.stop()

    def _set_status(self, message: str) -> None:
        self.query_one("#settings-status", Label).update(message)

    def _provider_options(self) -> list[tuple[str, str]]:
        return [
            (str(p["id"]), f"{p.get('name') or p['id']} ({p['id']})")
            for p in self.providers
        ]

    def _api_key_placeholder(self) -> str:
        p = self.current_provider
        pid = str(p["id"])
        zh = self.language.startswith("zh")
        if self.pending_api_keys.get(pid):
            return "已填写新密钥 (留空则清除本次未保存输入)" if zh else "New key staged"
        if p.get("api_key_configured"):
            return "已保存密钥 (留空保持不变)" if zh else "Saved key configured (leave blank to keep)"
        return "sk-... (本机无鉴权服务可留空)" if zh else "sk-... (optional for localhost)"

    def _sync_current_provider_inputs(self) -> None:
        p = self.current_provider
        pid = str(p["id"])
        name_val = self.query_one("#inp-provider-name", Input).value.strip()
        url_val = self.query_one("#inp-base-url", Input).value.strip()
        key_val = self.query_one("#inp-api-key", Input).value.strip()
        if name_val:
            p["name"] = name_val
        if url_val:
            p["base_url"] = url_val
        if key_val:
            self.pending_api_keys[pid] = key_val

    def _load_provider_into_inputs(self) -> None:
        p = self.current_provider
        pid = str(p["id"])
        self.query_one("#row-provider-select", CycleSelectorRow).set_options(
            self._provider_options(),
            value=pid,
        )
        self.query_one("#row-api-type", CycleSelectorRow).set_value(
            str(p.get("api_type") or "openai-compatible"),
            emit=False,
        )
        self.query_one("#inp-provider-name", Input).value = str(p.get("name") or pid)
        self.query_one("#inp-base-url", Input).value = str(p.get("base_url") or "")
        key_inp = self.query_one("#inp-api-key", Input)
        key_inp.value = self.pending_api_keys.get(pid, "")
        key_inp.placeholder = self._api_key_placeholder()
        self._mount_model_rows()

    def _candidates_for_current_provider(self) -> list[str]:
        pid = str(self.current_provider["id"])
        probed = self.probed_models.get(pid, [])
        configured = [str(m.get("id") or "") for m in (self.current_provider.get("models") or [])]
        return list(dict.fromkeys([*probed, *configured]))

    def _mount_model_rows(self) -> None:
        container = self.query_one("#models-container", Vertical)
        candidates = self._candidates_for_current_provider()
        models = self.current_provider.setdefault("models", [])
        existing_rows = [child for child in container.children if isinstance(child, ModelItemRow)]
        if len(existing_rows) == len(models):
            for idx, (row, spec) in enumerate(zip(existing_rows, models)):
                row.model_index = idx
                row.spec = {
                    "id": str(spec.get("id") or "gpt-5.4"),
                    "context_window": int(spec.get("context_window") or 272_000),
                    "max_output_tokens": int(spec.get("max_output_tokens") or 32_000),
                    "reasoning_efforts": list(spec.get("reasoning_efforts") or ["none", "low", "medium", "high", "xhigh"]),
                    "off_peak_pricing": bool(spec.get("off_peak_pricing", False)),
                }
                row.candidates = list(dict.fromkeys([row.spec["id"], *candidates]))
                row.refresh()
            return
        container.remove_children()
        for idx, spec in enumerate(models):
            container.mount(
                ModelItemRow(idx, spec, candidates, language=self.language)
            )

    def _ensure_valid_policy_against_catalog(self) -> None:
        catalog = build_model_catalog(self.providers)
        if not catalog:
            return
        valid_ids = {entry["id"] for entry in catalog}
        efforts_map = {entry["id"]: entry["efforts"] for entry in catalog}
        first_entry = catalog[0]

        def _fix_sel(sel: dict[str, Any]) -> dict[str, Any]:
            mid = str(sel.get("model") or "")
            if mid not in valid_ids:
                tail = mid.split("/", 1)[-1] if "/" in mid else mid
                matched = next((e["id"] for e in catalog if e["model_id"] == tail), first_entry["id"])
                mid = matched
            allowed = efforts_map.get(mid) or ["none"]
            eff = str(sel.get("reasoning_effort") or allowed[0])
            if eff not in allowed:
                eff = "high" if "high" in allowed else ("medium" if "medium" in allowed else allowed[0])
            out: dict[str, Any] = {"model": mid, "reasoning_effort": eff}
            fb = sel.get("fallback")
            if isinstance(fb, Mapping) and str(fb.get("model") or "") in valid_ids:
                fb_m = str(fb["model"])
                fb_allowed = efforts_map.get(fb_m) or ["none"]
                fb_e = str(fb.get("reasoning_effort") or fb_allowed[0])
                if fb_e not in fb_allowed:
                    fb_e = fb_allowed[0]
                if not (fb_m == mid and fb_e == eff):
                    out["fallback"] = {"model": fb_m, "reasoning_effort": fb_e}
            return out

        self.model_config["default"] = _fix_sel(dict(self.model_config.get("default") or {}))
        roles = dict(self.model_config.get("roles") or {})
        for rk in list(roles):
            if isinstance(roles[rk], Mapping):
                roles[rk] = _fix_sel(dict(roles[rk]))
        if self._default_inherits_coder and isinstance(roles.get("coder"), Mapping):
            self.model_config["default"] = deepcopy(roles["coder"])
        self.model_config["roles"] = roles

    def _effective_role_selection(self, role_key: str) -> dict[str, Any]:
        roles = self.model_config.get("roles") or {}
        if role_key == "default":
            return dict(self.model_config.get("default") or {})
        if isinstance(roles.get(role_key), Mapping):
            return dict(roles[role_key])
        if role_key == "subagent":
            return dict(roles.get("coder") or self.model_config.get("default") or {})
        if role_key in {"contract_review", "supervisor"}:
            return dict(roles.get("planner") or self.model_config.get("default") or {})
        return dict(self.model_config.get("default") or {})

    def _active_global_fallback(self) -> dict[str, str] | None:
        for sel in [self.model_config.get("default"), *(self.model_config.get("roles") or {}).values()]:
            if isinstance(sel, Mapping) and isinstance(sel.get("fallback"), Mapping):
                fb = sel["fallback"]
                if fb.get("model"):
                    return {
                        "model": str(fb["model"]),
                        "reasoning_effort": str(fb.get("reasoning_effort") or "none"),
                    }
        return None

    def _role_options_and_value(self, role_key: str, inherit_from: str | None) -> tuple[list[tuple[str, str]], str]:
        zh = self.language.startswith("zh")
        catalog = build_model_catalog(self.providers)
        roles = self.model_config.get("roles") or {}
        opts: list[tuple[str, str]] = []

        if role_key == "fallback":
            opts.append(("__none__", "不启用备用模型" if zh else "Disabled (No Fallback)"))
            fb = self._active_global_fallback()
            for entry in catalog:
                eff = (fb or {}).get("reasoning_effort") if fb and fb["model"] == entry["id"] else entry["efforts"][0]
                opts.append((entry["id"], f"{entry['id']}  [effort: {eff}]"))
            cur_val = fb["model"] if fb else "__none__"
            return opts, cur_val

        if inherit_from == "coder":
            coder_sel = self._effective_role_selection("coder")
            opts.append(
                (
                    "__inherit_coder__",
                    tr("roles.inherit_coder", self.language, model=f"{coder_sel.get('model')} · {coder_sel.get('reasoning_effort')}"),
                )
            )
        elif inherit_from == "planner":
            planner_sel = self._effective_role_selection("planner")
            opts.append(
                (
                    "__inherit_planner__",
                    tr("roles.inherit_planner", self.language, model=f"{planner_sel.get('model')} · {planner_sel.get('reasoning_effort')}"),
                )
            )

        cur_sel = self._effective_role_selection(role_key)
        for entry in catalog:
            eff = (
                cur_sel.get("reasoning_effort")
                if cur_sel.get("model") == entry["id"] and cur_sel.get("reasoning_effort") in entry["efforts"]
                else ("high" if role_key == "planner" and "high" in entry["efforts"] else entry["efforts"][0])
            )
            opts.append((entry["id"], f"{entry['id']}  [effort: {eff}]"))

        if role_key == "default" and self._default_inherits_coder:
            return opts, "__inherit_coder__"
        if (
            inherit_from in {"coder", "planner"}
            and role_key != "default"
            and role_key not in roles
            and role_key not in self._explicit_role_overrides
        ):
            return opts, f"__inherit_{inherit_from}__"
        return opts, str(cur_sel.get("model") or (catalog[0]["id"] if catalog else ""))

    def _mount_role_rows(self) -> None:
        self._ensure_valid_policy_against_catalog()
        zh = self.language.startswith("zh")
        targets: list[tuple[Vertical, str]] = [
            (self.query_one("#roles-container", Vertical), "role-main"),
        ]
        if self.onboarding:
            targets.append((self.query_one("#onboarding-roles-container", Vertical), "role-onb"))

        for container, prefix in targets:
            container.remove_children()
            defs = ROLE_DEFINITIONS if prefix == "role-main" else ROLE_DEFINITIONS[:4]
            for role_key, label_zh, label_en, inherit_from in defs:
                opts, cur_val = self._role_options_and_value(role_key, inherit_from)
                container.mount(
                    CycleSelectorRow(
                        label_zh if zh else label_en,
                        opts,
                        value=cur_val,
                        hint=("[ / ] 切强度" if zh else "[ / ] effort"),
                        row_id=f"{prefix}-{role_key}",
                        extra_keys=frozenset({"bracketleft", "bracketright", " left_square_bracket", "right_square_bracket", "[", "]"}),
                    )
                )

    def _refresh_role_row_options(self) -> None:
        self._ensure_valid_policy_against_catalog()
        prefixes = ["role-main", *(["role-onb"] if self.onboarding else [])]
        for prefix in prefixes:
            defs = ROLE_DEFINITIONS if prefix == "role-main" else ROLE_DEFINITIONS[:4]
            for role_key, _, _, inherit_from in defs:
                matches = self.query(f"#{prefix}-{role_key}")
                if not matches:
                    continue
                row = matches.first(CycleSelectorRow)
                opts, cur_val = self._role_options_and_value(role_key, inherit_from)
                row.set_options(opts, value=cur_val)

    def _apply_role_value(self, role_key: str, selected_val: str, *, cycle_effort_delta: int = 0) -> None:
        catalog = build_model_catalog(self.providers)
        if not catalog:
            return
        cat_map = {e["id"]: e for e in catalog}
        roles = dict(self.model_config.setdefault("roles", {}))

        if role_key == "fallback":
            if selected_val == "__none__":
                fb_obj = None
            else:
                entry = cat_map.get(selected_val, catalog[0])
                cur_fb = self._active_global_fallback()
                efforts = entry["efforts"]
                cur_eff = (cur_fb or {}).get("reasoning_effort") if cur_fb and cur_fb["model"] == entry["id"] else efforts[0]
                if cur_eff not in efforts:
                    cur_eff = efforts[0]
                if cycle_effort_delta and efforts:
                    cur_eff = efforts[(efforts.index(cur_eff) + cycle_effort_delta) % len(efforts)]
                fb_obj = {"model": entry["id"], "reasoning_effort": cur_eff}

            def _patch_fb(sel: dict[str, Any]) -> dict[str, Any]:
                base = {"model": sel["model"], "reasoning_effort": sel["reasoning_effort"]}
                if fb_obj and not (fb_obj["model"] == base["model"] and fb_obj["reasoning_effort"] == base["reasoning_effort"]):
                    base["fallback"] = dict(fb_obj)
                return base

            self.model_config["default"] = _patch_fb(dict(self.model_config["default"]))
            self.model_config["roles"] = {k: _patch_fb(dict(v)) for k, v in roles.items() if isinstance(v, Mapping)}
            self._refresh_role_row_options()
            return

        if selected_val == "__inherit_coder__":
            if role_key == "default":
                self._default_inherits_coder = True
                self.model_config["default"] = deepcopy(self._effective_role_selection("coder"))
            else:
                self._explicit_role_overrides.discard(role_key)
                roles.pop(role_key, None)
            self.model_config["roles"] = roles
            self._refresh_role_row_options()
            return

        if selected_val == "__inherit_planner__":
            self._explicit_role_overrides.discard(role_key)
            roles.pop(role_key, None)
            self.model_config["roles"] = roles
            self._refresh_role_row_options()
            return

        entry = cat_map.get(selected_val, catalog[0])
        prev_sel = self._effective_role_selection(role_key)
        efforts = entry["efforts"]
        cur_eff = str(prev_sel.get("reasoning_effort") or efforts[0])
        if cur_eff not in efforts:
            cur_eff = "high" if role_key == "planner" and "high" in efforts else efforts[0]
        if cycle_effort_delta and efforts:
            cur_eff = efforts[(efforts.index(cur_eff) + cycle_effort_delta) % len(efforts)]

        new_sel: dict[str, Any] = {"model": entry["id"], "reasoning_effort": cur_eff}
        fb = self._active_global_fallback()
        if fb and not (fb["model"] == new_sel["model"] and fb["reasoning_effort"] == new_sel["reasoning_effort"]):
            new_sel["fallback"] = fb

        if role_key == "default":
            self._default_inherits_coder = False
            if "coder" not in roles:
                roles["coder"] = deepcopy(self.model_config["default"])
            self.model_config["default"] = new_sel
        else:
            self._explicit_role_overrides.add(role_key)
            roles[role_key] = new_sel
            if role_key == "coder" and self._default_inherits_coder:
                self.model_config["default"] = deepcopy(new_sel)
        self.model_config["roles"] = roles
        self._refresh_role_row_options()

    @on(CycleSelectorRow.Changed)
    def _on_cycle_changed(self, event: CycleSelectorRow.Changed) -> None:
        rid = event.row_id
        if rid == "row-provider-select":
            self._sync_current_provider_inputs()
            for i, p in enumerate(self.providers):
                if p["id"] == event.value:
                    self.active_provider_idx = i
                    break
            self._load_provider_into_inputs()
        elif rid == "row-api-type":
            self.current_provider["api_type"] = event.value
        elif rid == "row-billing-currency":
            self.billing["currency"] = event.value
            self._refresh_billing_table()
        elif rid == "row-unlimited-budget":
            self.unlimited_budget = event.value == "true"
        elif rid == "row-ui-language":
            self.language = self.backend.set_language(event.value)
            self._set_status("✓ 语言已更新 / Language updated")
        elif rid.startswith("role-main-") or rid.startswith("role-onb-"):
            role_key = rid.split("-", 2)[2]
            self._apply_role_value(role_key, event.value)

    @on(CycleSelectorRow.ExtraKey)
    def _on_cycle_extra_key(self, event: CycleSelectorRow.ExtraKey) -> None:
        rid = event.row_id
        if rid.startswith("role-main-") or rid.startswith("role-onb-"):
            role_key = rid.split("-", 2)[2]
            row = self.query_one(f"#{rid}", CycleSelectorRow)
            cur_val = row.current_value
            if cur_val.startswith("__"):
                return
            delta = -1 if event.key in {"bracketleft", "["} else 1
            self._apply_role_value(role_key, cur_val, cycle_effort_delta=delta)

    @on(CycleSelectorRow.Activated)
    def _on_cycle_activated(self, event: CycleSelectorRow.Activated) -> None:
        rid = event.row_id
        if rid.startswith("role-main-") or rid.startswith("role-onb-"):
            role_key = rid.split("-", 2)[2]
            catalog = build_model_catalog(self.providers)
            candidates = [e["id"] for e in catalog]
            if not candidates:
                return
            cur_val = "" if event.value.startswith("__") else event.value

            def _picked(chosen: str | None) -> None:
                if chosen and chosen in candidates:
                    self._apply_role_value(role_key, chosen)

            self.app.push_screen(
                ModelDropdownModal(candidates, current=cur_val, language=self.language),
                _picked,
            )

    @on(ModelItemRow.Updated)
    def _on_model_item_updated(self, event: ModelItemRow.Updated) -> None:
        models = self.current_provider.setdefault("models", [])
        if 0 <= event.index < len(models):
            models[event.index] = dict(event.spec)
            self._refresh_role_row_options()

    @on(ModelItemRow.OpenPicker)
    def _on_model_item_open_picker(self, event: ModelItemRow.OpenPicker) -> None:
        models = self.current_provider.setdefault("models", [])
        if not (0 <= event.index < len(models)):
            return
        cur_id = str(models[event.index].get("id") or "")
        candidates = self._candidates_for_current_provider()

        def _on_picked(chosen: str | None) -> None:
            if not chosen:
                return
            clean = chosen.strip()
            pid = str(self.current_provider["id"])
            if clean.startswith(f"{pid}/"):
                clean = clean[len(pid) + 1 :]
            models[event.index]["id"] = clean
            self._mount_model_rows()
            self._refresh_role_row_options()
            rows = list(self.query(ModelItemRow))
            if event.index < len(rows):
                rows[event.index].focus()

        self.app.push_screen(
            ModelDropdownModal(candidates, current=cur_id, language=self.language),
            _on_picked,
        )

    @on(ModelItemRow.Removed)
    def _on_model_item_removed(self, event: ModelItemRow.Removed) -> None:
        models = self.current_provider.setdefault("models", [])
        if len(models) <= 1:
            self._set_status(
                "每个 API 连接至少需要保留 1 个模型"
                if self.language.startswith("zh")
                else "Each provider must keep at least 1 model"
            )
            return
        if 0 <= event.index < len(models):
            models.pop(event.index)
            self._mount_model_rows()
            self._refresh_role_row_options()
            rows = list(self.query(ModelItemRow))
            if rows:
                rows[min(event.index, len(rows) - 1)].focus()

    @on(ActionRow.Triggered)
    def _on_action_triggered(self, event: ActionRow.Triggered) -> None:
        aid = event.action_id
        if aid == "act-probe-models":
            self._run_probe()
        elif aid == "act-add-model":
            self._add_new_model()
        elif aid == "act-add-provider":
            self._add_provider()
        elif aid == "act-remove-provider":
            self._remove_provider()
        elif aid in {"act-save-settings", "act-save-roles"}:
            self.action_save_all()
        elif aid == "act-fetch-prices":
            self._run_fetch_prices()
        elif aid == "act-edit-billing-tsv":
            self._edit_billing_in_nano()
        elif aid == "act-save-billing":
            self._save_billing_only()
        elif aid == "act-check-env":
            self._refresh_env_checks(manual=True)
        elif aid == "act-install-jdk":
            self._trigger_jdk_install()
        elif aid == "act-install-git":
            self._trigger_git_install()
        elif aid == "act-refresh-wiki":
            self._run_wiki_refresh()

    @on(Button.Pressed, "#btn-footer-save")
    def _on_footer_save(self) -> None:
        self.action_save_all()

    @on(Button.Pressed, "#btn-footer-back")
    def _on_footer_back(self) -> None:
        self.dismiss(False)

    def _add_provider(self) -> None:
        self._sync_current_provider_inputs()
        existing = {str(p["id"]) for p in self.providers}
        new_id = _slugify_provider_id("provider", existing)
        self.providers.append(
            {
                "id": new_id,
                "name": f"Provider {len(self.providers) + 1}",
                "api_type": "openai-compatible",
                "base_url": "https://api.openai.com/v1",
                "models": [
                    {
                        "id": "gpt-5.4",
                        "context_window": 272_000,
                        "max_output_tokens": 32_000,
                        "reasoning_efforts": ["none", "low", "medium", "high", "xhigh"],
                    }
                ],
                "api_key_configured": False,
            }
        )
        self.active_provider_idx = len(self.providers) - 1
        self._load_provider_into_inputs()
        self._refresh_role_row_options()
        self.query_one("#inp-provider-name", Input).focus()

    def _remove_provider(self) -> None:
        if len(self.providers) <= 1:
            self._set_status(
                "至少需要保留 1 个 API 连接"
                if self.language.startswith("zh")
                else "At least 1 API provider is required"
            )
            return
        removed = self.providers.pop(self.active_provider_idx)
        self.pending_api_keys.pop(str(removed.get("id")), None)
        self.active_provider_idx = max(0, self.active_provider_idx - 1)
        self._load_provider_into_inputs()
        self._refresh_role_row_options()

    def _add_new_model(self) -> None:
        self._sync_current_provider_inputs()
        models = self.current_provider.setdefault("models", [])
        existing_ids = {str(m.get("id")) for m in models}
        candidates = self._candidates_for_current_provider()
        next_default = next((c for c in candidates if c not in existing_ids), "")

        if candidates:
            def _picked(chosen: str | None) -> None:
                if not chosen:
                    return
                clean = chosen.strip()
                pid = str(self.current_provider["id"])
                if clean.startswith(f"{pid}/"):
                    clean = clean[len(pid) + 1 :]
                models.append(
                    {
                        "id": clean,
                        "context_window": 272_000,
                        "max_output_tokens": 32_000,
                        "reasoning_efforts": ["none", "low", "medium", "high", "xhigh"],
                    }
                )
                self._mount_model_rows()
                self._refresh_role_row_options()
                rows = list(self.query(ModelItemRow))
                if rows:
                    rows[-1].focus()

            self.app.push_screen(
                ModelDropdownModal(candidates, current=next_default, language=self.language),
                _picked,
            )
        else:
            placeholder_id = next_default or f"model-{len(models) + 1}"
            models.append(
                {
                    "id": placeholder_id,
                    "context_window": 272_000,
                    "max_output_tokens": 32_000,
                    "reasoning_efforts": ["none", "low", "medium", "high", "xhigh"],
                }
            )
            self._mount_model_rows()
            self._refresh_role_row_options()
            rows = list(self.query(ModelItemRow))
            if rows:
                rows[-1].focus()

    def _run_probe(self) -> None:
        self._sync_current_provider_inputs()
        p = self.current_provider
        pid = str(p["id"])
        base_url = self.query_one("#inp-base-url", Input).value.strip()
        api_key = self.query_one("#inp-api-key", Input).value.strip() or self.pending_api_keys.get(pid)
        api_type = str(p.get("api_type") or "openai-compatible")
        probe_row = self.query_one("#act-probe-models", ActionRow)
        probe_row.set_status(
            "正在连接并拉取模型列表…" if self.language.startswith("zh") else "Probing /models…"
        )
        self._run_probe_worker(pid, base_url, api_type, api_key)

    @work(thread=True, exclusive=True, group="probe")
    def _run_probe_worker(
        self,
        pid: str,
        base_url: str,
        api_type: str,
        api_key: str | None,
    ) -> None:
        probe_row = self.query_one("#act-probe-models", ActionRow)
        try:
            res = self.backend.probe_provider(
                base_url=base_url,
                api_type=api_type,
                api_key=api_key,
                provider_id=pid,
            )
            models = [str(m) for m in (res.get("models") or []) if str(m).strip()]
            ok = bool(res.get("ok"))
            latency = res.get("latency_ms", 0)
            detail = str(res.get("detail") or "")
            if models:
                self.probed_models[pid] = models

            def _apply_ui() -> None:
                if ok and models:
                    msg = (
                        f"✓ 连通 ({latency}ms) · 拉取到 {len(models)} 个模型"
                        if self.language.startswith("zh")
                        else f"✓ OK ({latency}ms) · {len(models)} models fetched"
                    )
                    cur_models = self.current_provider.get("models") or []
                    if len(cur_models) == 1 and cur_models[0].get("id") not in models:
                        cur_models[0]["id"] = models[0]
                    self._mount_model_rows()
                    self._refresh_role_row_options()
                elif ok:
                    msg = f"✓ {detail} ({latency}ms)"
                else:
                    msg = f"✗ {detail}"
                probe_row.set_status(msg)
                self._set_status(msg)

            self.app.call_from_thread(_apply_ui)
        except Exception as exc:
            self.app.call_from_thread(probe_row.set_status, f"✗ {exc}")
            self.app.call_from_thread(self._set_status, f"✗ {exc}")

    def _refresh_billing_table(self) -> None:
        table = self.query_one("#billing-table", DataTable)
        table.clear(columns=True)
        symbol = "¥" if self.billing.get("currency") == "CNY" else "$"
        table.add_columns(
            "Model Key",
            "Type",
            f"Input ({symbol}/1M)",
            f"Cache R ({symbol}/1M)",
            f"Cache W ({symbol}/1M)",
            f"Output ({symbol}/1M)",
        )
        prices = self.billing.get("prices") or {}
        catalog = build_model_catalog(self.providers)
        keys = list(dict.fromkeys([*(e["id"] for e in catalog), *sorted(prices)]))
        for key in keys:
            spec = prices.get(key) or {}
            table.add_row(
                key,
                "base",
                f"{float(spec.get('input', 0.0) or 0.0):g}",
                f"{float(spec.get('cache_read', 0.0) or 0.0):g}",
                f"{float(spec.get('cache_write', 0.0) or 0.0):g}",
                f"{float(spec.get('output', 0.0) or 0.0):g}",
            )
            for tier in spec.get("tiers") or ():
                if isinstance(tier, Mapping):
                    thresh = int(tier.get("min_context_tokens") or 0)
                    table.add_row(
                        f"  ↳ {key}",
                        f"tier>{thresh // 1000}K",
                        f"{float(tier.get('input', 0.0) or 0.0):g}",
                        f"{float(tier.get('cache_read', 0.0) or 0.0):g}",
                        f"{float(tier.get('cache_write', 0.0) or 0.0):g}",
                        f"{float(tier.get('output', 0.0) or 0.0):g}",
                    )
            off = spec.get("off_peak")
            if isinstance(off, Mapping):
                wins = off.get("windows") or []
                w_label = f"{wins[0].get('start_utc')}-{wins[0].get('end_utc')} UTC" if wins else "off-peak"
                table.add_row(
                    f"  ↳ {key}",
                    f"offpeak ({w_label})",
                    f"{float(off.get('input', 0.0) or 0.0):g}",
                    f"{float(off.get('cache_read', 0.0) or 0.0):g}",
                    f"{float(off.get('cache_write', 0.0) or 0.0):g}",
                    f"{float(off.get('output', 0.0) or 0.0):g}",
                )

    @work(thread=True, exclusive=True, group="prices")
    def _run_fetch_prices(self) -> None:
        row = self.query_one("#act-fetch-prices", ActionRow)
        self.app.call_from_thread(
            row.set_status,
            "正在查询公开单价目录…" if self.language.startswith("zh") else "Fetching public price catalogs…",
        )
        try:
            res = self.backend.fetch_prices(force_refresh=True)
            fetched = res.get("prices") or {}
            matched = int(res.get("matched_count") or 0)
            sources = ", ".join(res.get("sources") or [])

            def _apply() -> None:
                merged = dict(self.billing.get("prices") or {})
                merged.update(fetched)
                self.billing["prices"] = merged
                self._refresh_billing_table()
                msg = (
                    f"✓ 已匹配 {matched} 个模型单价 (来源: {sources or 'builtin'})"
                    if self.language.startswith("zh")
                    else f"✓ Matched {matched} model prices ({sources or 'builtin'})"
                )
                row.set_status(msg)
                self._set_status(msg)

            self.app.call_from_thread(_apply)
        except Exception as exc:
            self.app.call_from_thread(row.set_status, f"✗ {exc}")
            self.app.call_from_thread(self._set_status, f"✗ {exc}")

    def _edit_billing_in_nano(self) -> None:
        self._sync_billing_inputs()
        tsv_initial = format_billing_tsv(self.providers, self.billing)
        try:
            changed, updated_text = edit_text_in_external_editor(
                self.app,
                tsv_initial,
                suffix=".tsv",
            )
            if not changed:
                self._set_status("未修改阶梯单价文本" if self.language.startswith("zh") else "No billing edits made")
                return
            parsed = parse_billing_tsv(updated_text, self.billing)
            self.billing = parsed
            self.query_one("#inp-default-hours", Input).value = str(self.billing.get("default_max_hours") or 4.0)
            self.query_one("#inp-default-tokens", Input).value = str(self.billing.get("default_max_tokens") or 5_000_000)
            self.query_one("#row-billing-currency", CycleSelectorRow).set_value(
                str(self.billing.get("currency") or "USD"),
                emit=False,
            )
            self._refresh_billing_table()
            self._set_status(
                "✓ 已从编辑器导入单价与阶梯配置（点击保存生效）"
                if self.language.startswith("zh")
                else "✓ Imported billing table from editor (save to persist)"
            )
        except Exception as exc:
            self._set_status(f"✗ {exc}")

    def _sync_billing_inputs(self) -> None:
        try:
            self.billing["default_max_hours"] = float(self.query_one("#inp-default-hours", Input).value.strip())
        except ValueError:
            pass
        try:
            raw_tok = self.query_one("#inp-default-tokens", Input).value.strip().replace("_", "").replace(",", "")
            self.billing["default_max_tokens"] = int(raw_tok)
        except ValueError:
            pass

    def _save_billing_only(self) -> None:
        self._sync_billing_inputs()
        try:
            saved = self.backend.save_billing_settings(
                billing=self.billing,
                unlimited_budget=self.unlimited_budget,
            )
            self.billing = deepcopy(saved.get("billing") or self.billing)
            self.unlimited_budget = bool(saved.get("unlimited_budget", self.unlimited_budget))
            self._refresh_billing_table()
            self._set_status(
                "✓ 计费与预算设置已保存"
                if self.language.startswith("zh")
                else "✓ Billing & budget settings saved"
            )
        except Exception as exc:
            self._set_status(f"✗ {exc}")

    @work(thread=True, exclusive=True, group="env")
    def _refresh_env_checks(self, manual: bool = False) -> None:
        try:
            res = self.backend.check_environment()
            env = res.get("environment") or {}
            checks = env.get("checks") or []
            ready = bool(env.get("ready"))
            lines: list[str] = []
            for item in checks:
                if not isinstance(item, Mapping):
                    continue
                icon = "✓" if item.get("ready") else ("○" if item.get("optional") else "✗")
                lines.append(f" {icon} {item.get('label')}: {item.get('detail')}")
            java_st = env.get("java_install")
            if isinstance(java_st, Mapping) and java_st.get("active"):
                pct = java_st.get("percent")
                pct_str = f" {pct:.0f}%" if isinstance(pct, (int, float)) else ""
                lines.append(f" ⠋ JDK 安装中: {java_st.get('stage')}{pct_str} {java_st.get('message') or ''}")
            git_st = env.get("git_install")
            if isinstance(git_st, Mapping) and git_st.get("active"):
                pct = git_st.get("percent")
                pct_str = f" {pct:.0f}%" if isinstance(pct, (int, float)) else ""
                lines.append(f" ⠋ Git 安装中: {git_st.get('stage')}{pct_str} {git_st.get('message') or ''}")
            summary = "\n".join(lines) or ("环境状态已就绪" if ready else "未获取到环境检查项")

            def _apply() -> None:
                self.query_one("#env-checks-box", Static).update(summary)
                if manual:
                    self._set_status(
                        "✓ 环境检查已完成" if ready else "⚠ 环境存在缺项，请查看列表"
                    )

            self.app.call_from_thread(_apply)
        except Exception as exc:
            self.app.call_from_thread(self._set_status, f"✗ {exc}")

    @work(thread=True, exclusive=True, group="jdk")
    def _trigger_jdk_install(self) -> None:
        row = self.query_one("#act-install-jdk", ActionRow)
        try:
            res = self.backend.start_java_install(scope="modport", mirror="auto")
            msg = str(res.get("message") or "Started")
            self.app.call_from_thread(row.set_status, msg)
            self.app.call_from_thread(self._set_status, msg)
        except Exception as exc:
            self.app.call_from_thread(row.set_status, f"✗ {exc}")
            self.app.call_from_thread(self._set_status, f"✗ {exc}")

    def _poll_java_status_if_active(self) -> None:
        try:
            st = self.backend.get_java_install_status()
        except Exception:
            return
        row_matches = self.query("#act-install-jdk")
        if not row_matches:
            return
        row = row_matches.first(ActionRow)
        state = str(st.get("state") or "idle")
        if state in {"running", "cancelling"} or st.get("active"):
            pct = st.get("percent")
            pct_str = f" {pct:.0f}%" if isinstance(pct, (int, float)) else ""
            row.set_status(f"⠋ {st.get('stage')}{pct_str}")
        elif state == "succeeded" and row.status_text.startswith("⠋"):
            row.set_status("✓ JDK 安装完成")
            self._refresh_env_checks()
        elif state == "failed" and row.status_text.startswith("⠋"):
            row.set_status(f"✗ {st.get('error') or 'JDK install failed'}")

    @work(thread=True, exclusive=True, group="git")
    def _trigger_git_install(self) -> None:
        row = self.query_one("#act-install-git", ActionRow)
        try:
            res = self.backend.start_git_install(scope="modport", mirror="auto")
            msg = str(res.get("message") or "Started")
            self.app.call_from_thread(row.set_status, msg)
            self.app.call_from_thread(self._set_status, msg)
        except Exception as exc:
            self.app.call_from_thread(row.set_status, f"✗ {exc}")
            self.app.call_from_thread(self._set_status, f"✗ {exc}")

    def _poll_git_status_if_active(self) -> None:
        try:
            st = self.backend.get_git_install_status()
        except Exception:
            return
        row_matches = self.query("#act-install-git")
        if not row_matches:
            return
        row = row_matches.first(ActionRow)
        state = str(st.get("state") or "idle")
        if state in {"running", "cancelling"} or st.get("active"):
            pct = st.get("percent")
            pct_str = f" {pct:.0f}%" if isinstance(pct, (int, float)) else ""
            row.set_status(f"⠋ {st.get('stage')}{pct_str}")
        elif state == "succeeded" and row.status_text.startswith("⠋"):
            row.set_status("✓ Git 安装完成")
            self._refresh_env_checks()
        elif state == "failed" and row.status_text.startswith("⠋"):
            row.set_status(f"✗ {st.get('error') or 'Git install failed'}")

    @work(thread=True, exclusive=True, group="wiki-cache")
    def _run_wiki_refresh(self) -> None:
        row = self.query_one("#act-refresh-wiki", ActionRow)
        self.app.call_from_thread(row.set_status, "正在同步…" if self.language.startswith("zh") else "Refreshing…")
        try:
            self.backend.update_wiki_cache()
            msg = "✓ Wiki 缓存已更新" if self.language.startswith("zh") else "✓ Wiki cache updated"
            self.app.call_from_thread(row.set_status, msg)
            self.app.call_from_thread(self._set_status, msg)
        except Exception as exc:
            self.app.call_from_thread(row.set_status, f"✗ {exc}")

    def action_save_all(self) -> None:
        self._sync_current_provider_inputs()
        self._sync_billing_inputs()
        self._ensure_valid_policy_against_catalog()

        save_providers: list[dict[str, Any]] = []
        for p in self.providers:
            pid = str(p["id"])
            entry: dict[str, Any] = {
                "id": pid,
                "name": str(p.get("name") or pid).strip() or pid,
                "api_type": str(p.get("api_type") or "openai-compatible"),
                "base_url": str(p.get("base_url") or "").strip(),
                "models": [
                    {
                        "id": str(m.get("id") or "").strip(),
                        "context_window": int(m.get("context_window") or 272_000),
                        "max_output_tokens": int(m.get("max_output_tokens") or 32_000),
                        "reasoning_efforts": list(m.get("reasoning_efforts") or ["none"]),
                        "off_peak_pricing": bool(m.get("off_peak_pricing", False)),
                    }
                    for m in (p.get("models") or [])
                    if str(m.get("id") or "").strip()
                ],
            }
            staged_key = self.pending_api_keys.get(pid, "").strip()
            if staged_key:
                entry["api_key"] = staged_key
            save_providers.append(entry)

        payload: dict[str, Any] = {
            "providers": save_providers,
            "model_config": self.model_config,
            "unlimited_budget": self.unlimited_budget,
            "billing": self.billing,
            "preferences": self.preferences,
        }
        try:
            self.backend.save_model_settings(payload)
            if self._on_saved_cb is not None:
                self._on_saved_cb()
            self.dismiss(True)
        except Exception as exc:
            self._set_status(f"✗ {exc}")

    def action_close_or_cancel(self) -> None:
        if self.onboarding and self.backend.needs_onboarding():
            self._set_status(
                "请先保存首个 API 与模型配置（或按 Ctrl+C 退出）"
                if self.language.startswith("zh")
                else "Save initial API & model settings first"
            )
            return
        self.dismiss(False)

    def on_key(self, event: events.Key) -> None:
        focused = self.focused
        if event.key in {"up", "down"}:
            if isinstance(focused, DataTable):
                return
            event.prevent_default()
            event.stop()
            if event.key == "down":
                self.focus_next()
            else:
                self.focus_previous()
        elif event.key == "e" and not isinstance(focused, (Input, ModelItemRow)):
            tabs = self.query_one("#settings-tabs", TabbedContent)
            if tabs.active == "tab-billing":
                event.prevent_default()
                event.stop()
                self._edit_billing_in_nano()
