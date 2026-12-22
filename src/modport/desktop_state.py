"""Application-owned desktop registry, workspace reservations, and read-only UI projections."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from typing import Any
import uuid

from .evidence import atomic_json
from .lifecycle import (
    inspect_rework_recommendation_readonly,
    is_budget_exhausted_error,
    is_hard_stop_error,
    read_driver_observation_readonly,
)
from .platform_files import FileLock, assert_no_reparse, atomic_write, make_private_directory
from .runner import is_driver_lease_held
from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path

TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
IRREVERSIBLE_TERMINAL = frozenset({"succeeded", "cancelled"})
ONDEMAND_CHAT_STATUSES = frozenset({"succeeded", "failed", "waiting", "parked_action_required", "cancelled", "interrupted", "stopped", "blocked"})
INSTANCE_ID = re.compile(r"desktop-[a-f0-9]{32}\Z")
CHAT_ATTACHMENT_ID = re.compile(r"[a-f0-9]{32}\Z")
CHAT_THREAD_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
CHAT_MODEL_OVERRIDE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,175}\Z")
CHAT_REASONING_EFFORT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,31}\Z")
DEFAULT_CHAT_THREAD_ID = "default"
MAX_JSON_BYTES = 4 * 1024 * 1024

_CHAT_NODE_PREFIX_RE = re.compile(r"^\[(?:Context\s+)?Node:\s*[^\r\n]+\](?:\r?\n|\Z)")
_CHAT_FILLER_PREFIX_RE = re.compile(
    r"^(?:"
    r"请问一下|请问|帮我看看|帮我看下|帮我分析一下|帮我排查一下|帮我|麻烦看看|你好|您好"
    r"|please\s+help\s+me\s+check|can\s+you\s+check|could\s+you\s+explain|help\s+me|hello|hi"
    r")[\s,，:：!！?？。、-]*",
    re.IGNORECASE,
)
_CHAT_MARKDOWN_STRIP_RE = re.compile(r"[#>*`]+")
_CHAT_CLAUSE_SPLIT_RE = re.compile(r"[\r\n。！？!?；;]+")


def strip_chat_node_citation(content: str) -> str:
    """Remove leading desktop/TUI node citation prefix from a user chat message."""
    return _CHAT_NODE_PREFIX_RE.sub("", str(content or "")).strip()


def derive_fallback_thread_title(
    content: str,
    attachments: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """Derive a concise local fallback title from the first user message in a thread."""
    text = strip_chat_node_citation(content)
    if text:
        cleaned = _CHAT_MARKDOWN_STRIP_RE.sub("", text)
        candidate = re.sub(r"\s+", " ", " ".join(ln.strip() for ln in cleaned.splitlines() if ln.strip())).strip()
        stripped = _CHAT_FILLER_PREFIX_RE.sub("", candidate).strip()
        if len(stripped) >= 4:
            candidate = stripped
        clauses = [c.strip() for c in _CHAT_CLAUSE_SPLIT_RE.split(candidate) if c.strip()]
        if clauses and len(clauses[0]) >= 4:
            candidate = clauses[0]
        candidate = re.sub(r"\s+", " ", candidate).strip()
        if candidate:
            return f"{candidate[:24]}…" if len(candidate) > 24 else candidate
    if attachments:
        first_att = attachments[0]
        if isinstance(first_att, Mapping):
            name = str(first_att.get("name") or "").strip()
            if name:
                return f"{name[:24]}…" if len(name) > 24 else name
    return "图片消息"


def normalize_chat_model_override(raw: Any) -> dict[str, str] | None:
    """Validate and normalize an optional per-session/per-message Supervisor model override."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("Invalid chat model_override")
    allowed = {"model", "reasoning_effort", "reasoning"}
    if set(raw) - allowed:
        raise ValueError("Invalid chat model_override")
    raw_model = raw.get("model")
    if not isinstance(raw_model, str) or not CHAT_MODEL_OVERRIDE_ID.fullmatch(raw_model.strip()):
        raise ValueError("Invalid chat model_override model")
    clean_model = raw_model.strip()
    raw_effort = raw.get("reasoning_effort") if raw.get("reasoning_effort") is not None else raw.get("reasoning")
    out: dict[str, str] = {"model": clean_model}
    if raw_effort is not None:
        if not isinstance(raw_effort, str):
            raise ValueError("Invalid chat model_override reasoning_effort")
        clean_effort = raw_effort.strip()
        if clean_effort:
            if not CHAT_REASONING_EFFORT.fullmatch(clean_effort):
                raise ValueError("Invalid chat model_override reasoning_effort")
            out["reasoning_effort"] = clean_effort
    return out


def normalize_chat_thread_id(raw: Any) -> str:
    """Validate and normalize an optional Supervisor conversation thread identifier."""
    if raw is None:
        return DEFAULT_CHAT_THREAD_ID
    if not isinstance(raw, str):
        raise ValueError("Invalid chat thread_id")
    cleaned = raw.strip()
    if not cleaned:
        return DEFAULT_CHAT_THREAD_ID
    if not CHAT_THREAD_ID.fullmatch(cleaned):
        raise ValueError("Invalid chat thread_id")
    return cleaned
MAX_CHAT_IMAGES = 4
MAX_CHAT_IMAGE_BYTES = 5 * 1024 * 1024
MAX_CHAT_TOTAL_IMAGE_BYTES = 12 * 1024 * 1024
CHAT_IMAGE_MIME_TO_EXT: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
_MAX_INSTANCES_CONFIG_BYTES = 16384


def sniff_image_mime(raw: bytes) -> str | None:
    """Detect supported raster image format from file magic bytes."""
    if len(raw) >= 8 and raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(raw) >= 3 and raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(raw) >= 6 and raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _sanitize_attachment_name(raw_name: Any, *, fallback_ext: str) -> str:
    text = str(raw_name or "").replace("\\", "/").split("/")[-1]
    cleaned = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127).strip()
    if not cleaned:
        return f"image.{fallback_ext}"
    return cleaned[:120]


