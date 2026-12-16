"""Terminal I/O helpers: POSIX IXON guard, OSC 52 clipboard, external nano/$EDITOR bridge, and TSV billing table."""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Iterator

from ..desktop_model_settings import validate_billing


@contextmanager
def posix_ixon_disabled() -> Iterator[None]:
    """Disable POSIX software flow control (IXON) so SSH terminals pass Ctrl+Q/Ctrl+S through."""
    if os.name == "nt":
        yield
        return
    try:
        import termios
    except ImportError:
        yield
        return

    fd: int | None = None
    saved: list[Any] | None = None
    try:
        if sys.stdin is not None and hasattr(sys.stdin, "fileno"):
            cand = sys.stdin.fileno()
            if os.isatty(cand):
                fd = cand
                saved = termios.tcgetattr(fd)
                updated = list(saved)
                updated[0] = updated[0] & ~termios.IXON
                termios.tcsetattr(fd, termios.TCSANOW, updated)
    except Exception:
        fd = None
        saved = None
    try:
        yield
    finally:
        if fd is not None and saved is not None:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, saved)
            except Exception:
                pass


def copy_osc52(text: str, *, stream: Any = None) -> bool:
    """Write text to the client's system clipboard over SSH/local terminal using OSC 52."""
    if not text:
        return False
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    if len(encoded) > 100_000:
        return False
    osc = f"\x1b]52;c;{encoded}\x07"
    if os.environ.get("TMUX"):
        osc = f"\x1bPtmux;\x1b{osc}\x1b\\"
    elif os.environ.get("STY"):
        osc = f"\x1bP{osc}\x1b\\"
    out = stream if stream is not None else getattr(sys, "__stdout__", None) or sys.stdout
    try:
        out.write(osc)
        out.flush()
        return True
    except Exception:
        return False


