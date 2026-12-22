"""Unified read-only projection layer for DesktopState and standalone ProgressStore."""

from __future__ import annotations

import base64
from collections.abc import Mapping
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Any
from urllib.parse import quote

from ..desktop_i18n import localize_run_display
from ..desktop_state import (
    ALLOWED_RUN_ARTIFACTS,
    CHAT_ATTACHMENT_ID,
    INSTANCE_ID,
    TERMINAL,
    _read_delivery_summary,
    _read_graph_and_live_readonly,
    derive_fallback_thread_title,
    group_for_stage,
    parse_message_attachments,
    read_chat_attachment_bytes,
    read_json,
)
from ..telemetry import redact
from ..web_data import ProgressStore, _safe

DESKTOP_CAPABILITIES: dict[str, bool] = {
    "view_runs": True,
    "rework_run": True,
    "view_artifacts": True,
    "view_messages": True,
    "create_run": True,
    "cancel_run": True,
    "chat_supervisor": True,
    "configure_providers": True,
    "configure_roles": True,
    "configure_billing": True,
    "configure_environment": True,
    "local_folder_picker": True,
    "open_workspace": True,
    "open_artifacts": True,
    "open_data_dir": True,
    "wiki_contribute": True,
    "remote_monitor_control": True,
    "app_updates": True,
}

WEB_CAPABILITIES: dict[str, bool] = {
    "view_runs": True,
    "rework_run": True,
    "view_artifacts": True,
    "view_messages": True,
    "create_run": False,
    "cancel_run": False,
    "chat_supervisor": False,
    "configure_providers": False,
    "configure_roles": False,
    "configure_billing": False,
    "configure_environment": False,
    "local_folder_picker": False,
    "open_workspace": False,
    "open_artifacts": False,
    "open_data_dir": False,
    "wiki_contribute": False,
    "remote_monitor_control": False,
    "app_updates": False,
}

_ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:\\+|\\\\|/)[^\s\"'，。；]+")
_SAFE_ARTIFACT_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/])(?:[A-Za-z]:\\\\|/(?:root|home|Users|tmp|var|etc|opt|mnt|srv|usr|private)/)[^\s\"'，。；,\}\]]+"
)


def redact_error_paths(text: str, *, limit: int = 300) -> str:
    return _ABS_PATH_RE.sub("[路径已隐藏]", _safe(text, limit))


def _redact_artifact_paths(text: str) -> str:
    return _SAFE_ARTIFACT_PATH_RE.sub("[路径已隐藏]", text)


def _sanitize_relative_path(value: str) -> str:
    cleaned = _safe(value, 240)
    if not cleaned:
        return ""
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", cleaned):
        return Path(cleaned).name
    return cleaned


def read_run_artifact_safe(
    run_root: Path,
    filename: str,
    *,
    redact_paths: bool = False,
) -> dict[str, Any]:
    """Bounded read-only viewer for allowlisted verification report artifacts."""
    if not isinstance(filename, str) or filename not in ALLOWED_RUN_ARTIFACTS:
        raise KeyError("unknown artifact")
    resolved_root = run_root.resolve()
    artifacts_dir = run_root / "artifacts"
    if not artifacts_dir.is_dir() or artifacts_dir.is_symlink():
        raise KeyError("artifact not found")
    path = artifacts_dir / filename
    if not path.is_file() or path.is_symlink():
        raise KeyError("artifact not found")
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(resolved_root):
        raise ValueError("unsafe artifact path")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise KeyError("artifact not found")
        raw = stream.read(256 * 1024 + 1)
    truncated = len(raw) > 256 * 1024
    text = raw[: 256 * 1024].decode("utf-8", errors="replace")
    content = redact(text)
    if redact_paths:
        content = _redact_artifact_paths(content)
    return {
        "name": filename,
        "relative_path": f"artifacts/{filename}",
        "content": content,
        "truncated": truncated,
    }


