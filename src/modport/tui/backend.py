"""Thread-safe backend adapter connecting the Textual TUI directly to DesktopApplication."""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from pathlib import Path
import threading
from typing import Any
from urllib.parse import quote, urlsplit
import uuid

from ..desktop_i18n import language_scope
from ..desktop_service import DesktopApplication
from ..desktop_state import CHAT_IMAGE_MIME_TO_EXT, MAX_CHAT_IMAGE_BYTES, sniff_image_mime
from ..ui_server.projection import DesktopProjectionProvider, signature_of_run_detail
from .paths import load_ui_language, save_ui_language

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


class TuiBackend:
    """In-process adapter sharing `DesktopApplication`, `DesktopState`, and `ModelSettingsStore`."""

    def __init__(
        self,
        data_root: Path,
        *,
        language: str | None = None,
        application: DesktopApplication | None = None,
        auto_reconcile: bool = True,
    ) -> None:
        self.data_root = Path(data_root)
        self.language = load_ui_language(self.data_root, override=language)
        self.application = application if application is not None else DesktopApplication(self.data_root)
        self.projection = DesktopProjectionProvider(self.application)
        self._reconcile_started = False
        if auto_reconcile and callable(getattr(self.application, "reconcile_incomplete_creations", None)):
            self._reconcile_started = True
            threading.Thread(
                target=self._safe_reconcile,
                name="tui-startup-reconcile",
                daemon=True,
            ).start()

    def _safe_reconcile(self) -> None:
        try:
            self.application.reconcile_incomplete_creations()
        except Exception:
            pass

    def close(self) -> None:
        for attr, method in (
            ("java_installer", "shutdown"),
            ("git_installer", "shutdown"),
            ("remote_monitor", "stop"),
            ("github", "close"),
        ):
            obj = getattr(self.application, attr, None)
            fn = getattr(obj, method, None) if obj is not None else None
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    def set_language(self, language: str) -> str:
        self.language = save_ui_language(self.data_root, language)
        return self.language

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        with language_scope(self.language):
            return self.application.request(method, path, body)

    def needs_onboarding(self) -> bool:
        """Return True when the user has not saved initial model settings or has no usable provider."""
        settings_path = self.application.model_settings.path
        if not settings_path.is_file() or settings_path.is_symlink():
            return True
        try:
            data = self.get_model_settings()
        except Exception:
            return True
        providers = data.get("providers") or []
        if not providers:
            return True
        for prov in providers:
            if not isinstance(prov, Mapping) or not (prov.get("models") or []):
                continue
            if prov.get("api_key_configured"):
                return False
            host = (urlsplit(str(prov.get("base_url") or "")).hostname or "").lower()
            if host in _LOCAL_HOSTS:
                return False
        return True

    def get_bootstrap(self) -> dict[str, Any]:
        return dict(self.request("GET", "/api/bootstrap"))

    def get_model_settings(self) -> dict[str, Any]:
        return dict(self.request("GET", "/api/model-settings"))

    def save_model_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        return dict(self.request("POST", "/api/model-settings", payload))

    def probe_provider(
        self,
        *,
        base_url: str,
        api_type: str = "openai-compatible",
        api_key: str | None = None,
        provider_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "base_url": base_url.strip(),
            "api_type": api_type,
        }
        if provider_id:
            body["provider_id"] = provider_id
        if api_key is not None and api_key.strip():
            body["api_key"] = api_key.strip()
        return dict(self.request("POST", "/api/model-settings/probe", body))

    def save_billing_settings(
        self,
        *,
        billing: dict[str, Any] | None = None,
        unlimited_budget: bool | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if billing is not None:
            body["billing"] = billing
        if unlimited_budget is not None:
            body["unlimited_budget"] = bool(unlimited_budget)
        return dict(self.request("POST", "/api/billing-settings", body))

    def fetch_prices(self, *, force_refresh: bool = True) -> dict[str, Any]:
        return dict(
            self.request(
                "POST",
                "/api/billing-settings/fetch-prices",
                {"force_refresh": bool(force_refresh)},
            )
        )

    def get_usage_summary(self) -> dict[str, Any]:
        return dict(self.request("GET", "/api/usage-summary"))

    def check_environment(self) -> dict[str, Any]:
        return dict(self.request("POST", "/api/setup", {"action": "check_environment"}))

    def start_java_install(
        self,
        *,
        scope: str = "modport",
        mirror: str = "auto",
    ) -> dict[str, Any]:
        return dict(
            self.request(
                "POST",
                "/api/setup/java/start",
                {"scope": scope, "mirror": mirror, "replace_active": False},
            )
        )

    def get_java_install_status(self) -> dict[str, Any]:
        return dict(self.request("GET", "/api/setup/java"))

    def cancel_java_install(self) -> dict[str, Any]:
        return dict(self.request("POST", "/api/setup/java/cancel", {}))

    def start_git_install(
        self,
        *,
        scope: str = "modport",
        mirror: str = "auto",
    ) -> dict[str, Any]:
        return dict(
            self.request(
                "POST",
                "/api/setup/git/start",
                {"scope": scope, "mirror": mirror, "replace_active": False},
            )
        )

    def get_git_install_status(self) -> dict[str, Any]:
        return dict(self.request("GET", "/api/setup/git"))

    def cancel_git_install(self) -> dict[str, Any]:
        return dict(self.request("POST", "/api/setup/git/cancel", {}))

    def inspect_repository(self, repository: str, revision: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"repository": repository.strip()}
        if revision and revision.strip():
            body["revision"] = revision.strip()
        return dict(self.request("POST", "/api/repository", body))

    def register_local_source(self, path: str) -> dict[str, Any]:
        return dict(self.request("POST", "/api/local-source", {"path": path.strip()}))

    def list_runs(self) -> list[dict[str, Any]]:
        with language_scope(self.language):
            return list(self.projection.list_runs())

    def get_run(self, run_id: str) -> dict[str, Any]:
        with language_scope(self.language):
            return dict(self.projection.get_run(run_id))

    @staticmethod
    def run_signature(detail: Mapping[str, Any]) -> str:
        return signature_of_run_detail(dict(detail))

    def create_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {"operation_id": uuid.uuid4().hex, "async_submit": True, **payload}
        if not body.get("model_config"):
            body["model_config"] = self.get_model_settings().get("model_config")
        return dict(self.request("POST", "/api/runs", body))

    def send_chat(
        self,
        run_id: str,
        message: str,
        *,
        thread_id: str = "default",
        model_override: Mapping[str, str] | None = None,
        image_paths: Sequence[str | Path] = (),
    ) -> dict[str, Any]:
        images_payload: list[dict[str, str]] = []
        for raw_p in image_paths:
            p = Path(raw_p).expanduser()
            if not p.is_file() or p.is_symlink():
                raise ValueError(f"Attachment is not a regular file: {p}")
            data = p.read_bytes()
            if len(data) > MAX_CHAT_IMAGE_BYTES:
                raise ValueError(f"Image '{p.name}' exceeds the 5 MiB limit")
            mime = sniff_image_mime(data)
            if mime is None or mime not in CHAT_IMAGE_MIME_TO_EXT:
                raise ValueError(f"Unsupported image format for '{p.name}' (PNG/JPEG/WebP/GIF only)")
            images_payload.append(
                {
                    "name": p.name,
                    "mime_type": mime,
                    "data_base64": base64.b64encode(data).decode("ascii"),
                }
            )
        body: dict[str, Any] = {
            "message": message,
            "thread_id": thread_id or "default",
        }
        if images_payload:
            body["images"] = images_payload
        if model_override and model_override.get("model"):
            ov: dict[str, str] = {"model": str(model_override["model"])}
            eff = model_override.get("reasoning_effort") or model_override.get("reasoning")
            if eff:
                ov["reasoning_effort"] = str(eff)
            body["model_override"] = ov
        return dict(self.request("POST", f"/api/runs/{quote(run_id, safe='')}/chat", body))

    def rework_run(
        self,
        run_id: str,
        *,
        target_ticket_ids: Sequence[str] | None = None,
        instructions: str | None = None,
        resume_only: bool = False,
        additional_seconds: int | None = None,
        additional_tokens: int | None = None,
        additional_agent_assignments: int | None = None,
        unlimited_budget: bool | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "resume_only": bool(resume_only),
            "operation_id": uuid.uuid4().hex,
        }
        if target_ticket_ids:
            body["target_ticket_ids"] = list(target_ticket_ids)
        if instructions and instructions.strip():
            body["instructions"] = instructions.strip()
        if additional_seconds is not None:
            body["additional_seconds"] = int(additional_seconds)
        if additional_tokens is not None:
            body["additional_tokens"] = int(additional_tokens)
        if additional_agent_assignments is not None:
            body["additional_agent_assignments"] = int(additional_agent_assignments)
        if unlimited_budget is not None:
            body["unlimited_budget"] = bool(unlimited_budget)
        return dict(self.request("POST", f"/api/runs/{quote(run_id, safe='')}/rework", body))

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        return dict(self.request("POST", f"/api/runs/{quote(run_id, safe='')}/cancel", {"confirmed": True}))

    def read_artifact(self, run_id: str, filename: str) -> dict[str, Any]:
        return dict(
            self.request(
                "GET",
                f"/api/runs/{quote(run_id, safe='')}/artifact/{quote(filename, safe='')}",
            )
        )

    def start_wiki_distill(self, instance_id: str, *, force_restart: bool = False) -> dict[str, Any]:
        return dict(
            self.request(
                "POST",
                "/api/wiki/distill",
                {"instance_id": instance_id, "force_restart": bool(force_restart)},
            )
        )

    def get_wiki_distill(self, session_id: str | None = None) -> dict[str, Any]:
        if session_id:
            return dict(self.request("GET", f"/api/wiki/distill/{quote(session_id, safe='')}"))
        return dict(self.request("GET", "/api/wiki/distill"))

    def update_wiki_draft(self, draft_id: str, *, content: str) -> dict[str, Any]:
        return dict(
            self.request(
                "POST",
                f"/api/wiki/contributions/{quote(draft_id, safe='')}",
                {"content": content},
            )
        )

    def submit_wiki_draft_json(self, draft_id: str) -> dict[str, Any]:
        return dict(
            self.request(
                "POST",
                f"/api/wiki/contributions/{quote(draft_id, safe='')}/submit-json",
                {},
            )
        )

    def update_wiki_cache(self) -> dict[str, Any]:
        return dict(self.request("POST", "/api/wiki/update", {}))


def build_model_catalog(providers: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Build flattened model catalog entries across configured providers."""
    catalog: list[dict[str, Any]] = []
    for prov in providers:
        pid = str(prov.get("id") or "").strip()
        pname = str(prov.get("name") or pid).strip()
        if not pid:
            continue
        for model in prov.get("models") or ():
            mid = str(model.get("id") or "").strip()
            if not mid:
                continue
            efforts = [str(e) for e in (model.get("reasoning_efforts") or ["none"]) if str(e).strip()] or ["none"]
            full_id = f"{pid}/{mid}" if "/" not in mid or not mid.startswith(f"{pid}/") else mid
            catalog.append(
                {
                    "id": full_id,
                    "provider_id": pid,
                    "provider_name": pname,
                    "model_id": mid,
                    "efforts": efforts,
                    "context_window": int(model.get("context_window") or 272_000),
                    "max_output_tokens": int(model.get("max_output_tokens") or 32_000),
                }
            )
    return catalog


def estimate_run_cost(
    run_detail: Mapping[str, Any] | None,
    billing: Mapping[str, Any] | None,
    model_config: Mapping[str, Any] | None = None,
) -> tuple[float | None, str]:
    """Estimate current run token expenditure using configured prices (returns `(amount, symbol)`)."""
    currency = str((billing or {}).get("currency") or "USD")
    symbol = "¥" if currency == "CNY" else "$"
    if not run_detail or not billing:
        return None, symbol
    prices = billing.get("prices")
    if not isinstance(prices, Mapping) or not prices:
        return None, symbol
    budget = run_detail.get("budget")
    if not isinstance(budget, Mapping):
        return None, symbol
    breakdown = budget.get("token_breakdown")
    if not isinstance(breakdown, Mapping):
        return None, symbol

    eff_policy = run_detail.get("model_policy") if isinstance(run_detail.get("model_policy"), Mapping) else model_config
    default_model = ""
    if isinstance(eff_policy, Mapping) and isinstance(eff_policy.get("default"), Mapping):
        default_model = str(eff_policy["default"].get("model") or "")

    def _match_price(model_ref: str) -> Mapping[str, Any] | None:
        if model_ref in prices and isinstance(prices[model_ref], Mapping):
            return prices[model_ref]
        tail = model_ref.split("/", 1)[-1] if "/" in model_ref else model_ref
        for k, spec in prices.items():
            if (k == tail or k.endswith(f"/{tail}")) and isinstance(spec, Mapping):
                return spec
        return None

    role_rows = run_detail.get("token_by_role")
    if isinstance(role_rows, list) and role_rows and isinstance(eff_policy, Mapping):
        roles_cfg = eff_policy.get("roles") if isinstance(eff_policy.get("roles"), Mapping) else {}
        total = 0.0
        matched_any = False
        for row in role_rows:
            if not isinstance(row, Mapping):
                continue
            role_name = str(row.get("role") or "")
            role_sel = roles_cfg.get(role_name) if isinstance(roles_cfg, Mapping) else None
            m_id = str(role_sel.get("model") if isinstance(role_sel, Mapping) else "") or default_model
            spec = _match_price(m_id)
            if spec is None:
                continue
            matched_any = True
            inp = int(row.get("input_tokens") or 0)
            cr = int(row.get("cache_read_input_tokens") or 0)
            cw = int(row.get("cache_creation_input_tokens") or 0)
            out = int(row.get("output_tokens") or 0)
            total += (
                inp * float(spec.get("input") or 0.0)
                + cr * float(spec.get("cache_read") or 0.0)
                + cw * float(spec.get("cache_write") or 0.0)
                + out * float(spec.get("output") or 0.0)
            ) / 1_000_000.0
        if matched_any:
            return total, symbol

    spec = _match_price(default_model) or (next(iter(prices.values())) if prices else None)
    if not isinstance(spec, Mapping):
        return None, symbol
    inp = int(breakdown.get("input_tokens") or 0)
    cr = int(breakdown.get("cache_read_input_tokens") or 0)
    cw = int(breakdown.get("cache_creation_input_tokens") or 0)
    out = int(breakdown.get("output_tokens") or 0)
    if not (inp or cr or cw or out):
        used = int(budget.get("used_tokens") or 0)
        if not used:
            return 0.0, symbol
        return (used * float(spec.get("input") or 0.0)) / 1_000_000.0, symbol
    cost = (
        inp * float(spec.get("input") or 0.0)
        + cr * float(spec.get("cache_read") or 0.0)
        + cw * float(spec.get("cache_write") or 0.0)
        + out * float(spec.get("output") or 0.0)
    ) / 1_000_000.0
    return cost, symbol