def resolve_editor_command() -> list[str]:
    """Resolve user preferred terminal editor, defaulting to `nano` for easy SSH review."""
    for env_key in ("VISUAL", "EDITOR"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            try:
                parts = shlex.split(raw, posix=(os.name != "nt"))
                if parts and (Path(parts[0]).is_file() or shutil.which(parts[0])):
                    return parts
            except ValueError:
                continue
    for candidate in ("nano", "vim", "vi", "notepad" if os.name == "nt" else ""):
        if candidate and shutil.which(candidate):
            return [candidate]
    return ["nano"]


def edit_text_in_external_editor(
    app: Any,
    initial_text: str,
    *,
    suffix: str = ".txt",
    editor_cmd: Sequence[str] | None = None,
) -> tuple[bool, str]:
    """Suspend the Textual app, open `nano` / `$EDITOR` on a private 0600 temp file, and return `(changed, new_text)`."""
    cmd = list(editor_cmd) if editor_cmd is not None else resolve_editor_command()
    fd, raw_path = tempfile.mkstemp(prefix="modport-edit-", suffix=suffix)
    tmp_path = Path(raw_path)
    try:
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(initial_text)
        suspend_cm = getattr(app, "suspend", None)
        if callable(suspend_cm):
            with suspend_cm():
                proc = subprocess.run([*cmd, str(tmp_path)], check=False)
        else:
            proc = subprocess.run([*cmd, str(tmp_path)], check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"Editor '{cmd[0]}' exited with status {proc.returncode}")
        updated = tmp_path.read_text(encoding="utf-8")
        return updated != initial_text, updated
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _pad_tab_column(name: str, target_stop: int = 40) -> str:
    """Pad a model/row identifier with tabs (at least two tabs for short names so columns stay distinct)."""
    width = len(name)
    if width >= target_stop:
        return name + "\t"
    remaining = target_stop - width
    tabs = max(2, (remaining + 7) // 8)
    return name + ("\t" * tabs)


def format_billing_tsv(
    providers: Sequence[Mapping[str, Any]],
    billing: Mapping[str, Any],
) -> str:
    """Format billing settings & tiered/off-peak model prices into a tab-aligned editable text buffer."""
    currency = str(billing.get("currency") or "USD")
    soft_alert = billing.get("soft_alert_usd")
    alert_str = "none" if soft_alert is None else f"{float(soft_alert):.2f}"
    def_hours = float(billing.get("default_max_hours") or 4.0)
    def_tokens = int(billing.get("default_max_tokens") or 5_000_000)

    prices: dict[str, Any] = dict(billing.get("prices") or {})
    known_keys: list[str] = []
    seen: set[str] = set()
    for prov in providers:
        pid = str(prov.get("id") or "").strip()
        for m in prov.get("models") or ():
            mid = str(m.get("id") or "").strip()
            if pid and mid:
                key = f"{pid}/{mid}"
                if key not in seen:
                    seen.add(key)
                    known_keys.append(key)
    for extra_key in sorted(prices):
        if extra_key not in seen:
            seen.add(extra_key)
            known_keys.append(extra_key)

    lines = [
        "# ModPort 计费与阶梯单价文本表 (保存并退出编辑器即可生效)",
        "# 全局配置行格式: @meta <字段>\t\t<值>",
        "# 模型单价行格式 (每列使用 Tab 分隔，单位: 每 1M Tokens):",
        "#   <provider/model>\t\tbase\t<input>\t<cache_read>\t<cache_write>\t<output>",
        "#   <provider/model>\t\ttier>272000\t<input>\t<cache_read>\t<cache_write>\t<output>",
        "#   <provider/model>\t\toffpeak@14:00-00:00@1,2,3,4,5,6,7\t<input>\t<cache_read>\t<cache_write>\t<output>",
        "",
        f"@meta currency\t\t{currency}",
        f"@meta soft_alert_usd\t\t{alert_str}",
        f"@meta default_max_hours\t\t{def_hours:g}",
        f"@meta default_max_tokens\t\t{def_tokens}",
        "",
        _pad_tab_column("# MODEL_KEY") + "KIND\tINPUT\tCACHE_R\tCACHE_W\tOUTPUT",
    ]

    for key in known_keys:
        spec = prices.get(key) or {}
        inp = float(spec.get("input", 0.0) or 0.0)
        cr = float(spec.get("cache_read", 0.0) or 0.0)
        cw = float(spec.get("cache_write", 0.0) or 0.0)
        out = float(spec.get("output", 0.0) or 0.0)
        col0 = _pad_tab_column(key)
        lines.append(f"{col0}base\t{inp:g}\t{cr:g}\t{cw:g}\t{out:g}")
        for tier in spec.get("tiers") or ():
            if not isinstance(tier, Mapping):
                continue
            thresh = int(tier.get("min_context_tokens", 200_000))
            t_in = float(tier.get("input", 0.0) or 0.0)
            t_cr = float(tier.get("cache_read", 0.0) or 0.0)
            t_cw = float(tier.get("cache_write", 0.0) or 0.0)
            t_out = float(tier.get("output", 0.0) or 0.0)
            lines.append(f"{col0}tier>{thresh}\t{t_in:g}\t{t_cr:g}\t{t_cw:g}\t{t_out:g}")
        off_peak = spec.get("off_peak")
        if isinstance(off_peak, Mapping):
            windows = off_peak.get("windows") or []
            win0 = windows[0] if windows and isinstance(windows[0], Mapping) else {"start_utc": "14:00", "end_utc": "00:00", "weekdays": [1, 2, 3, 4, 5, 6, 7]}
            start_u = str(win0.get("start_utc") or "14:00")
            end_u = str(win0.get("end_utc") or "00:00")
            days_u = ",".join(str(int(d)) for d in (win0.get("weekdays") or [1, 2, 3, 4, 5, 6, 7]))
            o_in = float(off_peak.get("input", 0.0) or 0.0)
            o_cr = float(off_peak.get("cache_read", 0.0) or 0.0)
            o_cw = float(off_peak.get("cache_write", 0.0) or 0.0)
            o_out = float(off_peak.get("output", 0.0) or 0.0)
            lines.append(f"{col0}offpeak@{start_u}-{end_u}@{days_u}\t{o_in:g}\t{o_cr:g}\t{o_cw:g}\t{o_out:g}")

    lines.append("")
    return "\n".join(lines)


def parse_billing_tsv(tsv_text: str, base_billing: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Parse edited tab/space-aligned billing text back into a validated BillingSettings dict."""
    result: dict[str, Any] = dict(validate_billing(dict(base_billing) if base_billing else None))
    prices: dict[str, dict[str, Any]] = {}

    for lineno, raw_line in enumerate(tsv_text.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("@meta"):
            parts = re.split(r"\t+|\s+", stripped, maxsplit=2)
            if len(parts) < 3:
                raise ValueError(f"Line {lineno}: invalid @meta directive '{stripped}'")
            _, field_name, raw_val = parts[0], parts[1].strip(), parts[2].strip()
            if field_name == "currency":
                upper = raw_val.upper()
                if upper not in {"USD", "CNY"}:
                    raise ValueError(f"Line {lineno}: currency must be USD or CNY")
                result["currency"] = upper
            elif field_name == "soft_alert_usd":
                result["soft_alert_usd"] = None if raw_val.lower() in {"none", "null", "off", "-"} else float(raw_val)
            elif field_name == "default_max_hours":
                result["default_max_hours"] = float(raw_val)
            elif field_name == "default_max_tokens":
                result["default_max_tokens"] = int(raw_val.replace("_", "").replace(",", ""))
            else:
                raise ValueError(f"Line {lineno}: unknown @meta field '{field_name}'")
            continue

        cols = [c.strip() for c in re.split(r"\t+|\s{2,}", stripped) if c.strip()]
        if len(cols) == 1:
            cols = [c.strip() for c in stripped.split() if c.strip()]
        if len(cols) != 6:
            raise ValueError(
                f"Line {lineno}: expected 6 columns (<provider/model>, kind, input, cache_read, cache_write, output), got {len(cols)}"
            )
        model_key, kind_raw = cols[0], cols[1]
        try:
            inp, cr, cw, out = float(cols[2]), float(cols[3]), float(cols[4]), float(cols[5])
        except ValueError as exc:
            raise ValueError(f"Line {lineno}: numeric price required ({exc})") from exc

        entry = prices.setdefault(
            model_key,
            {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0, "tiers": []},
        )
        kind_lower = kind_raw.lower()
        if kind_lower == "base":
            entry["input"] = inp
            entry["cache_read"] = cr
            entry["cache_write"] = cw
            entry["output"] = out
        elif kind_lower.startswith("tier>"):
            thresh_str = kind_raw[5:].replace("_", "").replace(",", "").lower()
            if thresh_str.endswith("k"):
                thresh = int(float(thresh_str[:-1]) * 1000)
            elif thresh_str.endswith("m"):
                thresh = int(float(thresh_str[:-1]) * 1_000_000)
            else:
                thresh = int(thresh_str)
            entry.setdefault("tiers", []).append(
                {
                    "min_context_tokens": thresh,
                    "input": inp,
                    "cache_read": cr,
                    "cache_write": cw,
                    "output": out,
                }
            )
        elif kind_lower.startswith("offpeak"):
            start_utc = "14:00"
            end_utc = "00:00"
            weekdays = [1, 2, 3, 4, 5, 6, 7]
            segments = kind_raw.split("@")
            if len(segments) >= 2 and "-" in segments[1]:
                s_part, e_part = segments[1].split("-", 1)
                start_utc, end_utc = s_part.strip(), e_part.strip()
            if len(segments) >= 3 and segments[2].strip():
                weekdays = [int(x.strip()) for x in segments[2].split(",") if x.strip()]
            entry["off_peak"] = {
                "windows": [{"start_utc": start_utc, "end_utc": end_utc, "weekdays": weekdays}],
                "input": inp,
                "cache_read": cr,
                "cache_write": cw,
                "output": out,
            }
        else:
            raise ValueError(
                f"Line {lineno}: unknown row kind '{kind_raw}' (expected 'base', 'tier><tokens>', or 'offpeak@HH:MM-HH:MM@1,2...')"
            )

    cleaned_prices: dict[str, Any] = {}
    for k, spec in prices.items():
        row_out: dict[str, Any] = {
            "input": spec["input"],
            "cache_read": spec["cache_read"],
            "cache_write": spec["cache_write"],
            "output": spec["output"],
        }
        if spec.get("tiers"):
            row_out["tiers"] = spec["tiers"]
        if spec.get("off_peak"):
            row_out["off_peak"] = spec["off_peak"]
        cleaned_prices[k] = row_out

    result["prices"] = cleaned_prices
    return validate_billing(result)