def _find_desktop_db_for_run(run_path: Path) -> tuple[Path, str] | None:
    """Locate a parent desktop.sqlite3 and instance id strictly without writing."""
    marker = run_path / "desktop-instance.json"
    if marker.is_file() and not marker.is_symlink():
        try:
            doc = read_json(marker, limit=65536)
            if isinstance(doc, Mapping):
                app_root = doc.get("application_root")
                inst_id = doc.get("id")
                if isinstance(app_root, str) and isinstance(inst_id, str) and INSTANCE_ID.fullmatch(inst_id):
                    db_path = Path(app_root) / "desktop.sqlite3"
                    if db_path.is_file() and not db_path.is_symlink():
                        return db_path, inst_id
        except Exception:
            pass
    if (
        INSTANCE_ID.fullmatch(run_path.name)
        and run_path.parent.name == "instances"
        and not run_path.parent.is_symlink()
    ):
        db_path = run_path.parent.parent / "desktop.sqlite3"
        if db_path.is_file() and not db_path.is_symlink():
            return db_path, run_path.name
    return None


def _read_desktop_metadata_readonly(
    run_path: Path,
    *,
    redact_paths: bool = True,
) -> tuple[str | None, list[dict[str, Any]], int, float | None, list[dict[str, Any]]]:
    """Read project name, messages, and thread summaries strictly read-only from desktop.sqlite3."""
    located = _find_desktop_db_for_run(run_path)
    if located is None:
        return None, [], 0, None, []
    db_path, inst_id = located
    uri = f"file:{quote(str(db_path.resolve()), safe='/')}?mode=ro"
    saved_threads: dict[str, dict[str, Any]] = {}
    thread_rows: list[sqlite3.Row] = []
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            inst_row = conn.execute(
                "SELECT project_name FROM instances WHERE id = ?",
                (inst_id,),
            ).fetchone()
            project_name = str(inst_row["project_name"]) if inst_row and inst_row["project_name"] else None
            stat_row = conn.execute(
                "SELECT COUNT(*) AS cnt, MAX(created) AS latest FROM messages WHERE instance = ?",
                (inst_id,),
            ).fetchone()
            msg_count = int(stat_row["cnt"]) if stat_row and stat_row["cnt"] else 0
            last_msg_at = float(stat_row["latest"]) if stat_row and stat_row["latest"] is not None else None
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(messages)").fetchall()
            }
            select_cols = ["id", "content", "created", "state", "reply", "error"]
            for opt_col in ("attachments_json", "error_code", "error_model", "thread_id"):
                if opt_col in cols:
                    select_cols.append(opt_col)
            rows = conn.execute(
                f"SELECT {', '.join(select_cols)} FROM messages "
                "WHERE instance = ? ORDER BY created DESC LIMIT 200",
                (inst_id,),
            ).fetchall()
            has_threads_table = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_threads'"
                ).fetchone()
            )
            if has_threads_table:
                for trow in conn.execute(
                    "SELECT thread_id, title, title_source, created, updated "
                    "FROM chat_threads WHERE instance = ?",
                    (inst_id,),
                ).fetchall():
                    saved_threads[str(trow["thread_id"])] = dict(trow)
            tid_expr = "COALESCE(NULLIF(TRIM(thread_id), ''), 'default')" if "thread_id" in cols else "'default'"
            att_expr = "attachments_json" if "attachments_json" in cols else "NULL AS attachments_json"
            thread_rows = conn.execute(
                f"SELECT {tid_expr} AS tid, content, created, reply, error, {att_expr} "
                "FROM messages WHERE instance = ? ORDER BY created ASC, rowid ASC",
                (inst_id,),
            ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error, ValueError):
        return None, [], 0, None, []

    messages: list[dict[str, Any]] = []
    for row in reversed(rows):
        row_keys = set(row.keys())
        user_text = redact(str(row["content"] or ""))[:12000]
        if redact_paths:
            user_text = _redact_artifact_paths(user_text)
        attachments = parse_message_attachments(row["attachments_json"]) if "attachments_json" in row_keys else []
        raw_tid = row["thread_id"] if "thread_id" in row_keys else None
        tid = str(raw_tid).strip() if isinstance(raw_tid, str) and raw_tid.strip() else "default"
        messages.append(
            {
                "id": str(row["id"]),
                "role": "user",
                "content": user_text,
                "state": str(row["state"] or "unknown"),
                "created": row["created"],
                "thread_id": tid,
                "attachments": attachments,
            }
        )
        reply_raw = row["reply"] or row["error"]
        if reply_raw:
            reply_text = redact(str(reply_raw))[:24000]
            if redact_paths:
                reply_text = _redact_artifact_paths(reply_text)
            sup_msg: dict[str, Any] = {
                "id": str(row["id"]) + ".reply",
                "role": "supervisor",
                "content": reply_text,
                "state": str(row["state"] or "unknown"),
                "created": row["created"],
                "thread_id": tid,
            }
            if "error_code" in row_keys and row["error_code"]:
                sup_msg["error_code"] = str(row["error_code"])
            if "error_model" in row_keys and row["error_model"]:
                sup_msg["error_model"] = str(row["error_model"])
            messages.append(sup_msg)

    buckets: dict[str, dict[str, Any]] = {}
    for trow in thread_rows:
        tid = str(trow["tid"] or "default")
        created_val = float(trow["created"]) if trow["created"] is not None else None
        msg_inc = 1 + (1 if (trow["reply"] or trow["error"]) else 0)
        entry = buckets.get(tid)
        if entry is None:
            atts = parse_message_attachments(trow["attachments_json"])
            buckets[tid] = {
                "thread_id": tid,
                "first_content": str(trow["content"] or ""),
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

    chat_threads: list[dict[str, Any]] = []
    for tid, entry in buckets.items():
        saved = saved_threads.get(tid)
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
        title = redact(title)[:80]
        if redact_paths:
            title = _redact_artifact_paths(title)
        chat_threads.append(
            {
                "thread_id": tid,
                "title": title,
                "title_source": title_source,
                "message_count": entry["message_count"],
                "turn_count": entry["turn_count"],
                "created_at": entry["created_at"],
                "updated_at": entry["updated_at"],
            }
        )
    chat_threads.sort(key=lambda item: (-(float(item["updated_at"] or 0.0)), item["thread_id"]))
    return project_name, messages, msg_count, last_msg_at, chat_threads


def read_chat_attachment_safe(run_path: Path, attachment_id: str) -> dict[str, Any]:
    """Read-only viewer for chat image attachments belonging to a run."""
    if not isinstance(attachment_id, str) or not CHAT_ATTACHMENT_ID.fullmatch(attachment_id):
        raise KeyError("unknown chat attachment")
    _, messages, _, _, _ = _read_desktop_metadata_readonly(run_path, redact_paths=True)
    matched: dict[str, Any] | None = None
    for msg in messages:
        for att in msg.get("attachments") or ():
            if isinstance(att, Mapping) and att.get("id") == attachment_id:
                matched = dict(att)
                break
        if matched is not None:
            break
    if matched is None:
        raise KeyError("chat attachment not found")
    raw, meta = read_chat_attachment_bytes(run_path, attachment_id, expected_meta=matched)
    encoded = base64.b64encode(raw).decode("ascii")
    return {
        **meta,
        "data_url": f"data:{meta['mime_type']};base64,{encoded}",
    }


def _normalize_stage_state(state: str) -> str:
    mapping = {
        "succeeded": "completed",
        "completed": "completed",
        "running": "running",
        "leased": "queued",
        "launching": "running",
        "waiting": "waiting",
        "queued": "queued",
        "pending_dispatch": "queued",
        "planned": "pending",
        "pending": "pending",
        "failed": "failed",
        "dead": "failed",
        "timed_out": "failed",
        "blocked": "waiting",
        "recovery_required": "waiting",
        "cancelled": "cancelled",
        "superseded": "completed",
    }
    return mapping.get(state, "pending")


def _build_stages_from_groups(groups: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {
        "preparation": {"label": "Preparation", "state": "pending", "items": []},
        "implementation": {"label": "Implementation", "state": "pending", "items": []},
        "testing": {"label": "Testing", "state": "pending", "items": []},
    }
    for grp in groups:
        for step in grp.get("steps") or ():
            stage_id = str(step.get("stage_id") or "")
            bucket_key = group_for_stage(stage_id)
            norm_state = _normalize_stage_state(str(step.get("state") or "pending"))
            buckets[bucket_key]["items"].append(
                {
                    "id": str(step.get("task_id") or step.get("id") or stage_id),
                    "label": str(step.get("label") or stage_id),
                    "stage_id": stage_id,
                    "state": norm_state,
                    "sdk_state": str(step.get("state") or "pending"),
                    "detail": str(step.get("result") or ""),
                    "attempts": len(step.get("attempts") or ()),
                    "active_agents": 1 if norm_state == "running" else 0,
                    "sdk_active_agents": 1 if norm_state == "running" else 0,
                    "label_is_stage": False,
                }
            )
    for bucket in buckets.values():
        states = {item["state"] for item in bucket["items"]}
        if "failed" in states:
            bucket["state"] = "failed"
        elif "running" in states:
            bucket["state"] = "running"
        elif "waiting" in states:
            bucket["state"] = "waiting"
        elif "queued" in states:
            bucket["state"] = "queued"
        elif bucket["items"] and states <= {"completed"}:
            bucket["state"] = "completed"
        elif "cancelled" in states:
            bucket["state"] = "cancelled"
        else:
            bucket["state"] = "pending"
    return buckets


def signature_of_run_detail(detail: Mapping[str, Any]) -> tuple[Any, ...]:
    """Compact deterministic state signature used to drive change-only SSE frames."""
    messages = detail.get("messages") or ()
    last_msg = messages[-1] if isinstance(messages, list) and messages else {}
    graph = detail.get("graph") or ()
    live = detail.get("live_events") or ()
    delivery = detail.get("delivery") if isinstance(detail.get("delivery"), Mapping) else {}
    gates = delivery.get("gates") or ()
    budget = detail.get("budget") if isinstance(detail.get("budget"), Mapping) else {}
    unblock = detail.get("unblock_action") if isinstance(detail.get("unblock_action"), Mapping) else {}
    driver = detail.get("driver_health") if isinstance(detail.get("driver_health"), Mapping) else {}
    bootstrap = detail.get("bootstrap") if isinstance(detail.get("bootstrap"), Mapping) else {}
    stages = detail.get("stages") if isinstance(detail.get("stages"), Mapping) else {}
    stage_sig = tuple(
        (
            key,
            grp.get("state") if isinstance(grp, Mapping) else None,
            tuple(
                (item.get("id"), item.get("state"), item.get("attempts"))
                for item in (grp.get("items") or ())
                if isinstance(item, Mapping)
            )
            if isinstance(grp, Mapping)
            else (),
        )
        for key, grp in sorted(stages.items())
    )
    graph_sig = tuple(
        (n.get("id"), n.get("state"), n.get("attempt_count"), n.get("error_code"))
        for n in graph
        if isinstance(n, Mapping)
    )
    supervisor = detail.get("supervisor") if isinstance(detail.get("supervisor"), Mapping) else {}
    return (
        detail.get("status") or detail.get("state"),
        detail.get("sdk_state"),
        detail.get("sdk_revision"),
        detail.get("revision"),
        detail.get("acceptance_status"),
        detail.get("stale"),
        detail.get("notice"),
        detail.get("error"),
        budget.get("used_tokens"),
        bool(supervisor.get("busy")),
        len(messages) if isinstance(messages, list) else 0,
        last_msg.get("id") if isinstance(last_msg, Mapping) else None,
        last_msg.get("state") if isinstance(last_msg, Mapping) else None,
        last_msg.get("thread_id") if isinstance(last_msg, Mapping) else None,
        last_msg.get("error_code") if isinstance(last_msg, Mapping) else None,
        len(last_msg.get("attachments") or ()) if isinstance(last_msg, Mapping) else 0,
        tuple(
            (th.get("thread_id"), th.get("title"), th.get("title_source"), th.get("turn_count"), th.get("message_count"))
            for th in (detail.get("chat_threads") or ())
            if isinstance(th, Mapping)
        ),
        tuple((ev.get("id"), ev.get("state"), ev.get("updated_at"), ev.get("target_task_id"),
               ev.get("decision_action"), ev.get("summary")) for ev in live if isinstance(ev, Mapping)),
        tuple(g.get("status") for g in gates if isinstance(g, Mapping)),
        len(delivery.get("jars") or ()),
        unblock.get("can_unblock"),
        unblock.get("block_kind"),
        driver.get("status"),
        driver.get("lease_held"),
        driver.get("driver_identity"),
        driver.get("worker_active"),
        driver.get("stalled_without_worker"),
        bootstrap.get("active"),
        bootstrap.get("phase"),
        bootstrap.get("revision"),
        bootstrap.get("error"),
        stage_sig,
        graph_sig,
    )


class DesktopProjectionProvider:
    """Unified read-only projection adapter backed by DesktopApplication."""

    def __init__(self, application: Any) -> None:
        self.application = application

    def list_runs(self) -> list[dict[str, Any]]:
        rows = self.application.state.recent()
        normalized: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item.setdefault("mod_id", item.get("project_name"))
            normalized.append(item)
        return normalized

    def get_run(self, run_id: str) -> dict[str, Any]:
        detail = localize_run_display(self.application.state.status(run_id))
        detail.setdefault("state", detail.get("status"))
        detail.setdefault("run_id", detail.get("execution_run_id") or detail.get("id"))
        req = detail.get("request") if isinstance(detail.get("request"), Mapping) else {}
        detail.setdefault("mod_id", req.get("mod_id") or detail.get("project_name"))
        ws = detail.get("workspace") if isinstance(detail.get("workspace"), Mapping) else {}
        if ws.get("branch") and "workspace_branch" not in detail:
            detail["workspace_branch"] = ws["branch"]
        return detail

    def read_artifact(self, run_id: str, filename: str) -> dict[str, Any]:
        return self.application.state.read_run_artifact(run_id, filename)

    def read_chat_attachment(self, run_id: str, attachment_id: str) -> dict[str, Any]:
        return self.application.state.read_chat_attachment(run_id, attachment_id)

    def submit_rework(
        self,
        run_id: str,
        *,
        target_ticket_ids: list[str] | None = None,
        instructions: str | None = None,
        resume_only: bool = False,
        operation_id: str | None = None,
        additional_seconds: int | None = None,
        additional_tokens: int | None = None,
        additional_agent_assignments: int | None = None,
        unlimited_budget: bool | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"resume_only": resume_only}
        if target_ticket_ids is not None:
            payload["target_ticket_ids"] = target_ticket_ids
        if instructions is not None:
            payload["instructions"] = instructions
        if operation_id is not None:
            payload["operation_id"] = operation_id
        if additional_seconds is not None:
            payload["additional_seconds"] = additional_seconds
        if additional_tokens is not None:
            payload["additional_tokens"] = additional_tokens
        if additional_agent_assignments is not None:
            payload["additional_agent_assignments"] = additional_agent_assignments
        if unlimited_budget is not None:
            payload["unlimited_budget"] = unlimited_budget
        run_detail = self.application.request("POST", f"/api/runs/{run_id}/rework", payload)
        return {
            "ok": True,
            "run_id": run_detail.get("execution_run_id") or run_id,
            "run": run_detail,
            **run_detail,
        }


class StandaloneProjectionProvider:
    """Unified read-only projection adapter backed by ProgressStore (web mode)."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self._is_real_store = isinstance(store, ProgressStore)

    def _discover_path(self, run_id: str) -> Path | None:
        if not self._is_real_store:
            return None
        return self.store._discover().get(run_id)

    def list_runs(self) -> list[dict[str, Any]]:
        raw_runs = self.store.list_runs()
        if not self._is_real_store:
            return list(raw_runs)
        discovered = self.store._discover()
        result: list[dict[str, Any]] = []
        for row in raw_runs:
            item = dict(row)
            rid = str(item.get("id") or "")
            run_path = discovered.get(rid)
            project_name = item.get("mod_id") or item.get("run_id") or rid
            source_loader = None
            target_loader = None
            branch = None
            msg_count = 0
            last_msg_at = None
            chat_threads: list[dict[str, Any]] = []
            if run_path is not None:
                desk_name, _, msg_count, last_msg_at, chat_threads = _read_desktop_metadata_readonly(
                    run_path,
                    redact_paths=True,
                )
                if desk_name:
                    project_name = desk_name
                hdr_path = run_path / "run.json"
                if hdr_path.is_file() and not hdr_path.is_symlink():
                    try:
                        hdr = read_json(hdr_path, limit=262144)
                        req = hdr.get("request") if isinstance(hdr.get("request"), Mapping) else {}
                        source_loader = req.get("source_loader")
                        target_loader = req.get("target_loader")
                        ws = req.get("local_workspace") if isinstance(req.get("local_workspace"), Mapping) else {}
                        branch = ws.get("branch") if isinstance(ws.get("branch"), str) else None
                    except Exception:
                        pass
            item["project_name"] = _safe(project_name, 150)
            item["status"] = str(item.get("state") or "unknown")
            item["source_minecraft"] = item.get("source_version") or None
            item["target_minecraft"] = item.get("target_version") or None
            item["source_loader"] = _safe(source_loader, 32) or None
            item["target_loader"] = _safe(target_loader, 32) or None
            item["branch"] = _safe(branch, 120) or None
            item["message_count"] = msg_count
            item["last_message_at"] = last_msg_at
            item["chat_threads"] = chat_threads
            result.append(item)
        return result

    def get_run(self, run_id: str) -> dict[str, Any]:
        row = self.store.get_run(run_id)
        if not self._is_real_store:
            return dict(row)
        enriched = dict(row)
        run_path = self._discover_path(run_id)
        enriched["status"] = str(enriched.get("state") or "unknown")
        enriched["execution_run_id"] = enriched.get("run_id") or run_id
        enriched["stages"] = _build_stages_from_groups(enriched.get("groups") or [])

        tok = enriched.get("token_usage") if isinstance(enriched.get("token_usage"), Mapping) else {}
        enriched["token_by_role"] = list(tok.get("by_role") or [])
        enriched["budget"] = {
            "max_seconds": None,
            "max_tokens": tok.get("max_tokens"),
            "used_tokens": tok.get("used_tokens"),
            "token_usage_complete": tok.get("usage_complete"),
            "exhausted": tok.get("exhausted"),
            "token_breakdown": tok.get("token_breakdown"),
        }

        created_at = enriched.get("created_at") or 0
        updated_at = enriched.get("updated_at") or created_at
        if enriched["status"] in TERMINAL:
            enriched["elapsed_seconds"] = max(0.0, float(updated_at) - float(created_at)) if created_at else 0.0
        else:
            enriched["elapsed_seconds"] = max(0.0, time.time() - float(created_at)) if created_at else 0.0

        project_name = enriched.get("mod_id") or enriched.get("run_id") or run_id
        messages: list[dict[str, Any]] = []
        chat_threads: list[dict[str, Any]] = []
        graph_nodes: list[dict[str, Any]] = []
        live_events: list[dict[str, Any]] = []
        delivery: dict[str, Any] | None = None
        req_info: dict[str, Any] = {
            "mod_id": enriched.get("mod_id") or None,
            "source_minecraft": enriched.get("source_version") or None,
            "target_minecraft": enriched.get("target_version") or None,
            "source_loader": None,
            "target_loader": None,
            "source_loader_version": None,
            "target_loader_version": None,
            "validation_scope": "full",
            "workflow_mode": "migration",
        }
        workspace_branch: str | None = None

        if run_path is not None:
            desk_name, messages, _, _, chat_threads = _read_desktop_metadata_readonly(run_path, redact_paths=True)
            if desk_name:
                project_name = desk_name
            hdr_path = run_path / "run.json"
            header: dict[str, Any] | None = None
            if hdr_path.is_file() and not hdr_path.is_symlink():
                try:
                    raw_hdr = read_json(hdr_path, limit=262144)
                    if isinstance(raw_hdr, dict):
                        header = raw_hdr
                except Exception:
                    header = None
            if header is not None:
                from ..lifecycle import compute_time_budget_state, effective_run_budget, read_run_config_readonly

                req_raw = header.get("request") if isinstance(header.get("request"), Mapping) else {}
                run_cfg = read_run_config_readonly(run_path, str(header.get("run_id") or ""))
                eff_budget = effective_run_budget(header, run_cfg)
                tstate = compute_time_budget_state(run_path, str(header.get("run_id") or ""), header)
                enriched["budget"]["max_seconds"] = tstate["max_seconds"]
                enriched["budget"]["remaining_seconds"] = (
                    round(float(tstate["remaining_seconds"]), 1) if tstate["remaining_seconds"] is not None else None
                )
                if enriched["budget"].get("max_tokens") is None:
                    enriched["budget"]["max_tokens"] = eff_budget.get("max_tokens")
                eff_max_tok = enriched["budget"].get("max_tokens")
                enriched["budget"]["unlimited_budget"] = bool(tstate["unlimited"] and eff_max_tok is None)
                enriched["budget"]["time_exhausted"] = bool(tstate["exhausted"])
                enriched["budget"]["token_exhausted"] = bool(tok.get("exhausted"))
                enriched["budget"]["exhausted"] = bool(tstate["exhausted"] or tok.get("exhausted"))
                enriched["budget"]["deadline_paused"] = bool(tstate["paused"])
                if enriched["status"] not in TERMINAL:
                    enriched["elapsed_seconds"] = tstate["active_elapsed_seconds"]
                for key in (
                    "mod_id",
                    "source_minecraft",
                    "target_minecraft",
                    "source_loader",
                    "target_loader",
                    "source_loader_version",
                    "target_loader_version",
                    "validation_scope",
                    "workflow_mode",
                ):
                    if key in req_raw and req_raw.get(key) is not None:
                        req_info[key] = _safe(req_raw.get(key), 120)
                ws_raw = req_raw.get("local_workspace") if isinstance(req_raw.get("local_workspace"), Mapping) else {}
                if isinstance(ws_raw.get("branch"), str):
                    workspace_branch = _safe(ws_raw["branch"], 120)
                raw_nodes, raw_events = _read_graph_and_live_readonly(run_path, str(header.get("run_id") or ""), web=True)
                for node in raw_nodes:
                    clean_node = dict(node)
                    clean_node["detail"] = _redact_artifact_paths(_safe(node.get("detail") or "", 1000))
                    clean_node["paths"] = [_sanitize_relative_path(p) for p in (node.get("paths") or ())]
                    clean_node["artifacts"] = [
                        {"name": _safe(a.get("name"), 80), "path": _sanitize_relative_path(str(a.get("path") or ""))}
                        for a in (node.get("artifacts") or ())
                        if isinstance(a, Mapping)
                    ]
                    graph_nodes.append(clean_node)
                live_events = raw_events
                raw_delivery = _read_delivery_summary(run_path, header)
                for gate in raw_delivery.get("gates") or ():
                    if isinstance(gate, dict):
                        if gate.get("summary"):
                            gate["summary"] = _redact_artifact_paths(redact(str(gate["summary"])))
                        gate["errors"] = [
                            _redact_artifact_paths(redact(str(err)))
                            for err in (gate.get("errors") or ())
                        ]
                delivery = raw_delivery

        runner_health = enriched.get("runner_health") if isinstance(enriched.get("runner_health"), Mapping) else {}
        watchdog_health = enriched.get("watchdog_health") if isinstance(enriched.get("watchdog_health"), Mapping) else {}
        enriched["driver_health"] = enriched.get("driver_health") or {
            "lease_held": runner_health.get("status") == "healthy",
            "status": str(runner_health.get("status") or "unknown"),
            "heartbeat_age_seconds": runner_health.get("heartbeat_age_seconds"),
            "watchdog_state": str(watchdog_health.get("state") or "unknown"),
        }
        enriched["project_name"] = _safe(project_name, 150)
        enriched["request"] = req_info
        enriched["graph"] = graph_nodes
        enriched["live_events"] = live_events
        enriched["delivery"] = delivery
        enriched["messages"] = messages
        enriched["chat_threads"] = chat_threads
        enriched["supervisor"] = {"busy": any(m.get("state") in {"queued", "running"} for m in messages)}
        # Never leak local host workspace paths over LAN in web mode.
        enriched["workspace"] = None
        enriched["workspace_branch"] = workspace_branch
        return localize_run_display(enriched)

    def read_invocation_detail(self, run_id: str, invocation_id: str) -> dict[str, Any]:
        return self.store.read_invocation_detail(run_id, invocation_id)

    def read_artifact(self, run_id: str, filename: str) -> dict[str, Any]:
        if not self._is_real_store:
            if hasattr(self.store, "read_run_artifact"):
                return self.store.read_run_artifact(run_id, filename)
            raise KeyError("artifact not found")
        run_path = self._discover_path(run_id)
        if run_path is None:
            raise KeyError(run_id)
        return read_run_artifact_safe(run_path, filename, redact_paths=True)

    def read_chat_attachment(self, run_id: str, attachment_id: str) -> dict[str, Any]:
        if not self._is_real_store:
            if hasattr(self.store, "read_chat_attachment"):
                return self.store.read_chat_attachment(run_id, attachment_id)
            raise KeyError("chat attachment not found")
        run_path = self._discover_path(run_id)
        if run_path is None:
            raise KeyError(run_id)
        return read_chat_attachment_safe(run_path, attachment_id)

    def submit_rework(
        self,
        run_id: str,
        *,
        target_ticket_ids: list[str] | None = None,
        instructions: str | None = None,
        resume_only: bool = False,
        operation_id: str | None = None,
        additional_seconds: int | None = None,
        additional_tokens: int | None = None,
        additional_agent_assignments: int | None = None,
        unlimited_budget: bool | None = None,
    ) -> dict[str, Any]:
        return self.store.submit_rework(
            run_id,
            target_ticket_ids=target_ticket_ids,
            instructions=instructions,
            resume_only=resume_only,
            operation_id=operation_id,
            additional_seconds=additional_seconds,
            additional_tokens=additional_tokens,
            additional_agent_assignments=additional_agent_assignments,
            unlimited_budget=unlimited_budget,
        )