def decode_chat_image_uploads(images: Any) -> list[dict[str, Any]]:
    """Validate and base64-decode uploaded chat images using strict size and magic-byte checks."""
    if images is None:
        return []
    if not isinstance(images, list):
        raise ValueError("Invalid chat image attachment format")
    if len(images) > MAX_CHAT_IMAGES:
        raise ValueError(f"At most {MAX_CHAT_IMAGES} images can be attached per message")
    decoded: list[dict[str, Any]] = []
    total_bytes = 0
    for item in images:
        if not isinstance(item, Mapping):
            raise ValueError("Invalid chat image attachment format")
        allowed_keys = {"name", "mime_type", "data_base64"}
        if set(item) - allowed_keys:
            raise ValueError("Invalid chat image attachment format")
        raw_b64 = item.get("data_base64")
        if not isinstance(raw_b64, str) or not raw_b64.strip():
            raise ValueError("Invalid chat image data")
        b64_text = raw_b64.strip()
        if b64_text.startswith("data:"):
            comma = b64_text.find(",")
            if comma < 0 or ";base64" not in b64_text[:comma].lower():
                raise ValueError("Invalid chat image data")
            b64_text = b64_text[comma + 1 :].strip()
        # Reject obviously oversized base64 strings before allocating decoded bytes.
        max_b64_len = ((MAX_CHAT_IMAGE_BYTES + 2) // 3) * 4 + 256
        if len(b64_text) > max_b64_len:
            raise ValueError("Chat image exceeds the 5 MiB size limit")
        try:
            raw = base64.b64decode(b64_text, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Invalid chat image data") from exc
        if not raw:
            raise ValueError("Invalid chat image data")
        if len(raw) > MAX_CHAT_IMAGE_BYTES:
            raise ValueError("Chat image exceeds the 5 MiB size limit")
        total_bytes += len(raw)
        if total_bytes > MAX_CHAT_TOTAL_IMAGE_BYTES:
            raise ValueError("Total attached images exceed the 12 MiB limit")
        declared_mime = item.get("mime_type")
        if declared_mime is not None:
            if not isinstance(declared_mime, str):
                raise ValueError("Unsupported chat image format")
            norm_declared = declared_mime.strip().lower()
            if norm_declared == "image/jpg":
                norm_declared = "image/jpeg"
            if norm_declared and norm_declared not in CHAT_IMAGE_MIME_TO_EXT:
                raise ValueError("Unsupported chat image format")
        sniffed = sniff_image_mime(raw)
        if sniffed is None or sniffed not in CHAT_IMAGE_MIME_TO_EXT:
            raise ValueError("Unsupported chat image format")
        ext = CHAT_IMAGE_MIME_TO_EXT[sniffed]
        decoded.append({
            "id": uuid.uuid4().hex,
            "name": _sanitize_attachment_name(item.get("name"), fallback_ext=ext),
            "mime_type": sniffed,
            "ext": ext,
            "size_bytes": len(raw),
            "bytes": raw,
        })
    return decoded


def parse_message_attachments(raw: Any) -> list[dict[str, Any]]:
    """Decode stored message attachment metadata safely."""
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
    elif isinstance(raw, list):
        parsed = raw
    else:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[dict[str, Any]] = []
    for item in parsed[:MAX_CHAT_IMAGES]:
        if not isinstance(item, Mapping):
            continue
        att_id = str(item.get("id") or "")
        mime = str(item.get("mime_type") or "")
        if not CHAT_ATTACHMENT_ID.fullmatch(att_id) or mime not in CHAT_IMAGE_MIME_TO_EXT:
            continue
        size = item.get("size_bytes")
        out.append({
            "id": att_id,
            "name": _sanitize_attachment_name(item.get("name"), fallback_ext=CHAT_IMAGE_MIME_TO_EXT[mime]),
            "mime_type": mime,
            "size_bytes": int(size) if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else 0,
        })
    return out


def read_chat_attachment_bytes(
    run_root: Path,
    attachment_id: str,
    *,
    expected_meta: Mapping[str, Any] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Read a validated chat image attachment from `<run_root>/chat-attachments/` without following symlinks."""
    if not isinstance(attachment_id, str) or not CHAT_ATTACHMENT_ID.fullmatch(attachment_id):
        raise KeyError("unknown chat attachment")
    resolved_root = run_root.resolve()
    attach_dir = run_root / "chat-attachments"
    if not attach_dir.is_dir() or attach_dir.is_symlink():
        raise KeyError("chat attachment not found")
    if not attach_dir.resolve().is_relative_to(resolved_root):
        raise ValueError("unsafe chat attachment path")
    candidate_exts: list[str] = []
    if isinstance(expected_meta, Mapping):
        exp_mime = str(expected_meta.get("mime_type") or "")
        if exp_mime in CHAT_IMAGE_MIME_TO_EXT:
            candidate_exts.append(CHAT_IMAGE_MIME_TO_EXT[exp_mime])
    for ext in CHAT_IMAGE_MIME_TO_EXT.values():
        if ext not in candidate_exts:
            candidate_exts.append(ext)
    target: Path | None = None
    for ext in candidate_exts:
        cand = attach_dir / f"{attachment_id}.{ext}"
        if cand.is_symlink():
            raise ValueError("unsafe chat attachment path")
        if cand.is_file():
            target = cand
            break
    if target is None:
        raise KeyError("chat attachment not found")
    resolved = target.resolve(strict=True)
    if not resolved.is_relative_to(resolved_root):
        raise ValueError("unsafe chat attachment path")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise KeyError("chat attachment not found")
        raw = stream.read(MAX_CHAT_IMAGE_BYTES + 1)
    if not raw or len(raw) > MAX_CHAT_IMAGE_BYTES:
        raise ValueError("Chat image exceeds the 5 MiB size limit")
    sniffed = sniff_image_mime(raw)
    if sniffed is None or sniffed not in CHAT_IMAGE_MIME_TO_EXT:
        raise ValueError("Unsupported chat image format")
    name = _sanitize_attachment_name(
        expected_meta.get("name") if isinstance(expected_meta, Mapping) else target.name,
        fallback_ext=CHAT_IMAGE_MIME_TO_EXT[sniffed],
    )
    return raw, {
        "id": attachment_id,
        "name": name,
        "mime_type": sniffed,
        "size_bytes": len(raw),
    }


def configured_instances_config_path(data_root: str | Path) -> Path:
    """Return the JSON configuration path persisting a custom instances root."""
    return Path(data_root) / "instances-config.json"


def read_configured_instances_dir(data_root: str | Path) -> Path | None:
    """Read a persisted custom instances directory if present and valid."""
    cfg_path = configured_instances_config_path(data_root)
    try:
        if not cfg_path.is_file() or cfg_path.is_symlink():
            return None
        with cfg_path.open("rb") as handle:
            raw = handle.read(_MAX_INSTANCES_CONFIG_BYTES + 1)
        if len(raw) > _MAX_INSTANCES_CONFIG_BYTES:
            return None
        doc = json.loads(raw.decode("utf-8"))
        if not isinstance(doc, dict):
            return None
        raw_dir = doc.get("instances_dir")
        if not isinstance(raw_dir, str) or not raw_dir.strip() or any(ord(c) < 32 for c in raw_dir):
            return None
        cand = Path(raw_dir.strip())
        if not cand.is_absolute() or cand.is_symlink():
            return None
        return cand
    except (OSError, ValueError):
        return None


def validate_instances_directory(selected_path: str | Path, *, application_root: str | Path) -> Path:
    """Validate and ensure a user-selected directory for storing migration instances."""
    raw = str(selected_path or "").strip()
    if not raw or len(raw) > 4096 or any(ord(ch) < 32 for ch in raw):
        raise ValueError("Invalid instances directory path")
    cand = Path(raw).expanduser()
    if not cand.is_absolute():
        raise ValueError("Instances directory path must be absolute")
    cand = Path(os.path.abspath(cand))
    app_root = Path(os.path.abspath(Path(application_root).expanduser())).resolve()
    if cand == app_root:
        cand = app_root / "instances"
    for entry in reversed((cand, *cand.parents)):
        if entry.exists() or entry.is_symlink():
            assert_no_reparse(entry)
            if entry != cand and not entry.is_dir():
                raise ValueError("Selected instances path ancestor is not a directory")
    if cand.exists() and not cand.is_dir():
        raise ValueError("Selected instances path is not a directory")
    broad = {Path(cand.anchor), Path.home().absolute()}
    if os.name == "nt":
        for env_key in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
            env_val = os.environ.get(env_key)
            if env_val:
                sys_dir = Path(os.path.abspath(env_val))
                if cand == sys_dir or sys_dir in cand.parents:
                    raise ValueError("Instances directory cannot be placed inside a Windows system folder")
    else:
        broad.update(Path(v) for v in ("/root", "/home", "/tmp", "/var", "/usr", "/etc", "/opt", "/mnt", "/media"))
    if cand in broad:
        raise ValueError("Please choose a dedicated directory rather than a drive root, user home, or system directory")
    if os.name == "nt":
        make_private_directory(cand)
    else:
        cand.mkdir(parents=True, exist_ok=True, mode=0o700)
    assert_no_reparse(cand)
    resolved = cand.resolve(strict=True)
    if resolved != cand:
        raise ValueError("Instances directory cannot traverse symbolic links or junctions")
    return resolved


def configure_local_instances_dir(
    data_root: str | Path,
    selected_path: str | Path,
) -> tuple[Path, str]:
    """Validate and persist a user-selected instances directory under ``data_root``."""
    app_root = Path(data_root).expanduser().resolve()
    validated = validate_instances_directory(selected_path, application_root=app_root)
    default_dir = (app_root / "instances").resolve()
    cfg_path = configured_instances_config_path(app_root)
    if cfg_path.is_symlink():
        raise ValueError("instances-config.json must not be a symbolic link")
    if validated == default_dir:
        cfg_path.unlink(missing_ok=True)
        return validated, "default"
    payload = json.dumps({"instances_dir": str(validated)}, ensure_ascii=False, indent=2) + "\n"
    atomic_write(cfg_path, payload.encode("utf-8"))
    return validated, "custom"


def clear_configured_instances_dir(data_root: str | Path) -> bool:
    """Remove any persisted custom instances directory binding."""
    cfg_path = configured_instances_config_path(data_root)
    if cfg_path.is_symlink():
        raise ValueError("instances-config.json must not be a symbolic link")
    try:
        cfg_path.unlink()
        return True
    except FileNotFoundError:
        return False
ALLOWED_RUN_ARTIFACTS = frozenset({
    "manifest-alignment-report.json",
    "neoforge-server-probe-report.json",
    "neoforge-client-probe-report.json",
    "mixin-target-check.json",
    "delivery-report.json",
    "locked-manifest.json",
})
_published: dict[str, Any] = {}
_publish_lock = threading.Lock()
_managed_stores: dict[str, Any] = {}


def read_json(path: Path, *, limit: int = MAX_JSON_BYTES) -> Any:
    if path.is_symlink():
        raise ValueError("application state must not be a symbolic link")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("application state exceeds its size limit")
    return json.loads(data)


_TOKEN_BREAKDOWN_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "reasoning_tokens",
)
_ROLE_UNIT_RE = re.compile(r"([A-Za-z0-9_]+\[[^\]/:]{1,96}\])")


def _build_token_breakdown(
    used_docs: list[Mapping[str, Any]],
    *,
    used_tokens: int | None,
) -> dict[str, Any]:
    """Build a normalized token/cache/reasoning breakdown from sdk_budgets used_json dicts."""
    empty: dict[str, Any] = {
        "input_tokens": None,
        "cache_creation_input_tokens": None,
        "cache_read_input_tokens": None,
        "total_input_tokens": None,
        "output_tokens": None,
        "reasoning_tokens": None,
        "visible_output_tokens": None,
        "total_tokens": used_tokens,
        "model_turns": None,
        "cache_hit_ratio": None,
        "reasoning_ratio": None,
        "breakdown_complete": False,
    }
    if not used_docs:
        return empty
    total_turns = sum(int(d.get("model_turns") or 0) for d in used_docs if isinstance(d, Mapping))
    has_any_breakdown = any(
        isinstance(d, Mapping) and any(k in d for k in _TOKEN_BREAKDOWN_KEYS)
        for d in used_docs
    )
    if not has_any_breakdown:
        if used_tokens == 0 and total_turns == 0:
            return {
                "input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "total_input_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "visible_output_tokens": 0,
                "total_tokens": 0,
                "model_turns": 0,
                "cache_hit_ratio": None,
                "reasoning_ratio": None,
                "breakdown_complete": True,
            }
        return empty

    sums = {k: 0 for k in _TOKEN_BREAKDOWN_KEYS}
    for doc in used_docs:
        if not isinstance(doc, Mapping):
            continue
        for key in _TOKEN_BREAKDOWN_KEYS:
            val = doc.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                sums[key] += val
    total_in = sums["input_tokens"] + sums["cache_creation_input_tokens"] + sums["cache_read_input_tokens"]
    out_tok = sums["output_tokens"]
    reas_tok = sums["reasoning_tokens"]
    visible_out = max(0, out_tok - reas_tok)
    accounted_total = total_in + out_tok
    eff_total = used_tokens if used_tokens is not None else accounted_total
    complete = (used_tokens is not None and accounted_total == used_tokens) or (used_tokens is None)
    return {
        "input_tokens": sums["input_tokens"],
        "cache_creation_input_tokens": sums["cache_creation_input_tokens"],
        "cache_read_input_tokens": sums["cache_read_input_tokens"],
        "total_input_tokens": total_in,
        "output_tokens": out_tok,
        "reasoning_tokens": reas_tok,
        "visible_output_tokens": visible_out,
        "total_tokens": eff_total,
        "model_turns": total_turns,
        "cache_hit_ratio": round(sums["cache_read_input_tokens"] / total_in, 6) if total_in > 0 else None,
        "reasoning_ratio": round(reas_tok / out_tok, 6) if out_tok > 0 else None,
        "breakdown_complete": bool(complete),
    }


def read_sdk_token_budget_readonly(run_dir: str | Path, run_id: str | None = None) -> dict[str, Any]:
    """Read token and call budget consumption strictly read-only from state.sqlite3."""
    root = Path(run_dir).resolve()
    db_path = sdk_state_db_path(root)
    result: dict[str, Any] = {
        "used_tokens": None,
        "max_tokens": None,
        "limit_tokens": None,
        "used_calls": None,
        "max_calls": None,
        "exhausted": False,
        "usage_complete": False,
        "token_breakdown": _build_token_breakdown([], used_tokens=None),
    }
    if not db_path.is_file() or db_path.is_symlink():
        return result
    try:
        conn = open_sdk_state_readonly(db_path)
        try:
            eff_id = run_id
            if eff_id is None:
                r = conn.execute("SELECT run_id FROM wf_runs ORDER BY created_at DESC LIMIT 1").fetchone()
                eff_id = str(r[0]) if r else None
            if eff_id is None:
                top_rows = conn.execute("SELECT used_json FROM sdk_budgets WHERE parent_scope_id IS NULL").fetchall()
                if top_rows:
                    docs = [json.loads(r[0]) if r[0] else {} for r in top_rows]
                    result["used_tokens"] = sum(int(d.get("tokens") or 0) for d in docs)
                    result["usage_complete"] = True
                    result["token_breakdown"] = _build_token_breakdown(docs, used_tokens=result["used_tokens"])
                return result
            brow = conn.execute(
                "SELECT limits_json, used_json FROM sdk_budgets WHERE scope_id = ?",
                (f"run:{eff_id}",),
            ).fetchone()
            extra_rows = conn.execute(
                "SELECT used_json FROM sdk_budgets WHERE root_run_id = ? AND parent_scope_id IS NULL AND scope_id != ?",
                (eff_id, f"run:{eff_id}"),
            ).fetchall()
            extra_docs = [json.loads(r[0]) if r[0] else {} for r in extra_rows]
            extra_tok = sum(int(d.get("tokens") or 0) for d in extra_docs)
            if brow is not None:
                spec = json.loads(brow["limits_json"]) if brow["limits_json"] else {}
                used = json.loads(brow["used_json"]) if brow["used_json"] else {}
                max_tok = spec.get("tokens")
                used_tok = used.get("tokens")
                max_calls = spec.get("agent_calls")
                used_calls = used.get("agent_calls")
                if isinstance(used_tok, int) and not isinstance(used_tok, bool):
                    result["used_tokens"] = used_tok + extra_tok
                    result["usage_complete"] = True
                    result["token_breakdown"] = _build_token_breakdown([used, *extra_docs], used_tokens=result["used_tokens"])
                if isinstance(max_tok, int) and not isinstance(max_tok, bool):
                    result["max_tokens"] = max_tok
                    result["limit_tokens"] = max_tok
                    if (result["used_tokens"] or 0) >= max_tok:
                        result["exhausted"] = True
                if isinstance(max_calls, int) and not isinstance(max_calls, bool):
                    result["max_calls"] = max_calls
                if isinstance(used_calls, int) and not isinstance(used_calls, bool):
                    result["used_calls"] = used_calls
                if isinstance(max_calls, int) and not isinstance(max_calls, bool) and isinstance(used_calls, int):
                    if max_calls >= 0 and used_calls >= max_calls:
                        result["exhausted"] = True
            elif extra_rows:
                result["used_tokens"] = extra_tok
                result["usage_complete"] = True
                result["token_breakdown"] = _build_token_breakdown(extra_docs, used_tokens=result["used_tokens"])
            if not result["exhausted"]:
                rrow = conn.execute(
                    "SELECT status, error_json FROM wf_runs WHERE run_id = ?",
                    (eff_id,),
                ).fetchone()
                if rrow is not None and str(rrow["status"] or "") == "failed" and rrow["error_json"]:
                    run_err = json.loads(rrow["error_json"])
                    if is_budget_exhausted_error(run_err):
                        err_code = str(
                            run_err.get("code")
                            or ((run_err.get("details") or {}).get("code") if isinstance(run_err.get("details"), Mapping) else "")
                            or ""
                        )
                        is_time_only_err = err_code in {"budget_seconds_exhausted", "budget_deadline_expired"}
                        if brow is None or not is_time_only_err:
                            result["exhausted"] = True
        finally:
            conn.close()
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return result
    return result


def read_sdk_token_breakdown_by_role_readonly(
    run_dir: str | Path,
    run_id: str | None = None,
    *,
    limit: int = 24,
) -> list[dict[str, Any]]:
    """Aggregate read-only per-role/unit token, cache hit, and reasoning metrics from sdk_budgets."""
    root = Path(run_dir).resolve()
    db_path = sdk_state_db_path(root)
    if not db_path.is_file() or db_path.is_symlink():
        return []
    try:
        conn = open_sdk_state_readonly(db_path)
        try:
            eff_id = run_id
            if eff_id is None:
                r = conn.execute("SELECT run_id FROM wf_runs ORDER BY created_at DESC LIMIT 1").fetchone()
                eff_id = str(r[0]) if r else None
            if eff_id is None:
                return []
            rows = conn.execute(
                "SELECT b.scope_id, b.used_json, i.agent, i.request_id "
                "FROM sdk_budgets b "
                "LEFT JOIN sdk_invocations i ON i.invocation_id = b.scope_id "
                "WHERE b.root_run_id = ? AND b.scope_id != ? "
                "AND (b.parent_scope_id IS NULL OR b.parent_scope_id = ?)",
                (eff_id, f"run:{eff_id}", f"run:{eff_id}"),
            ).fetchall()
        finally:
            conn.close()
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return []

    grouped_docs: dict[str, list[dict[str, Any]]] = {}
    grouped_meta: dict[str, dict[str, int]] = {}
    for scope_id, used_raw, agent, req_id in rows:
        try:
            used = json.loads(used_raw) if used_raw else {}
        except (ValueError, TypeError):
            continue
        if not isinstance(used, Mapping):
            continue
        req_text = str(req_id or "")
        match = _ROLE_UNIT_RE.search(req_text)
        role_label = match.group(1) if match else str(agent or str(scope_id).split("-", 1)[0] or "unknown")
        grouped_docs.setdefault(role_label, []).append(dict(used))
        meta = grouped_meta.setdefault(role_label, {"calls": 0, "model_turns": 0, "tokens": 0})
        meta["calls"] += 1
        meta["model_turns"] += int(used.get("model_turns") or 0)
        meta["tokens"] += int(used.get("tokens") or 0)

    entries: list[dict[str, Any]] = []
    for role_label, docs in grouped_docs.items():
        meta = grouped_meta[role_label]
        bd = _build_token_breakdown(docs, used_tokens=meta["tokens"])
        entries.append({
            **bd,
            "role": role_label,
            "calls": meta["calls"],
            "model_turns": meta["model_turns"],
        })
    entries.sort(key=lambda item: (int(item.get("total_tokens") or 0), item["calls"]), reverse=True)
    return entries[: max(1, int(limit))]


def _watchdog_terminal_or_suppressed(run_root: Path, instance_id: str, header: dict[str, Any] | None = None) -> bool:
    """Return True if independent watchdog is disabled, suppressed, or already terminal."""
    ctrl_path = run_root / "desktop-watchdog-control.json"
    if ctrl_path.is_file() and not ctrl_path.is_symlink():
        try:
            ctrl = read_json(ctrl_path, limit=65536)
            if isinstance(ctrl, dict) and ctrl.get("instance") == instance_id and ctrl.get("suppressed") is True:
                return True
        except Exception:
            pass
    wd_path = run_root / "desktop-watchdog-state.json"
    if wd_path.is_file() and not wd_path.is_symlink():
        try:
            wd = read_json(wd_path, limit=65536)
            if isinstance(wd, dict) and wd.get("instance") == instance_id and wd.get("state") == "terminal":
                return True
        except Exception:
            pass
    hdr = header
    if hdr is None:
        hdr_path = run_root / "run.json"
        if hdr_path.is_file() and not hdr_path.is_symlink():
            try:
                hdr = read_json(hdr_path, limit=262144)
            except Exception:
                hdr = None
    if isinstance(hdr, dict):
        wp = hdr.get("watchdog_policy")
        if isinstance(wp, dict) and wp.get("enabled") is True:
            return False
    return True


def _is_unrecoverable_failure(obs: Mapping[str, Any]) -> bool:
    return is_hard_stop_error(obs.get("error"))


def _predecessor_exit_unverified(obs: Mapping[str, Any]) -> bool:
    from .platform_runtime import driver_namespace_match, process_identity_state

    hist = obs.get("driver_history")
    if not isinstance(hist, Mapping):
        return bool(obs.get("driver_epoch"))
    if (
        obs.get("driver_owner") is None
        and isinstance(hist.get("released_at"), (int, float))
        and not isinstance(hist.get("released_at"), bool)
    ):
        return False
    if driver_namespace_match(hist) is False:
        return True
    pid = hist.get("pid")
    birth = hist.get("birth")
    if not isinstance(birth, str) or not birth:
        boot, ticks = hist.get("boot_id"), hist.get("start_ticks")
        if boot and ticks is not None:
            birth = f"{boot}:{ticks}"
    if type(pid) is int and pid > 0 and not birth:
        import psutil
        return psutil.pid_exists(pid)
    return process_identity_state(pid if type(pid) is int else None, birth if isinstance(birth, str) else None) is not False


def _projection_version(doc: dict[str, Any] | None, *, rev_key: str) -> tuple[int, int] | None:
    if not isinstance(doc, dict) or type(doc.get(rev_key)) is not int:
        return None
    gen = doc.get("generation")
    return (int(gen) if type(gen) is int else 1, int(doc[rev_key]))


def _is_stale_projection(
    previous: dict[str, Any] | None, *, run_id: str, run_id_key: str,
    state_key: str, rev_key: str, new_gen: int, new_rev: int | None, new_state: str,
) -> bool:
    if not isinstance(previous, dict) or previous.get(run_id_key) != run_id:
        return False
    prev_state = str(previous.get(state_key) or "")
    prev_ver = _projection_version(previous, rev_key=rev_key)
    new_ver = (new_gen, new_rev) if type(new_rev) is int else None
    if prev_state in ("cancelled", "succeeded"):
        if prev_ver is not None and new_ver is not None and new_ver[0] > prev_ver[0]:
            return False
        return new_state != prev_state or (prev_ver is not None and new_ver is not None and new_ver < prev_ver)
    return bool(prev_ver is not None and new_ver is not None and new_ver < prev_ver)


def publish_observation_binding(header: Mapping[str, Any], runtime: Any = None) -> None:
    """Copy the public SDK reader binding without opening a UI-side writer."""
    root = Path(header["run_dir"]).resolve()
    path = root / "artifacts" / "monitor" / "sdk-observation-binding.json"
    try:
        if path.resolve() != path.absolute():
            raise ValueError("unsafe SDK observation binding path")
        storage = getattr(runtime, "observation_storage", None) or {
            "mode": "single_db", "state_path": str(sdk_state_db_path(root)), "source_id": "modport-sdk-0.9",
        }
        atomic_json(path, {"run_id": header["run_id"], "storage": storage})
    except (OSError, ValueError) as error:
        note_desktop_error(header, "observation_binding", error)


def _read_optional_artifact_json(root: Path, filename: str, *, limit: int = 512 * 1024) -> dict[str, Any] | None:
    path = root / "artifacts" / filename
    if not path.is_file() or path.is_symlink():
        return None
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root.resolve()):
            return None
        doc = read_json(path, limit=limit)
        return doc if isinstance(doc, dict) else None
    except Exception:
        return None


def _read_delivery_summary(root: Path, header: Mapping[str, Any]) -> dict[str, Any]:
    """Read-only hard-gate proof, packaged JAR, and honest pending-verification summary."""
    req = header.get("request") if isinstance(header.get("request"), Mapping) else {}
    scope = str(req.get("validation_scope") or "full")
    delivery_doc = _read_optional_artifact_json(root, "delivery-report.json")
    align_doc = _read_optional_artifact_json(root, "manifest-alignment-report.json")
    server_doc = _read_optional_artifact_json(root, "neoforge-server-probe-report.json")
    client_doc = _read_optional_artifact_json(root, "neoforge-client-probe-report.json")
    mixin_doc = _read_optional_artifact_json(root, "mixin-target-check.json")

    def _gate_state(doc: dict[str, Any] | None, *, deferred: bool = False) -> str:
        if doc is None:
            return "deferred" if deferred else "pending"
        st = str(doc.get("status") or "").lower()
        if st == "passed":
            probe = doc.get("probe")
            if isinstance(probe, Mapping) and probe.get("process_executed") is False:
                return "failed"
            return "passed"
        if st in {"failed", "error", "blocked"}:
            return "failed"
        return "pending"

    align_state = _gate_state(align_doc)
    server_state = _gate_state(server_doc, deferred=(scope == "compile_package"))
    client_state = _gate_state(client_doc, deferred=(scope == "compile_package"))

    gates: list[dict[str, Any]] = [
        {
            "id": "manifest_alignment",
            "index": 1,
            "artifact": "manifest-alignment-report.json",
            "available": align_doc is not None,
            "status": align_state,
            "summary": align_doc.get("summary") if isinstance(align_doc, dict) else None,
            "errors": list(align_doc.get("errors") or ())[:6] if isinstance(align_doc, dict) else [],
            "metrics": {
                k: align_doc.get(k)
                for k in ("block_count", "item_count", "source_block_count", "source_item_count", "forge_import_count", "missing_entries")
                if isinstance(align_doc, dict) and k in align_doc
            },
        },
        {
            "id": "neoforge_server_probe",
            "index": 2,
            "artifact": "neoforge-server-probe-report.json",
            "available": server_doc is not None,
            "status": server_state,
            "summary": server_doc.get("summary") if isinstance(server_doc, dict) else None,
            "errors": list(server_doc.get("errors") or ())[:6] if isinstance(server_doc, dict) else [],
            "metrics": {
                k: server_doc.get(k)
                for k in ("loaded_mods", "registered_blocks", "registered_items")
                if isinstance(server_doc, dict) and k in server_doc
            },
        },
        {
            "id": "neoforge_client_probe",
            "index": 3,
            "artifact": "neoforge-client-probe-report.json",
            "available": client_doc is not None,
            "status": client_state,
            "summary": client_doc.get("summary") if isinstance(client_doc, dict) else None,
            "errors": list(client_doc.get("errors") or ())[:6] if isinstance(client_doc, dict) else [],
            "metrics": {
                k: client_doc.get(k)
                for k in ("reached_title", "item_models_checked", "creative_tabs_checked")
                if isinstance(client_doc, dict) and k in client_doc
            },
        },
    ]

    jars: list[dict[str, Any]] = []
    if isinstance(delivery_doc, dict) and isinstance(delivery_doc.get("exported_jars"), list):
        for item in delivery_doc["exported_jars"][:8]:
            if isinstance(item, Mapping) and item.get("name"):
                jars.append({
                    "name": str(item["name"]),
                    "relative_path": str(item.get("relative_path") or ""),
                    "size_bytes": item.get("size_bytes") if isinstance(item.get("size_bytes"), int) else None,
                })
    else:
        pkg_dir = root / "artifacts" / "packages"
        if pkg_dir.is_dir() and not pkg_dir.is_symlink():
            for cand in sorted(pkg_dir.rglob("*.jar"))[:8]:
                if cand.is_file() and not cand.is_symlink():
                    try:
                        jars.append({
                            "name": cand.name,
                            "relative_path": cand.relative_to(root).as_posix(),
                            "size_bytes": cand.stat().st_size,
                        })
                    except OSError:
                        pass

    pending_verification = (
        list(delivery_doc.get("pending_verification") or ())
        if isinstance(delivery_doc, dict) and isinstance(delivery_doc.get("pending_verification"), list)
        else ["custom_gameplay_semantics", "gui_visual_layout_and_interaction", "multiplayer_and_edge_case_interactions"]
    )
    diff_files: list[dict[str, Any]] = []
    if isinstance(delivery_doc, dict) and isinstance(delivery_doc.get("changed_files"), list):
        for entry in delivery_doc["changed_files"][:20]:
            if isinstance(entry, Mapping) and entry.get("path"):
                diff_files.append({
                    "path": str(entry["path"]),
                    "added": entry.get("added") if isinstance(entry.get("added"), int) else None,
                    "removed": entry.get("removed") if isinstance(entry.get("removed"), int) else None,
                    "note": str(entry.get("note") or ""),
                })

    passed_count = sum(1 for g in gates if g["status"] == "passed")
    return {
        "validation_scope": scope,
        "gates": gates,
        "passed_gates": passed_count,
        "total_gates": len(gates),
        "all_hard_gates_passed": passed_count == len(gates) if scope != "compile_package" else align_state == "passed",
        "jars": jars,
        "pending_verification": [str(x) for x in pending_verification[:8]],
        "diff_files": diff_files,
        "mixin_check_available": mixin_doc is not None,
        "mixin_mismatches": list(mixin_doc.get("mismatches") or ())[:8] if isinstance(mixin_doc, dict) else [],
        "delivery_report_available": delivery_doc is not None,
    }


def _read_graph_and_live_readonly(root: Path, run_id: str, *, web: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read-only task dependency graph and recent SDK invocations from state.sqlite3."""
    db_path = sdk_state_db_path(root)
    if not db_path.is_file() or db_path.is_symlink():
        return [], []
    nodes: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    try:
        from .native_projection import read_run_snapshot_readonly
        snapshot = read_run_snapshot_readonly(root, run_id)
        for task_id, task in (snapshot.get("tasks") or {}).items():
            if str(task_id).startswith("desktop.chat."):
                continue
            attempts = task.get("attempts") or ()
            last = attempts[-1] if attempts else {}
            cmd = last.get("command") if isinstance(last.get("command"), Mapping) else {}
            payload = cmd.get("payload") if isinstance(cmd.get("payload"), Mapping) else {}
            stage = str(payload.get("stage_id") or str(task_id).split(".")[0])
            res_val = ((last.get("result") or {}).get("value") or {}) if isinstance(last, Mapping) else {}
            res_val = res_val if isinstance(res_val, Mapping) else {}
            outputs = res_val.get("outputs") if isinstance(res_val.get("outputs"), Mapping) else {}
            refs = outputs.get("artifact_refs") if isinstance(outputs.get("artifact_refs"), Mapping) else {}
            exec_state = str(last.get("state") or "pending")
            display_map = {
                "planned": "queued", "queued": "queued", "leased": "queued", "running": "running", "succeeded": "completed",
                "failed": "failed", "cancelled": "cancelled", "recovery_required": "waiting",
                "rejected": "failed", "timed_out": "failed", "dead": "failed", "blocked": "waiting",
            }
            st = display_map.get(exec_state, "pending")
            if res_val.get("status") == "failed":
                st = "failed"
            elif res_val.get("status") == "blocked":
                st = "waiting"
            inner_payload = payload.get("payload") if isinstance(payload.get("payload"), Mapping) else {}
            definition = (inner_payload.get("development_task") or inner_payload.get("task") or {}) if isinstance(inner_payload, Mapping) else {}
            authored = (definition.get("title") or definition.get("objective")) if isinstance(definition, Mapping) else None
            objective = definition.get("objective") if isinstance(definition, Mapping) else None
            kernel = last.get("kernel_snapshot") if isinstance(last.get("kernel_snapshot"), Mapping) else {}
            paths = [str(p)[:240] for p in (outputs.get("paths") or ())[:12] if isinstance(p, str)]
            art_list = [
                {"name": str(k)[:80], "path": str(v.get("path"))[:240]}
                for k, v in list(refs.items())[:8]
                if isinstance(v, Mapping) and isinstance(v.get("path"), str)
            ]
            nodes.append({
                "id": str(task_id),
                "stage_id": stage,
                "label": str(authored or task_id)[:240],
                "objective": str(objective)[:600] if objective else None,
                "state": st,
                "dependencies": [str(d) for d in (task.get("dependencies") or ())[:24]],
                "attempt_count": len(attempts),
                "detail": str(res_val.get("detail") or "")[:1000],
                "error_code": str(res_val.get("error_code"))[:120] if res_val.get("error_code") else None,
                "updated_at": kernel.get("updated_at"),
                "paths": paths,
                "artifacts": art_list,
            })
    except Exception:
        nodes = []
    try:
        from .invocation_details import read_invocations
        events = read_invocations(root, run_id, web=web)
    except Exception:
        events = []
    return nodes, events


def _read_driver_health_summary(
    root: Path, instance_id: str, header: Mapping[str, Any], *, observation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    obs = observation if observation is not None else read_driver_observation_readonly(root, header.get("run_id"))
    hist = obs.get("driver_history") if isinstance(obs.get("driver_history"), Mapping) else {}
    wd_path = root / "desktop-watchdog-state.json"
    wd = None
    if wd_path.is_file() and not wd_path.is_symlink():
        try:
            wd = read_json(wd_path, limit=65536)
        except Exception:
            wd = None
    ctrl_path = root / "desktop-watchdog-control.json"
    ctrl = None
    if ctrl_path.is_file() and not ctrl_path.is_symlink():
        try:
            ctrl = read_json(ctrl_path, limit=65536)
        except Exception:
            ctrl = None
    if not isinstance(wd, dict) or wd.get("instance") != instance_id or wd.get("execution_run_id") != header.get("run_id"):
        wd = {}
    hb = hist.get("heartbeat_at") or hist.get("updated_at")
    age = max(0.0, time.time() - float(hb)) if isinstance(hb, (int, float)) and not isinstance(hb, bool) else None
    suppressed = bool(isinstance(ctrl, dict) and ctrl.get("suppressed") is True)
    active = bool(obs.get("lease_held"))
    identity = "alive" if active else "unknown"
    if not active and (hist.get("released_at") is not None or obs.get("driver_owner", True) is None):
        identity = "dead"
    elif not active and wd.get("driver_identity") == "dead":
        identity = "dead"
    start = obs.get("run_updated_at") or header.get("started_at")
    grace = type(start) in (float, int) and 0 <= time.time() - start < 30
    stalled = (obs.get("status") == "running" and not active and not grace
               and not obs.get("open_waits") and not suppressed)
    return {
        "driver_identity": identity,
        "worker_active": active,
        "stalled_without_worker": stalled,
        "lease_held": active,
        "status": str(obs.get("status") or "unknown"),
        "heartbeat_age_seconds": round(age, 1) if age is not None else None,
        "watchdog_state": "suppressed" if suppressed else (str(wd.get("state")) if isinstance(wd, dict) and wd.get("state") else "unknown"),
    }


def _execution_liveness(root: Path, header: Mapping[str, Any], value: dict[str, Any]) -> str | None:
    """Add bounded read-only process facts without changing Run lifecycle state."""
    from .lifecycle import read_run_availability

    now = time.time()
    items = [item for group in value.get("stages", {}).values() for item in group.get("items", [])]
    active = []
    for item in items:
        item.setdefault("sdk_state", "running" if item.get("state") == "running" else item.get("state"))
        item.setdefault("sdk_active_agents", item.get("active_agents", 0))
        item["worker_process"] = {
            "state": "unknown",
            "reason": (
                "sdk_execution_terminal_process_cleanup_unknown"
                if item["sdk_state"] in TERMINAL | {"timed_out", "dead", "rejected"}
                else "worker_not_observed"
            ),
            "observed_at": now,
        }
        item["active_agents"] = None if item["sdk_active_agents"] else 0
        if item["sdk_active_agents"]:
            active.append(item)
    value["sdk_state"] = value.get("sdk_state", value["status"])
    if active and value["status"] not in TERMINAL:
        try:
            observed = read_run_availability(root, header["run_id"], sample_limit=100, effect_scan_limit=0)
            value["sdk_state"] = observed.run_state
            value["sdk_observed_at"] = observed.observed_at
            summaries = {item.execution_id: item for item in observed.summaries}
            for item in active[:16]:
                summary = summaries.get(item.get("execution_id"))
                if summary is None or summary.task_id != item["id"]:
                    item["worker_process"]["reason"] = "current_sdk_execution_not_observed"
                    continue
                item["sdk_state"] = summary.state
                if summary.state != "running":
                    item["sdk_active_agents"] = item["active_agents"] = 0
                    item["worker_process"]["reason"] = "sdk_execution_not_running"
        except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as error:
            value["execution_observation_error"] = f"{type(error).__name__}: {str(error)[:1000]}"
    live = sum(item["active_agents"] == 1 for item in active)
    interrupted = sum(item["worker_process"]["state"] == "exited" for item in active)
    unknown = sum(item["active_agents"] is None for item in active)
    value["execution_health"] = {
        "state": "interrupted" if interrupted else "unknown" if unknown else "running" if live else "idle",
        "observed_live_agents": live, "interrupted_agents": interrupted, "unknown_agents": unknown,
        "sdk_active_agents": sum(bool(item["sdk_active_agents"]) for item in active), "observed_at": now,
    }
    if interrupted:
        return "SDK 任务仍显示运行，但已观察到工作进程退出；实际执行已中断，行为验收仍未验证。"
    if unknown:
        return "SDK 任务调度状态与进程存活状态独立；部分工作进程的当前存活状态未知。"
    return None


def note_desktop_error(header: Mapping[str, Any], phase: str, error: BaseException, *, revision: Any = None) -> None:
    try:
        import warnings
        from .telemetry import redact

        warnings.warn(
            f"desktop.{phase} error ({header.get('run_id')}, rev={revision}): {type(error).__name__}: {redact(str(error))}",
            RuntimeWarning,
        )
    except Exception:
        pass


def publish_snapshot_safely(header: Mapping[str, Any], snapshot: Mapping[str, Any], *, force: bool = False) -> None:
    try:
        publish_snapshot(header, snapshot, force=force)
    except Exception as error:
        note_desktop_error(header, "projection", error, revision=snapshot.get("revision"))


class DesktopState:
    def __init__(self, data_root: str | Path):
        self.root = Path(data_root).expanduser().resolve()
        if any(ord(char) < 32 for char in str(self.root)):
            raise ValueError("application root must not contain control characters")
        if os.name == "nt":
            from .platform_files import make_private_directory

            make_private_directory(self.root)
        else:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.default_instances = self.root / "instances"
        self.default_instances.mkdir(exist_ok=True, mode=0o700)
        self.instances = self.default_instances
        self.instances_source = "default"
        self.refresh_instances_dir()
        self.database = self.root / "desktop.sqlite3"
        if self.database.is_symlink() or self.default_instances.is_symlink() or self.instances.is_symlink():
            raise ValueError("application directories must not be symbolic links")
        self._bootstrap_lock = threading.Lock()
        self._bootstrap_live: dict[str, dict[str, Any]] = {}
        with self.transaction() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS instances ("
                "id TEXT PRIMARY KEY, project_name TEXT NOT NULL, created REAL NOT NULL, "
                "launch_error TEXT, supervisor TEXT)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS messages ("
                "id TEXT PRIMARY KEY, instance TEXT NOT NULL, content TEXT NOT NULL, "
                "created REAL NOT NULL, state TEXT NOT NULL, task_id TEXT, reply TEXT, error TEXT)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS workspace_reservations ("
                "path TEXT PRIMARY KEY, instance TEXT NOT NULL UNIQUE)"
            )

            connection.execute("CREATE TABLE IF NOT EXISTS create_operations (operation_id TEXT PRIMARY KEY, "
                               "request_json TEXT NOT NULL, instance TEXT NOT NULL UNIQUE, plan_json TEXT NOT NULL)")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS chat_threads ("
                "instance TEXT NOT NULL, thread_id TEXT NOT NULL, "
                "title TEXT NOT NULL, title_source TEXT NOT NULL DEFAULT 'fallback', "
                "created REAL NOT NULL, updated REAL NOT NULL, "
                "PRIMARY KEY (instance, thread_id))"
            )
            migrations = {
                "instances": {"phase": "TEXT NOT NULL DEFAULT 'ready'", "marker_json": "TEXT",
                              "desired_state": "TEXT NOT NULL DEFAULT 'running'", "control_rev": "INTEGER NOT NULL DEFAULT 0",
                              "instance_dir": "TEXT"},
                "messages": {
                    "request_id": "TEXT",
                    "payload_json": "TEXT",
                    "claim_id": "TEXT",
                    "attachments_json": "TEXT",
                    "error_code": "TEXT",
                    "error_model": "TEXT",
                    "thread_id": "TEXT",
                    "dispatch_mode": "TEXT NOT NULL DEFAULT 'driver'",
                    "model_override_json": "TEXT",
                },
                "workspace_reservations": {"version": "TEXT NOT NULL DEFAULT 'legacy'"},
            }
            for table, columns in migrations.items():
                current = {r["name"] for r in connection.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in current:
                        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def refresh_instances_dir(self) -> tuple[Path, str]:
        configured = read_configured_instances_dir(self.root)
        if configured is not None:
            try:
                validated = validate_instances_directory(configured, application_root=self.root)
                if validated != self.default_instances.resolve():
                    self.instances = validated
                    self.instances_source = "custom"
                    return self.instances, self.instances_source
            except (OSError, ValueError):
                pass
        self.default_instances.mkdir(exist_ok=True, mode=0o700)
        self.instances = self.default_instances
        self.instances_source = "default"
        return self.instances, self.instances_source

    def creation(self, operation_id: str, request_json: str):
        with self.transaction() as db:
            op = db.execute("SELECT * FROM create_operations WHERE operation_id=?", (operation_id,)).fetchone()
        if op and op["request_json"] != request_json:
            from .desktop_i18n import t
            raise ValueError(t("该 operation_id 已绑定不同的创建参数。"))
        return dict(op) if op else None

    @staticmethod
    def _initial_bootstrap_doc(instance: str, plan: Mapping[str, Any], *, now: float) -> dict[str, Any]:
        req = plan.get("request") if isinstance(plan.get("request"), Mapping) else {}
        src_mc = req.get("source_minecraft") or "?"
        src_ld = req.get("source_loader") or "forge"
        tgt_mc = req.get("target_minecraft") or "?"
        tgt_ld = req.get("target_loader") or "neoforge"
        is_local = bool(plan.get("path"))
        ws_detail = (
            f"准备本地源码工作区（策略：{plan.get('workspace_mode') or 'copy'}）"
            if is_local
            else f"登记远程 Git 仓库：{req.get('source_repository') or 'remote'}"
        )
        return {
            "active": True,
            "phase": "preparing",
            "revision": 1,
            "current_step": "workspace",
            "error": None,
            "steps": [
                {
                    "id": "validate",
                    "state": "completed",
                    "detail": f"已校验迁移参数并锁定实例 {instance}（{src_mc} {src_ld} → {tgt_mc} {tgt_ld}）",
                    "updated_at": now,
                },
                {
                    "id": "workspace",
                    "state": "running",
                    "detail": ws_detail,
                    "updated_at": now,
                },
                {"id": "artifacts", "state": "pending", "detail": None, "updated_at": None},
                {"id": "git_store", "state": "pending", "detail": None, "updated_at": None},
                {"id": "driver", "state": "pending", "detail": None, "updated_at": None},
            ],
            "logs": [
                {
                    "seq": 1,
                    "step": "validate",
                    "level": "success",
                    "text": f"已校验迁移参数并分配隔离实例：{src_mc} ({src_ld}) → {tgt_mc} ({tgt_ld})",
                    "timestamp": now,
                },
                {
                    "seq": 2,
                    "step": "workspace",
                    "level": "info",
                    "text": ws_detail,
                    "timestamp": now,
                },
            ],
        }

    def record_bootstrap_event(
        self,
        instance: str,
        step_id: str,
        text: str,
        *,
        state: str = "running",
        level: str = "info",
        phase: str | None = None,
        error: str | None = None,
        active: bool | None = None,
        persist: bool = False,
        launch_error: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._bootstrap_lock:
            doc = self._bootstrap_live.get(instance)
            if doc is None:
                try:
                    rec = self.get(instance)
                    raw_marker = json.loads(rec.get("marker_json") or "{}")
                    saved = raw_marker.get("bootstrap")
                except Exception:
                    saved = None
                if isinstance(saved, Mapping):
                    doc = json.loads(json.dumps(saved))
                else:
                    doc = {
                        "active": True,
                        "phase": phase or "submitting",
                        "revision": 0,
                        "current_step": step_id,
                        "error": None,
                        "steps": [
                            {"id": sid, "state": "pending", "detail": None, "updated_at": None}
                            for sid in ("validate", "workspace", "artifacts", "git_store", "driver")
                        ],
                        "logs": [],
                    }
                self._bootstrap_live[instance] = doc

            doc["revision"] = int(doc.get("revision") or 0) + 1
            if phase is not None:
                doc["phase"] = phase
            if active is not None:
                doc["active"] = bool(active)
            doc["current_step"] = step_id
            if error is not None:
                doc["error"] = str(error)[:1000]
            steps = doc.setdefault("steps", [])
            step_order = ["validate", "workspace", "artifacts", "git_store", "driver"]
            target_idx = step_order.index(step_id) if step_id in step_order else -1
            found = False
            for entry in steps:
                if not isinstance(entry, dict):
                    continue
                sid = entry.get("id")
                if sid == step_id:
                    entry["state"] = state
                    entry["detail"] = str(text)[:500]
                    entry["updated_at"] = now
                    found = True
                elif (
                    target_idx > 0
                    and sid in step_order
                    and step_order.index(sid) < target_idx
                    and entry.get("state") in {"pending", "running"}
                    and state in {"running", "completed"}
                ):
                    entry["state"] = "completed"
                    entry["updated_at"] = entry.get("updated_at") or now
            if not found:
                steps.append({"id": step_id, "state": state, "detail": str(text)[:500], "updated_at": now})

            logs = doc.setdefault("logs", [])
            next_seq = (int(logs[-1].get("seq") or len(logs)) + 1) if logs and isinstance(logs[-1], Mapping) else (len(logs) + 1)
            logs.append(
                {
                    "seq": next_seq,
                    "step": step_id,
                    "level": level,
                    "text": str(text)[:600],
                    "timestamp": now,
                }
            )
            if len(logs) > 48:
                del logs[:-48]
            snapshot_copy = json.loads(json.dumps(doc))

        if persist or launch_error is not None:
            try:
                with self.transaction() as db:
                    row = db.execute("SELECT marker_json FROM instances WHERE id=?", (instance,)).fetchone()
                    if row is not None:
                        marker = json.loads(row["marker_json"] or "{}")
                        marker["bootstrap"] = snapshot_copy
                        if launch_error is not None:
                            db.execute(
                                "UPDATE instances SET marker_json=?, launch_error=? WHERE id=?",
                                (json.dumps(marker), str(launch_error)[:1500], instance),
                            )
                        else:
                            db.execute(
                                "UPDATE instances SET marker_json=? WHERE id=?",
                                (json.dumps(marker), instance),
                            )
            except Exception:
                pass
        return snapshot_copy

    def _project_bootstrap(
        self,
        instance_id: str,
        record: Mapping[str, Any],
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self._bootstrap_lock:
            live = self._bootstrap_live.get(instance_id)
            doc = json.loads(json.dumps(live)) if isinstance(live, Mapping) else None
        if doc is None:
            meta = metadata
            if meta is None:
                try:
                    meta = json.loads(record.get("marker_json") or "{}")
                except Exception:
                    meta = {}
            saved = meta.get("bootstrap") if isinstance(meta, Mapping) else None
            if isinstance(saved, Mapping):
                doc = json.loads(json.dumps(saved))
        phase = str(record.get("phase") or "ready")
        err = record.get("launch_error")
        if doc is None:
            if phase not in {"preparing", "preparing_workspace", "submitting", "launching", "abandoned"} and not err:
                return None
            now = float(record.get("created") or time.time())
            is_failed = phase == "abandoned" or bool(err)
            doc = {
                "active": not is_failed,
                "phase": phase,
                "revision": 1,
                "current_step": "git_store" if phase == "submitting" else ("driver" if phase == "launching" else "workspace"),
                "error": str(err)[:1000] if err else ("初始化已中止" if phase == "abandoned" else None),
                "steps": [
                    {"id": "validate", "state": "completed", "detail": None, "updated_at": now},
                    {
                        "id": "workspace",
                        "state": "failed" if (is_failed and phase in {"preparing", "preparing_workspace", "abandoned"}) else ("completed" if phase in {"submitting", "launching", "ready"} else "running"),
                        "detail": None,
                        "updated_at": now,
                    },
                    {
                        "id": "artifacts",
                        "state": "completed" if phase in {"launching", "ready"} else ("running" if phase == "submitting" else "pending"),
                        "detail": None,
                        "updated_at": now if phase in {"submitting", "launching", "ready"} else None,
                    },
                    {
                        "id": "git_store",
                        "state": "failed" if (is_failed and phase == "submitting") else ("completed" if phase in {"launching", "ready"} else ("running" if phase == "submitting" else "pending")),
                        "detail": None,
                        "updated_at": now if phase in {"submitting", "launching", "ready"} else None,
                    },
                    {
                        "id": "driver",
                        "state": "failed" if (is_failed and phase in {"launching", "ready"}) else ("running" if phase in {"launching", "ready"} else "pending"),
                        "detail": str(err)[:500] if err else None,
                        "updated_at": now if phase in {"launching", "ready"} else None,
                    },
                ],
                "logs": [],
            }
        doc["phase"] = phase
        if err and not doc.get("error"):
            doc["error"] = str(err)[:1000]
        if phase == "abandoned" or doc.get("error"):
            doc["active"] = False
        else:
            doc["active"] = True
        return doc

    def begin_creation(self, operation_id, request_json, instance, name, plan, workspace_path):
        now = time.time()
        req = plan.get("request") if isinstance(plan.get("request"), Mapping) else {}
        request_preview = {
            "mod_id": req.get("mod_id"),
            "source_minecraft": req.get("source_minecraft"),
            "target_minecraft": req.get("target_minecraft"),
            "source_loader": req.get("source_loader"),
            "target_loader": req.get("target_loader"),
            "source_loader_version": req.get("source_loader_version"),
            "target_loader_version": req.get("target_loader_version"),
            "validation_scope": req.get("validation_scope"),
            "workflow_mode": req.get("workflow_mode"),
            "budget": req.get("budget") if isinstance(req.get("budget"), Mapping) else {},
            "workspace_mode": plan.get("workspace_mode"),
            "branch": plan.get("branch"),
        }
        target_instance_dir = (self.instances / instance).resolve()
        bootstrap_doc = self._initial_bootstrap_doc(instance, plan, now=now)
        marker = {
            "id": instance,
            "application_root": str(self.root),
            "instance_dir": str(target_instance_dir),
            "source_identity_notice": plan["notice"],
            "source_details": None,
            "request_preview": request_preview,
            "bootstrap": bootstrap_doc,
        }
        with self._bootstrap_lock:
            self._bootstrap_live[instance] = json.loads(json.dumps(bootstrap_doc))
        with self.transaction() as db:
            db.execute("INSERT INTO create_operations VALUES (?,?,?,?)",
                       (operation_id, request_json, instance, json.dumps(plan)))
            db.execute(
                "INSERT INTO instances(id,project_name,created,phase,marker_json,instance_dir) VALUES (?,?,?,'preparing',?,?)",
                (instance, name, now, json.dumps(marker), str(target_instance_dir)),
            )
            if workspace_path:
                self._reserve(db, instance, Path(workspace_path).resolve())

    def set_phase(self, instance, phase):
        with self.transaction() as db:
            db.execute("UPDATE instances SET phase=? WHERE id=?", (phase, instance))

    def creation_operation_id(self, instance: str) -> str | None:
        with self.transaction() as db:
            row = db.execute("SELECT operation_id FROM create_operations WHERE instance=?", (instance,)).fetchone()
        return str(row["operation_id"]) if row and row["operation_id"] else None

    def abandon_preparation(self, instance):
        root = self.run_dir(instance)
        if (root / "run.json").is_file():
            return False
        with self.transaction() as db:
            if db.execute(
                "UPDATE instances SET phase='abandoned', desired_state='stopped' "
                "WHERE id=? AND phase IN ('preparing', 'preparing_workspace', 'submitting')",
                (instance,),
            ).rowcount:
                db.execute("DELETE FROM workspace_reservations WHERE instance=?", (instance,))
                return True
        return False

    def request_stop(self, instance):
        with self.transaction() as db:
            db.execute("UPDATE instances SET desired_state='stopped',control_rev=control_rev+1 WHERE id=?", (instance,))

    @contextmanager
    def transaction(self):
        connection = sqlite3.connect(self.database, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def run_dir(self, instance_id: str) -> Path:
        if not isinstance(instance_id, str) or not INSTANCE_ID.fullmatch(instance_id):
            raise KeyError("unknown migration instance")
        recorded_dir: str | None = None
        if self.database.is_file() and not self.database.is_symlink():
            try:
                conn = sqlite3.connect(self.database, timeout=5)
                try:
                    row = conn.execute("SELECT instance_dir FROM instances WHERE id=?", (instance_id,)).fetchone()
                    if row and isinstance(row[0], str) and row[0].strip():
                        recorded_dir = row[0].strip()
                finally:
                    conn.close()
            except sqlite3.Error:
                recorded_dir = None
        if recorded_dir:
            path = Path(recorded_dir)
            parent = path.parent
            if not path.is_absolute() or path.name != instance_id or path.is_symlink() or parent.is_symlink() or path.resolve().parent != parent.resolve():
                raise ValueError("unsafe migration instance directory")
            return path
        active_cand = self.instances / instance_id
        default_cand = self.default_instances / instance_id
        if not active_cand.exists() and default_cand.exists():
            path = default_cand
            base = self.default_instances
        else:
            path = active_cand
            base = self.instances
        if path.is_symlink() or path.resolve().parent != base.resolve():
            raise ValueError("unsafe migration instance directory")
        return path

    def get(self, instance_id: str) -> dict[str, Any]:
        self.run_dir(instance_id)
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM instances WHERE id=?", (instance_id,)).fetchone()
        if row is None:
            raise KeyError("unknown migration instance")
        return dict(row)

    def _authoritative_sdk_status(self, instance_id: str) -> str | None:
        root = self.run_dir(instance_id)
        obs = read_driver_observation_readonly(root)
        st = obs.get("status")
        return str(st) if isinstance(st, str) and st != "unknown" else None

    def register(
        self, instance_id: str, project_name: str, *,
        source_identity_notice: str | None = None, source_details: Any = None,
    ) -> None:
        root = self.run_dir(instance_id)
        with self._bootstrap_lock:
            live_boot = json.loads(json.dumps(self._bootstrap_live[instance_id])) if instance_id in self._bootstrap_live else None
        with self.transaction() as connection:
            existing_row = connection.execute("SELECT marker_json FROM instances WHERE id=?", (instance_id,)).fetchone()
            existing_marker = json.loads(existing_row["marker_json"] or "{}") if existing_row and existing_row["marker_json"] else {}
            marker = {
                **existing_marker,
                "id": instance_id,
                "application_root": str(self.root),
                "instance_dir": str(root.resolve()),
                "source_identity_notice": source_identity_notice,
                "source_details": source_details,
            }
            if live_boot is not None:
                marker["bootstrap"] = live_boot
            connection.execute(
                "INSERT INTO instances(id,project_name,created,marker_json,instance_dir) VALUES (?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET marker_json=excluded.marker_json, "
                "instance_dir=COALESCE(instances.instance_dir, excluded.instance_dir)",
                (instance_id, project_name, time.time(), json.dumps(marker), str(root.resolve())),
            )
        atomic_json(root / "desktop-instance.json", marker)

    @staticmethod
    def _reserve(connection, instance_id, resolved):
        for row in connection.execute("SELECT path,instance FROM workspace_reservations"):
            other = Path(row["path"])
            if row["instance"] == instance_id and other == resolved:
                return
            if row["instance"] == instance_id or resolved == other or resolved in other.parents or other in resolved.parents:
                raise ValueError("该目录与另一迁移实例的开发区重叠；请先结束该实例或选择独立开发区。")
        connection.execute("INSERT INTO workspace_reservations(path,instance,version) VALUES (?,?,?)",
                           (str(resolved), instance_id, uuid.uuid4().hex))

    def reserve_workspace(self, instance_id: str, path: str | Path) -> None:
        self.run_dir(instance_id)
        resolved = Path(path).resolve(strict=True)
        with self.transaction() as db:
            self._reserve(db, instance_id, resolved)

    def release_workspace(self, instance_id: str) -> None:
        self.release_workspace_if_quiescent(instance_id, self.run_dir(instance_id))

    def ensure_workspace_reserved(self, instance_id: str, path: str | Path) -> None:
        self.reserve_workspace(instance_id, path)

    def release_workspace_if_quiescent(
        self, instance_id: str, run_root: str | Path, *,
        state: str | None = None, watchdog_terminal: bool = False, expected_epoch: int | None = None,
    ) -> bool:
        """Release direct workspace reservation only when all 4 quiescence & terminal conditions hold."""
        root = Path(run_root).resolve()
        from .evidence import workspace_lock
        from .runner import DriverLeaseBusyError, hold_driver_lock_nonblocking

        if root != self.run_dir(instance_id).resolve():
            return False
        observed = read_driver_observation_readonly(root)
        if not observed.get("run_id") or observed.get("lease_held") or expected_epoch is not None and expected_epoch != observed.get("reopen_epoch"):
            return False
        with self.transaction() as db:
            reservation = db.execute("SELECT version FROM workspace_reservations WHERE instance=?", (instance_id,)).fetchone()
        if reservation is None:
            return False
        try:
            with workspace_lock(root / ".locks" / "continuation", blocking=False), hold_driver_lock_nonblocking(root):
                obs = read_driver_observation_readonly(root)
                if (obs.get("run_id") != observed["run_id"] or obs.get("reopen_epoch") != observed.get("reopen_epoch")
                        or _predecessor_exit_unverified(obs)):
                    return False
                status = obs.get("status")
                if not (status in IRREVERSIBLE_TERMINAL or status == "failed" and (watchdog_terminal or _is_unrecoverable_failure(obs))):
                    return False
                with self.transaction() as db:
                    return bool(db.execute("DELETE FROM workspace_reservations WHERE instance=? AND version=?",
                                           (instance_id, reservation["version"])).rowcount)
        except (BlockingIOError, DriverLeaseBusyError):
            return False

    def update_supervisor_atomic(self, instance_id: str, updater: Any, *, error: Any = False) -> dict[str, Any]:
        """Atomically read-modify-write `instances.supervisor` inside `BEGIN IMMEDIATE`, querying SDK authority."""
        auth_status = self._authoritative_sdk_status(instance_id)
        with self.transaction() as connection:
            row = connection.execute("SELECT supervisor FROM instances WHERE id=?", (instance_id,)).fetchone()
            if row is None:
                raise KeyError("unknown migration instance")
            current = json.loads(row["supervisor"]) if row["supervisor"] else {}
            updated = updater(dict(current), auth_status)
            if updated is None:
                return dict(current)
            encoded = json.dumps(updated)
            if error is False:
                connection.execute("UPDATE instances SET supervisor=? WHERE id=?", (encoded, instance_id))
            else:
                connection.execute("UPDATE instances SET supervisor=?, launch_error=? WHERE id=?", (encoded, error, instance_id))
            return dict(updated)

    def update_launch(self, instance_id: str, *, supervisor: Any = None, error: Any = False) -> None:
        with self.transaction() as connection:
            encoded = json.dumps(supervisor) if supervisor else None
            if error is False:
                connection.execute("UPDATE instances SET supervisor=COALESCE(?,supervisor) WHERE id=?", (encoded, instance_id))
            else:
                connection.execute("UPDATE instances SET supervisor=COALESCE(?,supervisor), launch_error=? WHERE id=?", (encoded, error, instance_id))

    def recent(self, limit: int = 25) -> list[dict[str, Any]]:
        with self.transaction() as connection:
            rows = connection.execute("SELECT * FROM instances ORDER BY created DESC LIMIT ?", (limit,)).fetchall()
            msg_stats = {
                r["instance"]: (int(r["cnt"]), r["latest"])
                for r in connection.execute(
                    "SELECT instance, COUNT(*) AS cnt, MAX(created) AS latest FROM messages GROUP BY instance"
                ).fetchall()
            }
            threads_by_instance = self._build_chat_threads_for_instances(
                connection,
                [r["id"] for r in rows],
            )
        result = []
        for record in rows:
            inst_id = record["id"]
            cnt, latest = msg_stats.get(inst_id, (0, None))
            meta_extra: dict[str, Any] = {
                "created_at": record["created"],
                "message_count": cnt,
                "last_message_at": latest,
                "chat_threads": threads_by_instance.get(inst_id, []),
            }
            try:
                status = self.status(inst_id)
                req = status.get("request") if isinstance(status.get("request"), Mapping) else {}
                ws = status.get("workspace") if isinstance(status.get("workspace"), Mapping) else {}
                result.append({
                    "id": status["id"],
                    "project_name": status["project_name"],
                    "status": status["status"],
                    "source_minecraft": req.get("source_minecraft"),
                    "target_minecraft": req.get("target_minecraft"),
                    "source_loader": req.get("source_loader"),
                    "target_loader": req.get("target_loader"),
                    "branch": ws.get("branch"),
                    "acceptance_status": status.get("acceptance_status"),
                    **meta_extra,
                })
            except (OSError, ValueError, KeyError):
                result.append({"id": inst_id, "project_name": record["project_name"], "status": "unknown", **meta_extra})
        return result

    def get_chat_thread(self, instance_id: str, thread_id: str) -> dict[str, Any] | None:
        clean_tid = normalize_chat_thread_id(thread_id)
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT instance, thread_id, title, title_source, created, updated "
                "FROM chat_threads WHERE instance=? AND thread_id=?",
                (instance_id, clean_tid),
            ).fetchone()
        return dict(row) if row else None

    def set_chat_thread_title(
        self,
        instance_id: str,
        thread_id: str,
        title: str,
        *,
        source: str = "llm",
        now: float | None = None,
    ) -> bool:
        if source not in {"llm", "fallback"}:
            raise ValueError("Invalid chat thread title source")
        clean_tid = normalize_chat_thread_id(thread_id)
        clean_title = str(title or "").strip()[:80]
        if not clean_title:
            return False
        ts = time.time() if now is None else float(now)
        with self.transaction() as connection:
            if source == "fallback":
                cur = connection.execute(
                    "INSERT INTO chat_threads(instance, thread_id, title, title_source, created, updated) "
                    "VALUES (?, ?, ?, 'fallback', ?, ?) "
                    "ON CONFLICT(instance, thread_id) DO UPDATE SET "
                    "title=CASE WHEN chat_threads.title_source='llm' THEN chat_threads.title ELSE excluded.title END, "
                    "title_source=CASE WHEN chat_threads.title_source='llm' THEN 'llm' ELSE 'fallback' END, "
                    "updated=MAX(chat_threads.updated, excluded.updated)",
                    (instance_id, clean_tid, clean_title, ts, ts),
                )
            else:
                cur = connection.execute(
                    "INSERT INTO chat_threads(instance, thread_id, title, title_source, created, updated) "
                    "VALUES (?, ?, ?, 'llm', ?, ?) "
                    "ON CONFLICT(instance, thread_id) DO UPDATE SET "
                    "title=excluded.title, title_source='llm', updated=MAX(chat_threads.updated, excluded.updated)",
                    (instance_id, clean_tid, clean_title, ts, ts),
                )
            return bool(cur.rowcount)

    def _build_chat_threads_for_instances(
        self,
        connection: sqlite3.Connection,
        instance_ids: Sequence[str],
    ) -> dict[str, list[dict[str, Any]]]:
        ids = [str(i) for i in instance_ids if i]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        saved_map: dict[tuple[str, str], dict[str, Any]] = {}
        for row in connection.execute(
            f"SELECT instance, thread_id, title, title_source, created, updated "
            f"FROM chat_threads WHERE instance IN ({placeholders})",
            ids,
        ).fetchall():
            saved_map[(str(row["instance"]), str(row["thread_id"]))] = dict(row)
        msg_cols = {
            str(r["name"])
            for r in connection.execute("PRAGMA table_info(messages)").fetchall()
        }
        tid_expr = f"COALESCE(NULLIF(TRIM(thread_id), ''), '{DEFAULT_CHAT_THREAD_ID}')" if "thread_id" in msg_cols else f"'{DEFAULT_CHAT_THREAD_ID}'"
        att_expr = "attachments_json" if "attachments_json" in msg_cols else "NULL AS attachments_json"
        buckets: dict[tuple[str, str], dict[str, Any]] = {}
        for row in connection.execute(
            f"SELECT instance, {tid_expr} AS tid, content, created, reply, error, {att_expr} "
            f"FROM messages WHERE instance IN ({placeholders}) ORDER BY created ASC, rowid ASC",
            ids,
        ).fetchall():
            inst_id = str(row["instance"])
            tid = str(row["tid"] or DEFAULT_CHAT_THREAD_ID)
            key = (inst_id, tid)
            created_val = float(row["created"]) if row["created"] is not None else None
            msg_inc = 1 + (1 if (row["reply"] or row["error"]) else 0)
            entry = buckets.get(key)
            if entry is None:
                atts = parse_message_attachments(row["attachments_json"])
                buckets[key] = {
                    "instance": inst_id,
                    "thread_id": tid,
                    "first_content": str(row["content"] or ""),
                    "first_attachments": atts,
                    "turn_count": 1,
                    "message_count": msg_inc,
                    "created_at": created_val,
                    "updated_at": created_val,
                }
            else:
                entry["turn_count"] += 1
                entry["message_count"] += msg_inc
                if created_val is not None:
                    if entry["created_at"] is None or created_val < entry["created_at"]:
                        entry["created_at"] = created_val
                    if entry["updated_at"] is None or created_val > entry["updated_at"]:
                        entry["updated_at"] = created_val
        out: dict[str, list[dict[str, Any]]] = {}
        for (inst_id, tid), entry in buckets.items():
            saved = saved_map.get((inst_id, tid))
            saved_title = str(saved["title"] or "").strip() if saved else ""
            saved_source = str(saved["title_source"] or "fallback") if saved else "fallback"
            if saved_source == "llm" and saved_title:
                title = saved_title
                title_source = "llm"
            else:
                title = saved_title or derive_fallback_thread_title(
                    entry["first_content"],
                    entry["first_attachments"],
                )
                title_source = "fallback"
            out.setdefault(inst_id, []).append({
                "thread_id": tid,
                "title": title,
                "title_source": title_source,
                "message_count": entry["message_count"],
                "turn_count": entry["turn_count"],
                "created_at": entry["created_at"],
                "updated_at": entry["updated_at"],
            })
        for thread_list in out.values():
            thread_list.sort(key=lambda item: (-(float(item["updated_at"] or 0.0)), item["thread_id"]))
        return out

    def chat_threads(self, instance_id: str) -> list[dict[str, Any]]:
        with self.transaction() as connection:
            return self._build_chat_threads_for_instances(connection, [instance_id]).get(instance_id, [])

    def first_completed_thread_turn(self, instance_id: str, thread_id: str) -> dict[str, Any] | None:
        clean_tid = normalize_chat_thread_id(thread_id)
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT id, content, reply, created FROM messages "
                "WHERE instance=? AND state='completed' AND COALESCE(NULLIF(TRIM(thread_id), ''), ?) = ? "
                "AND reply IS NOT NULL ORDER BY created ASC, rowid ASC LIMIT 1",
                (instance_id, DEFAULT_CHAT_THREAD_ID, clean_tid),
            ).fetchone()
        return dict(row) if row else None

    def enqueue_message(
        self,
        instance_id: str,
        content: str = "",
        *,
        images: Any = None,
        thread_id: str | None = None,
        dispatch_mode: str | None = None,
        model_override: Any = None,
    ) -> dict[str, Any]:
        record = self.get(instance_id)
        if not isinstance(content, str) or len(content) > 12000:
            raise ValueError("message must contain 1–12000 characters")
        decoded_images = decode_chat_image_uploads(images)
        trimmed = content.strip()
        if not trimmed and not decoded_images:
            raise ValueError("message must contain 1–12000 characters")
        clean_thread_id = normalize_chat_thread_id(thread_id)
        clean_model_override = normalize_chat_model_override(model_override)
        auth_status = self._authoritative_sdk_status(instance_id)
        projection = self.status(instance_id)
        if record["phase"] == "abandoned" or projection["status"] == "abandoned":
            raise ValueError("此实例已结束，不能再调度监督对话。")
        run_root = self.run_dir(instance_id)
        eff_status = auth_status or str(projection.get("status") or "")
        if dispatch_mode in {"driver", "on_demand"}:
            eff_dispatch_mode = dispatch_mode
        elif (
            eff_status in ONDEMAND_CHAT_STATUSES
            and (run_root / "run.json").is_file()
            and (eff_status in {"cancelled", "succeeded"} or not is_driver_lease_held(run_root))
        ):
            eff_dispatch_mode = "on_demand"
        else:
            eff_dispatch_mode = "driver"
        identifier = uuid.uuid4().hex
        now_ts = time.time()
        attachments_meta = [
            {
                "id": img["id"],
                "name": img["name"],
                "mime_type": img["mime_type"],
                "size_bytes": img["size_bytes"],
            }
            for img in decoded_images
        ]
        initial_title = derive_fallback_thread_title(trimmed, attachments_meta)
        written_paths: list[Path] = []
        try:
            with self.transaction() as connection:
                pending = connection.execute(
                    "SELECT count(*) FROM messages WHERE instance=? AND state IN ('queued','running')",
                    (instance_id,),
                ).fetchone()[0]
                if pending:
                    raise ValueError("Supervisor 正在处理上一条消息，请稍后再发送。")
                if decoded_images:
                    if not run_root.exists():
                        make_private_directory(run_root)
                    attach_dir = run_root / "chat-attachments"
                    if attach_dir.is_symlink():
                        raise ValueError("unsafe chat attachment path")
                    make_private_directory(attach_dir)
                    for img in decoded_images:
                        dest = attach_dir / f"{img['id']}.{img['ext']}"
                        atomic_write(dest, img["bytes"], mode=0o600)
                        written_paths.append(dest)
                connection.execute(
                    "INSERT INTO messages("
                    "id,instance,content,created,state,attachments_json,thread_id,dispatch_mode,model_override_json"
                    ") VALUES (?,?,?,?,'queued',?,?,?,?)",
                    (
                        identifier,
                        instance_id,
                        trimmed,
                        now_ts,
                        json.dumps(attachments_meta, ensure_ascii=False) if attachments_meta else None,
                        clean_thread_id,
                        eff_dispatch_mode,
                        json.dumps(clean_model_override, ensure_ascii=False) if clean_model_override else None,
                    ),
                )
                connection.execute(
                    "INSERT INTO chat_threads(instance, thread_id, title, title_source, created, updated) "
                    "VALUES (?, ?, ?, 'fallback', ?, ?) "
                    "ON CONFLICT(instance, thread_id) DO UPDATE SET updated=excluded.updated",
                    (instance_id, clean_thread_id, initial_title, now_ts, now_ts),
                )
        except BaseException:
            for path in written_paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        out_msg: dict[str, Any] = {
            "id": identifier,
            "role": "user",
            "content": trimmed,
            "state": "queued",
            "attachments": attachments_meta,
            "thread_id": clean_thread_id,
        }
        if clean_model_override is not None:
            out_msg["model_override"] = clean_model_override
        return out_msg

    def read_chat_attachment(self, instance_id: str, attachment_id: str) -> dict[str, Any]:
        """Read a chat image attachment belonging to `instance_id` as a JSON-safe data URL."""
        self.get(instance_id)
        if not isinstance(attachment_id, str) or not CHAT_ATTACHMENT_ID.fullmatch(attachment_id):
            raise KeyError("unknown chat attachment")
        expected_meta: dict[str, Any] | None = None
        with self.transaction() as connection:
            rows = connection.execute(
                "SELECT attachments_json FROM messages WHERE instance=? AND attachments_json IS NOT NULL",
                (instance_id,),
            ).fetchall()
        for row in rows:
            for item in parse_message_attachments(row["attachments_json"]):
                if item["id"] == attachment_id:
                    expected_meta = item
                    break
            if expected_meta is not None:
                break
        if expected_meta is None:
            raise KeyError("chat attachment not found")
        raw, meta = read_chat_attachment_bytes(
            self.run_dir(instance_id),
            attachment_id,
            expected_meta=expected_meta,
        )
        encoded = base64.b64encode(raw).decode("ascii")
        return {
            **meta,
            "data_url": f"data:{meta['mime_type']};base64,{encoded}",
        }

    def get_message(self, message_id: str) -> dict[str, Any] | None:
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        return dict(row) if row else None

    def queued_message(
        self,
        instance_id: str,
        *,
        dispatch_mode: str | None = None,
        message_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self.transaction() as connection:
            if message_id is not None:
                row = connection.execute(
                    "SELECT * FROM messages WHERE instance=? AND id=? AND state IN ('queued','running') LIMIT 1",
                    (instance_id, message_id),
                ).fetchone()
            elif dispatch_mode == "driver":
                row = connection.execute(
                    "SELECT * FROM messages WHERE instance=? AND state IN ('queued','running') "
                    "AND COALESCE(dispatch_mode, 'driver') = 'driver' ORDER BY created LIMIT 1",
                    (instance_id,),
                ).fetchone()
            elif dispatch_mode == "on_demand":
                row = connection.execute(
                    "SELECT * FROM messages WHERE instance=? AND state IN ('queued','running') "
                    "AND dispatch_mode = 'on_demand' ORDER BY created LIMIT 1",
                    (instance_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM messages WHERE instance=? AND state IN ('queued','running') ORDER BY created LIMIT 1",
                    (instance_id,),
                ).fetchone()
        return dict(row) if row else None

    def thread_history(
        self,
        instance_id: str,
        thread_id: str | None,
        *,
        exclude_message_id: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        clean_tid = normalize_chat_thread_id(thread_id)
        with self.transaction() as connection:
            rows = connection.execute(
                "SELECT id, content, reply, created FROM messages "
                "WHERE instance=? AND state='completed' AND COALESCE(NULLIF(thread_id, ''), ?) = ? "
                "ORDER BY created DESC LIMIT ?",
                (instance_id, DEFAULT_CHAT_THREAD_ID, clean_tid, max(1, int(limit)) + 1),
            ).fetchall()
        turns: list[dict[str, Any]] = []
        for row in reversed(rows):
            if exclude_message_id and row["id"] == exclude_message_id:
                continue
            turns.append({
                "user": str(row["content"] or "")[:1500],
                "supervisor": str(row["reply"] or "")[:2000],
            })
        return turns[-max(1, int(limit)):]

    def reconnect_message(self, message_id, request_id, payload):
        with self.transaction() as db:
            db.execute("UPDATE messages SET request_id=?, payload_json=?, claim_id=COALESCE(claim_id,?) "
                       "WHERE id=? AND state='running' AND (request_id IS NULL OR request_id=?)",
                       (request_id, json.dumps(payload), uuid.uuid4().hex, message_id, request_id))

    def claim_message(self, message_id, payload):
        with self.transaction() as db:
            row = db.execute("UPDATE messages SET state='running',request_id=?,payload_json=?,claim_id=? "
                             "WHERE id=? AND state='queued' RETURNING *",
                             ("desktop-chat:" + message_id, json.dumps(payload), uuid.uuid4().hex, message_id)).fetchone()
            if row is None:
                row = db.execute("SELECT * FROM messages WHERE id=? AND state='running' AND claim_id IS NOT NULL "
                                 "AND request_id IS NOT NULL AND payload_json IS NOT NULL", (message_id,)).fetchone()
            return dict(row) if row else None

    def complete_message(self, message_id, reply, *, task_id, claim_id):
        with self.transaction() as db:
            return bool(db.execute("UPDATE messages SET state='completed',task_id=?,reply=?,error=NULL,error_code=NULL,error_model=NULL "
                                   "WHERE id=? AND state='running' AND claim_id=?",
                                   (task_id, str(reply)[:24000], message_id, claim_id)).rowcount)

    def fail_message(
        self,
        message_id,
        reason,
        *,
        claim_id=None,
        error_code: str | None = None,
        error_model: str | None = None,
    ):
        clean_code = str(error_code).strip()[:64] if isinstance(error_code, str) and error_code.strip() else None
        clean_model = str(error_model).strip()[:200] if isinstance(error_model, str) and error_model.strip() else None
        with self.transaction() as db:
            db.execute(
                "UPDATE messages SET state='failed',error=?,error_code=?,error_model=?,reply=NULL WHERE id=? AND "
                "((state='queued' AND ? IS NULL) OR (state='running' AND claim_id=?))",
                (str(reason)[:12000], clean_code, clean_model, message_id, claim_id, claim_id),
            )

    def messages(self, instance_id: str) -> list[dict[str, Any]]:
        with self.transaction() as connection:
            rows = connection.execute("SELECT * FROM messages WHERE instance=? ORDER BY created DESC LIMIT 200", (instance_id,)).fetchall()
        result = []
        for row in reversed(rows):
            row_keys = set(row.keys())
            attachments = parse_message_attachments(row["attachments_json"]) if "attachments_json" in row_keys else []
            raw_tid = row["thread_id"] if "thread_id" in row_keys else None
            tid = str(raw_tid).strip() if isinstance(raw_tid, str) and raw_tid.strip() else DEFAULT_CHAT_THREAD_ID
            user_msg: dict[str, Any] = {
                "id": row["id"],
                "role": "user",
                "content": row["content"],
                "state": row["state"],
                "created": row["created"],
                "attachments": attachments,
                "thread_id": tid,
            }
            result.append(user_msg)
            if row["reply"] or row["error"]:
                sup_msg: dict[str, Any] = {
                    "id": row["id"] + ".reply",
                    "role": "supervisor",
                    "content": row["reply"] or row["error"],
                    "state": row["state"],
                    "created": row["created"],
                    "thread_id": tid,
                }
                if "error_code" in row_keys and row["error_code"]:
                    sup_msg["error_code"] = str(row["error_code"])
                if "error_model" in row_keys and row["error_model"]:
                    sup_msg["error_model"] = str(row["error_model"])
                result.append(sup_msg)
        return result

    def settle_messages(self, snapshot: Mapping[str, Any], *, instance_id: str | None = None) -> None:
        instance_id = instance_id or str(snapshot["run_id"])
        tasks = snapshot.get("tasks", {})
        with self.transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM messages WHERE instance=? AND state IN ('queued','running')",
                (instance_id,),
            ).fetchall()
            for row in rows:
                row_keys = set(row.keys())
                row_mode = (
                    str(row["dispatch_mode"])
                    if "dispatch_mode" in row_keys and row["dispatch_mode"]
                    else "driver"
                )
                if row_mode == "on_demand":
                    continue
                task_id = "desktop.chat." + row["id"]
                task = tasks.get(task_id)
                if not task:
                    if snapshot["state"] in TERMINAL:
                        detail = (
                            "实例已结束，消息未获调度；没有延长执行预算。"
                            if row["state"] == "queued"
                            else "实例已结束，监督任务结果未恢复；消息处理是否完成尚未验证。"
                        )
                        connection.execute("UPDATE messages SET state='failed',error=? WHERE id=?", (detail, row["id"]))
                    continue
                attempts = task.get("attempts", [])
                if not attempts:
                    if snapshot["state"] in TERMINAL:
                        connection.execute(
                            "UPDATE messages SET state='failed',error=? WHERE id=?",
                            ("实例已结束，监督任务结果未恢复；消息处理是否完成尚未验证。", row["id"]),
                        )
                    continue
                attempt = attempts[-1]
                result = (attempt.get("result") or {}).get("value") or {}
                result = result if isinstance(result, dict) else {}
                execution_state = attempt.get("state")
                if execution_state == "succeeded" and result.get("status") == "completed":
                    reply = str(result.get("outputs", {}).get("desktop_chat_reply", result.get("detail") or "Supervisor 已完成处理。"))[:24000]
                    connection.execute("UPDATE messages SET state='completed',error=NULL,task_id=?,reply=? WHERE id=?", (task_id, reply, row["id"]))
                elif execution_state in {"failed", "cancelled", "rejected", "timed_out", "dead"} or result.get("status") in {"failed", "blocked"}:
                    detail = result.get("detail") or json.dumps(attempt.get("error") or {}, ensure_ascii=False) or execution_state
                    connection.execute("UPDATE messages SET state='failed',reply=NULL,task_id=?,error=? WHERE id=?", (task_id, str(detail)[:12000], row["id"]))
                elif execution_state != "planned":
                    if snapshot["state"] in TERMINAL:
                        connection.execute(
                            "UPDATE messages SET state='failed',reply=NULL,task_id=?,error=? WHERE id=?",
                            (task_id, "实例已结束，监督任务结果未恢复；消息处理是否完成尚未验证。", row["id"]),
                        )
                    else:
                        connection.execute("UPDATE messages SET state='running',task_id=? WHERE id=?", (task_id, row["id"]))

    def settle_terminal_messages(
        self, instance_id: str, *, task_ids: set[str], task_scan_complete: bool, terminal_state: str = "failed",
    ) -> None:
        del terminal_state
        with self.transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM messages WHERE instance=? AND state IN ('queued','running')",
                (instance_id,),
            ).fetchall()
            for row in rows:
                task_id = "desktop.chat." + row["id"]
                unexecuted = row["state"] == "queued" and task_scan_complete and task_id not in task_ids
                detail = (
                    "实例已结束，消息未获调度；没有延长执行预算。"
                    if unexecuted
                    else "实例已结束，监督任务结果未恢复；消息处理是否完成尚未验证。"
                )
                connection.execute("UPDATE messages SET state='failed',error=? WHERE id=?", (detail, row["id"]))

    def status(self, instance_id: str) -> dict[str, Any]:
        record = self.get(instance_id)
        root = self.run_dir(instance_id)
        if record["phase"] in {"preparing", "preparing_workspace", "submitting", "launching", "abandoned"} and not (root / "run.json").is_file():
            raw_marker = json.loads(record["marker_json"] or "{}") if record.get("marker_json") else {}
            req_prev = raw_marker.get("request_preview") if isinstance(raw_marker.get("request_preview"), Mapping) else {}
            budget_prev = req_prev.get("budget") if isinstance(req_prev.get("budget"), Mapping) else {}
            req_info = {
                key: req_prev.get(key)
                for key in (
                    "mod_id", "source_minecraft", "target_minecraft", "source_loader", "target_loader",
                    "source_loader_version", "target_loader_version", "validation_scope", "workflow_mode",
                )
                if req_prev.get(key) is not None
            }
            launch_err = record.get("launch_error")
            boot_doc = self._project_bootstrap(instance_id, record, metadata=raw_marker)
            res: dict[str, Any] = {
                "id": instance_id,
                "project_name": record["project_name"],
                "status": record["phase"],
                "desired_state": record["desired_state"],
                "budget": {
                    "max_seconds": budget_prev.get("max_seconds"),
                    "max_tokens": budget_prev.get("max_tokens"),
                } if budget_prev else {},
                "stages": {},
                "graph": [],
                "messages": [],
                "chat_threads": [],
                "supervisor": {"busy": False},
                "elapsed_seconds": max(0.0, time.time() - float(record["created"])),
                "observed_at": record["created"],
                "bootstrap": boot_doc,
            }
            if req_info:
                res["request"] = req_info
            if req_prev.get("branch"):
                res["workspace_branch"] = req_prev.get("branch")
            if launch_err:
                res["error"] = launch_err
                res["notice"] = launch_err
            return res
        header = read_json(root / "run.json")
        try:
            value = read_json(root / "desktop-status.json")
        except FileNotFoundError:
            value = {
                "id": instance_id, "project_name": record["project_name"], "status": "unknown",
                "elapsed_seconds": max(0, time.time() - header["started_at"]),
                "budget": {"max_seconds": header["request"]["budget"]["max_seconds"], "max_tokens": header["request"]["budget"].get("max_tokens")},
                "stages": {k: {"label": lbl, "state": "pending", "items": []} for k, lbl in [("preparation", "Preparation"), ("implementation", "Implementation"), ("testing", "Testing")]},
                "notice": "实例已保存；尚未收到任务状态投影，当前执行状态未知。",
                "observed_at": 0, "workflow_version": header["definition"]["workflow_version"],
            }
        if value.get("execution_run_id", value.get("id")) != header["run_id"]:
            from .lifecycle import read_run_availability
            try:
                observed = read_run_availability(root, header["run_id"], sample_limit=0, effect_scan_limit=0)
                current_state = "waiting" if observed.run_state not in TERMINAL and observed.open_waits else observed.run_state
                revision, observed_at = observed.run_revision, observed.observed_at
                notice = "当前 SDK 执行尚无任务状态投影；行为验收仍未验证。"
            except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as error:
                current_state, revision, observed_at = "unknown", None, 0
                notice = "当前 SDK 执行状态未知；旧执行结果仅为历史证据。" + str(error)[:1000]
            value = {
                "id": instance_id, "execution_run_id": header["run_id"], "project_name": record["project_name"],
                "status": current_state, "elapsed_seconds": max(0, time.time() - header["started_at"]),
                "budget": {"max_seconds": header["request"]["budget"]["max_seconds"], "max_tokens": header["request"]["budget"].get("max_tokens")},
                "stages": {k: {"label": lbl, "state": "pending", "items": []} for k, lbl in [("preparation", "Preparation"), ("implementation", "Implementation"), ("testing", "Testing")]},
                "acceptance_status": "unverified", "notice": notice, "sdk_revision": revision,
                "observed_at": observed_at, "workflow_version": header["definition"]["workflow_version"],
            }
        value["id"] = instance_id
        value["execution_run_id"] = header["run_id"]
        value["messages"] = self.messages(instance_id)
        value["chat_threads"] = self.chat_threads(instance_id)
        value["supervisor"] = {"busy": any(m["state"] in {"queued", "running"} for m in value["messages"])}
        token = read_sdk_token_budget_readonly(root, header["run_id"])
        from .lifecycle import compute_time_budget_state, effective_run_budget, read_run_config_readonly

        run_cfg = read_run_config_readonly(root, header["run_id"])
        eff_budget = effective_run_budget(header, run_cfg)
        tstate = compute_time_budget_state(root, header["run_id"], header)
        eff_max_tokens = token["max_tokens"] if token["max_tokens"] is not None else eff_budget.get("max_tokens")
        eff_max_seconds = tstate["max_seconds"]
        value.setdefault("budget", {})
        value["budget"]["max_seconds"] = eff_max_seconds
        value["budget"]["remaining_seconds"] = (
            round(float(tstate["remaining_seconds"]), 1) if tstate["remaining_seconds"] is not None else None
        )
        value["budget"]["max_tokens"] = eff_max_tokens
        value["budget"]["unlimited_budget"] = bool(tstate["unlimited"] and eff_max_tokens is None)
        value["budget"]["time_exhausted"] = bool(tstate["exhausted"])
        value["budget"]["token_exhausted"] = bool(token["exhausted"])
        value["budget"]["exhausted"] = bool(tstate["exhausted"] or token["exhausted"])
        value["budget"]["deadline_paused"] = bool(tstate["paused"])
        value["budget"]["used_tokens"] = token["used_tokens"]
        value["budget"]["token_usage_complete"] = token["usage_complete"]
        value["budget"]["token_breakdown"] = token["token_breakdown"]
        if value.get("status") not in TERMINAL:
            value["elapsed_seconds"] = tstate["active_elapsed_seconds"]
        value["token_by_role"] = read_sdk_token_breakdown_by_role_readonly(root, header["run_id"], limit=16)
        req_raw = header.get("request") if isinstance(header.get("request"), Mapping) else {}
        value["request"] = {
            key: req_raw.get(key)
            for key in (
                "mod_id", "source_minecraft", "target_minecraft", "source_loader", "target_loader",
                "source_loader_version", "target_loader_version", "validation_scope", "workflow_mode",
            )
            if key in req_raw
        }
        if isinstance(header.get("model_policy"), Mapping):
            value["model_policy"] = {
                k: header["model_policy"][k]
                for k in ("default", "roles", "stages")
                if k in header["model_policy"]
            }
        graph_nodes, live_events = _read_graph_and_live_readonly(root, header["run_id"])
        value["graph"] = graph_nodes
        value["live_events"] = live_events
        value["delivery"] = _read_delivery_summary(root, header)
        value["driver_health"] = _read_driver_health_summary(root, instance_id, header)
        dh = value["driver_health"]
        if value.get("status") in {"running", "queued", "unknown"} and not dh.get("lease_held"):
            live_sdk_st = dh.get("status")
            if dh["stalled_without_worker"]:
                value["status"] = "interrupted"
            elif live_sdk_st in {"parked_action_required", "waiting"}:
                value["status"] = "waiting"
            elif live_sdk_st in {"failed", "cancelled", "succeeded"}:
                value["status"] = live_sdk_st
        marker_path = root / "desktop-instance.json"
        metadata = (read_json(marker_path, limit=MAX_JSON_BYTES) if marker_path.exists()
                    else json.loads(record["marker_json"] or "{}"))
        has_workflow_tasks = bool(graph_nodes) or any(
            bool((grp or {}).get("items"))
            for grp in (value.get("stages") or {}).values()
            if isinstance(grp, Mapping)
        )
        if has_workflow_tasks and record["phase"] == "ready":
            with self._bootstrap_lock:
                self._bootstrap_live.pop(instance_id, None)
        else:
            with self._bootstrap_lock:
                has_live_boot = instance_id in self._bootstrap_live
            has_saved_boot = isinstance(metadata, Mapping) and isinstance(metadata.get("bootstrap"), Mapping)
            if (
                record["phase"] != "ready"
                or (not has_workflow_tasks and record.get("launch_error"))
                or (not has_workflow_tasks and value["status"] not in TERMINAL and (has_live_boot or has_saved_boot))
            ):
                boot_proj = self._project_bootstrap(
                    instance_id,
                    record,
                    metadata=metadata if isinstance(metadata, Mapping) else None,
                )
                if boot_proj is not None:
                    value["bootstrap"] = boot_proj
        from .workspace import validate_workspace_spec

        workspace = header.get("request", {}).get("local_workspace")
        if workspace is not None:
            validate_workspace_spec(workspace)
        value["workspace"] = workspace
        value["artifacts_dir"] = str(root / "artifacts")
        execution_notice = _execution_liveness(root, header, value)
        notice_parts = [
            {"kind": "framework", "text": value.get("notice")},
            {"kind": "framework", "text": execution_notice},
            {"kind": "launch_error", "text": record.get("launch_error")},
            {"kind": "source", "text": metadata.get("source_identity_notice")},
        ]
        observed = value.get("observed_at", 0)
        if value["status"] not in TERMINAL and time.time() - observed > 30:
            notice_parts.append({"kind": "framework", "text": "状态投影超过 30 秒未更新；这不证明进程已退出。请查看持久监督器或环境检查。"})
        value["_desktop_notice_parts"] = [part for part in notice_parts if part["text"]]
        value["notice"] = "\n".join(str(part["text"]) for part in notice_parts if part["text"]) or None
        try:
            from .web_data import _format_unblock_action

            value["unblock_action"] = _format_unblock_action(
                inspect_rework_recommendation_readonly(root, header["run_id"])
            )
        except (OSError, ValueError, RuntimeError):
            value["unblock_action"] = {
                "can_unblock": False,
                "can_extend_budget": False,
                "time_exhausted": False,
                "token_exhausted": False,
                "block_kind": "unavailable",
                "disabled_reason": "unavailable",
                "recommended_targets": [],
                "recommended_displays": [],
                "recommended_labels": [],
                "recommended_instructions": None,
                "available_targets": [],
            }
        return value

    def read_invocation_detail(self, instance_id: str, invocation_id: str) -> dict[str, Any]:
        from .invocation_details import read_invocation_detail

        self.get(instance_id)
        root = self.run_dir(instance_id)
        return read_invocation_detail(root, read_json(root / "run.json")["run_id"], invocation_id)

    def read_run_artifact(self, instance_id: str, filename: str) -> dict[str, Any]:
        """Bounded read-only viewer for allowlisted verification report artifacts."""
        if not isinstance(filename, str) or filename not in ALLOWED_RUN_ARTIFACTS:
            raise KeyError("unknown artifact")
        self.get(instance_id)
        root = self.run_dir(instance_id)
        path = root / "artifacts" / filename
        if not path.is_file() or path.is_symlink():
            raise KeyError("artifact not found")
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root.resolve()):
            raise ValueError("unsafe artifact path")
        raw = path.read_bytes()[: 256 * 1024 + 1]
        truncated = len(raw) > 256 * 1024
        text = raw[: 256 * 1024].decode("utf-8", errors="replace")
        from .telemetry import redact
        return {
            "name": filename,
            "relative_path": f"artifacts/{filename}",
            "content": redact(text),
            "truncated": truncated,
        }

    def usage_summary(self, *, days: int = 7) -> dict[str, Any]:
        """Read-only aggregation of local instance token usage over the past N days."""
        cutoff = time.time() - max(1, int(days)) * 86400
        with self.transaction() as connection:
            rows = connection.execute(
                "SELECT id, project_name, created FROM instances WHERE created >= ? ORDER BY created DESC LIMIT 200",
                (cutoff,),
            ).fetchall()
        totals = {
            "total_tokens": 0,
            "input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "total_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "runs_counted": 0,
            "runs_incomplete": 0,
        }
        by_model: dict[str, dict[str, int]] = {}
        by_run: list[dict[str, Any]] = []
        for row in rows:
            root = self.run_dir(row["id"])
            hdr_path = root / "run.json"
            if not hdr_path.is_file() or hdr_path.is_symlink():
                continue
            try:
                header = read_json(hdr_path, limit=262144)
                tok = read_sdk_token_budget_readonly(root, header.get("run_id"))
            except Exception:
                totals["runs_incomplete"] += 1
                continue
            used = tok.get("used_tokens")
            bd = tok.get("token_breakdown") if isinstance(tok.get("token_breakdown"), Mapping) else {}
            if isinstance(used, int) and used >= 0:
                totals["runs_counted"] += 1
                totals["total_tokens"] += used
                for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "total_input_tokens", "output_tokens", "reasoning_tokens"):
                    val = bd.get(key)
                    if isinstance(val, int) and val > 0:
                        totals[key] += val
                policy = header.get("model_policy") if isinstance(header.get("model_policy"), Mapping) else {}
                default_model = ((policy.get("default") or {}).get("model") if isinstance(policy.get("default"), Mapping) else None) or "unknown"
                bucket = by_model.setdefault(
                    str(default_model),
                    {
                        "input_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                        "output_tokens": 0,
                        "total_tokens": 0,
                        "model_turns": 0,
                    },
                )
                bucket["total_tokens"] += used
                run_counts = {
                    "input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": 0,
                    "model_turns": 0,
                }
                for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens", "model_turns"):
                    v = bd.get(k)
                    if isinstance(v, int) and v > 0:
                        bucket[k] += v
                        run_counts[k] = v
                by_run.append({
                    "model": str(default_model),
                    "created_at": float(row["created"]) if row["created"] is not None else None,
                    "total_tokens": used,
                    **run_counts,
                })
            else:
                totals["runs_incomplete"] += 1
        total_in = totals["total_input_tokens"]
        totals["cache_hit_ratio"] = round(totals["cache_read_input_tokens"] / total_in, 6) if total_in > 0 else None
        totals["days"] = int(days)
        totals["by_model"] = by_model
        totals["by_run"] = by_run
        return totals


def managed_state(header: Mapping[str, Any]) -> DesktopState | None:
    root = Path(header["run_dir"])
    marker = root / "desktop-instance.json"
    if not marker.exists():
        if not INSTANCE_ID.fullmatch(root.name) or root.parent.name != "instances" or not (root.parent.parent / "desktop.sqlite3").is_file():
            return None
        state = DesktopState(root.parent.parent)
        record = state.get(root.name)
        if record["marker_json"]:
            metadata = json.loads(record["marker_json"])
        else:
            # Original registries stored the source notice only in the marker.
            if header.get("run_id") != root.name or Path(header["run_dir"]).resolve() != state.run_dir(root.name):
                raise ValueError("cannot recover unbound legacy instance marker")
            metadata = {"id": root.name, "application_root": str(state.root),
                        "source_identity_notice": None, "source_details": None}
            with state.transaction() as db:
                db.execute("UPDATE instances SET marker_json=? WHERE id=? AND marker_json IS NULL",
                           (json.dumps(metadata), root.name))
        atomic_json(marker, metadata)
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("desktop instance marker must be a regular file")
    key = (info.st_mtime_ns, info.st_size)
    cached = _managed_stores.get(str(root))
    if cached and cached[0] == key:
        return cached[1]
    value = read_json(marker, limit=MAX_JSON_BYTES)
    state = DesktopState(value["application_root"])
    if state.run_dir(value["id"]).resolve() != root.resolve():
        raise ValueError("desktop instance marker lies outside its application root")
    state.get(value["id"])
    _managed_stores[str(root)] = (key, state)
    return state


def ensure_driver_workspace(header):
    workspace = (header.get("request") or {}).get("local_workspace")
    if workspace and workspace.get("mode") == "direct":
        state = managed_state(header)
        if state is not None:
            state.ensure_workspace_reserved(Path(header["run_dir"]).name, workspace["path"])


def managed_instance_id(header: Mapping[str, Any]) -> str | None:
    return Path(header["run_dir"]).name if managed_state(header) is not None else None


def group_for_stage(stage: str) -> str:
    if stage == "supervisor":
        return "preparation"
    if stage in {"plan_lock", "coder", "target_integrate_build", "goal_prepare", "implementation", "development_integrate", "code_cleanup"}:
        return "implementation"
    if stage in {"target_verify", "target_build", "code_review", "delivery", "final_cleanup"} or stage.startswith(("acceptance_", "client_", "artifact_")):
        return "testing"
    return "preparation"


def publish_snapshot(header: Mapping[str, Any], snapshot: Mapping[str, Any], *, force: bool = False) -> bool:
    """Publish monotonic read-only desktop-status.json projections."""
    if snapshot.get("run_id", header["run_id"]) != header["run_id"]:
        raise ValueError("desktop snapshot names a different execution Run")
    now = time.time()
    new_gen = int(snapshot.get("generation", 1) or 1)
    new_rev = snapshot.get("revision") if type(snapshot.get("revision")) is int else None
    key = (header["run_dir"], header["run_id"], new_gen, new_rev, snapshot["state"])
    with _publish_lock:
        previous = _published.get(header["run_dir"])
        if not force and previous and previous[0] == key and now - previous[1] < 3:
            return False
        _published[header["run_dir"]] = (key, now)
    run_root = Path(header["run_dir"])
    lock_dir = run_root / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with FileLock(lock_dir / "projection.lock"):
        state = managed_state(header)
        if state is None:
            return False
        instance_id = managed_instance_id(header)
        assert instance_id is not None
        if read_json(run_root / "run.json").get("run_id") != header["run_id"]:
            return False
        projection = run_root / "desktop-status.json"
        prev_desktop = None
        if projection.is_file() and not projection.is_symlink():
            try:
                prev_desktop = read_json(projection)
            except (OSError, ValueError):
                prev_desktop = None
        if _is_stale_projection(
            prev_desktop, run_id=header["run_id"], run_id_key="execution_run_id",
            state_key="sdk_state", rev_key="sdk_revision",
            new_gen=new_gen, new_rev=new_rev, new_state=str(snapshot["state"]),
        ):
            return False
        if snapshot["state"] in TERMINAL:
            state.release_workspace_if_quiescent(
                instance_id, run_root, state=str(snapshot["state"]), expected_epoch=snapshot.get("sdk_reopen_epoch"),
                watchdog_terminal=_watchdog_terminal_or_suppressed(run_root, instance_id, dict(header)),
            )
        state.settle_messages(snapshot, instance_id=instance_id)
        from .workflow import AGENT_STAGES

        stages = {k: {"label": lbl, "state": "pending", "items": []} for k, lbl in [("preparation", "Preparation"), ("implementation", "Implementation"), ("testing", "Testing")]}
        tasks = snapshot.get("tasks", {})
        for task_id, task in tasks.items():
            if task_id.startswith("desktop.chat."):
                continue
            attempts = task.get("attempts", [])
            if not attempts:
                continue
            attempt = attempts[-1]
            operation = attempt.get("command", {}).get("payload", {})
            stage = str(operation.get("stage_id") or task_id)
            outcome = (attempt.get("result") or {}).get("value") or {}
            outcome = outcome if isinstance(outcome, dict) else {}
            execution = attempt.get("state", "unknown")
            execution_states = {
                "planned": "queued", "queued": "queued", "leased": "queued", "running": "running", "succeeded": "completed",
                "failed": "failed", "cancelled": "cancelled", "recovery_required": "waiting",
                "rejected": "failed", "timed_out": "failed", "dead": "failed",
            }
            display_state = execution_states.get(execution, "waiting")
            if outcome.get("status") == "failed":
                display_state = "failed"
            elif outcome.get("status") == "blocked":
                display_state = "waiting"
            payload = operation.get("payload", {})
            definition = (payload.get("development_task") or payload.get("task", {})) if isinstance(payload, dict) else {}
            authored_label = definition.get("title") or definition.get("objective") if isinstance(definition, dict) else None
            label = authored_label or stage.replace("_", " ")
            error = attempt.get("error")
            orig_err = error.get("original_error") if isinstance(error, Mapping) and isinstance(error.get("original_error"), Mapping) else None
            if not outcome.get("detail") and orig_err and orig_err.get("message"):
                orig_text = str(orig_err.get("message")).strip()
                sup_text = str(error.get("message") or "").strip()
                err_summary = (
                    f"{orig_text}\n[Supervisor Fault] {sup_text}"
                    if sup_text and orig_text not in sup_text
                    else orig_text
                )
                detail = err_summary[:2000]
            else:
                detail = str(outcome.get("detail") or (json.dumps(error, ensure_ascii=False) if error else ""))[:2000]
            is_agent = bool((operation.get("options") or {}).get("model")) or stage in AGENT_STAGES | {"supervisor"}
            item = {
                "id": task_id, "label": str(label)[:240], "state": display_state, "sdk_state": execution,
                "detail": detail, "error_code": outcome.get("error_code"),
                "sdk_active_agents": 1 if execution == "running" and is_agent else 0,
                "active_agents": None if execution == "running" and is_agent else 0,
                "active_subagents": None, "execution_id": attempt.get("command", {}).get("execution_id"),
                "worker_process": {"state": "unknown", "reason": "worker_not_observed", "observed_at": now},
                "stage_id": stage, "label_is_stage": not bool(authored_label),
            }
            stages[group_for_stage(stage)]["items"].append(item)
        for group in stages.values():
            states = {item["state"] for item in group["items"]}
            group["state"] = next((c for c in ["failed", "waiting", "running", "queued"] if c in states), "completed" if states else "pending")
        from .lifecycle import compute_time_budget_state, effective_run_budget, read_run_config_readonly

        run_cfg = read_run_config_readonly(root_dir := Path(header["run_dir"]), header["run_id"])
        budget = effective_run_budget(header, run_cfg)
        tstate = compute_time_budget_state(root_dir, header["run_id"], header, now=now)
        record = state.get(instance_id)
        run_state = str(snapshot["state"])
        if run_state not in TERMINAL:
            run_state = "waiting" if any(w.get("state") == "open" for w in snapshot.get("waits", {}).values()) else ("running" if tasks else "queued")
        app = snapshot.get("application_state") or {}
        acceptance = app.get("acceptance_status", "unverified")
        value: dict[str, Any] = {
            "id": instance_id, "execution_run_id": header["run_id"], "project_name": record["project_name"],
            "status": run_state, "sdk_state": snapshot["state"], "generation": new_gen,
            "elapsed_seconds": tstate["active_elapsed_seconds"],
            "budget": {
                "max_seconds": budget.get("max_seconds"),
                "remaining_seconds": round(float(tstate["remaining_seconds"]), 1) if tstate["remaining_seconds"] is not None else None,
                "max_tokens": budget.get("max_tokens"),
                "unlimited_budget": bool(tstate["unlimited"] and budget.get("max_tokens") is None),
                "time_exhausted": bool(tstate["exhausted"]),
                "deadline_paused": bool(tstate["paused"]),
                "used_tokens": None,
                "token_usage_complete": False,
            },
            "stages": stages, "messages": [], "supervisor": {"busy": False},
            "notice": ("执行已完成；行为验收仍未验证。" if run_state == "succeeded" and acceptance != "passed" else None),
            "acceptance_status": acceptance, "observed_at": now, "sdk_revision": snapshot.get("revision"),
            "workflow_version": header["definition"]["workflow_version"],
            "watchdog_incidents": [],
        }
        if isinstance(app.get("action_required"), dict):
            action = app["action_required"]
            value["action_required"] = action
            value["notice"] = "需要处理：" + str(action.get("question") or action.get("reason") or "工作流已挂起等待处理。")
        if run_state in TERMINAL and isinstance(prev_desktop, dict):
            if prev_desktop.get("status") in TERMINAL and prev_desktop.get("execution_run_id") == header["run_id"] and prev_desktop.get("sdk_revision") == snapshot.get("revision"):
                value["elapsed_seconds"] = prev_desktop["elapsed_seconds"]
        atomic_json(projection, value)
        return True
