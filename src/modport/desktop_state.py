"""Application-owned desktop registry, workspace reservations, and read-only UI projections."""

from __future__ import annotations

from collections.abc import Mapping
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
from .platform_files import FileLock
from .runner import is_driver_lease_held
from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path

TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
IRREVERSIBLE_TERMINAL = frozenset({"succeeded", "cancelled"})
INSTANCE_ID = re.compile(r"desktop-[a-f0-9]{32}\Z")
MAX_JSON_BYTES = 4 * 1024 * 1024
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
    if prev_state in IRREVERSIBLE_TERMINAL:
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


def _read_graph_and_live_readonly(root: Path, run_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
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
                "planned": "queued", "leased": "queued", "running": "running", "succeeded": "completed",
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
        conn = open_sdk_state_readonly(db_path)
        try:
            rows = conn.execute(
                "SELECT invocation_id, request_id, agent, state, created_at "
                "FROM sdk_invocations WHERE run_id = ? ORDER BY created_at DESC LIMIT 20",
                (run_id,),
            ).fetchall()
            for inv_id, req_id, agent, st, created_at in rows:
                events.append({
                    "id": str(inv_id or "")[:64],
                    "request_id": str(req_id or "")[:160],
                    "agent": str(agent or "")[:64],
                    "state": str(st or "unknown")[:32],
                    "created_at": created_at,
                })
        finally:
            conn.close()
    except Exception:
        events = []
    return nodes, events


def _read_driver_health_summary(root: Path, instance_id: str, header: Mapping[str, Any]) -> dict[str, Any]:
    obs = read_driver_observation_readonly(root, header.get("run_id"))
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
    hb = hist.get("heartbeat_at") or hist.get("updated_at")
    age = max(0.0, time.time() - float(hb)) if isinstance(hb, (int, float)) and not isinstance(hb, bool) else None
    suppressed = bool(isinstance(ctrl, dict) and ctrl.get("suppressed") is True)
    return {
        "lease_held": bool(obs.get("lease_held")),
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
        self.instances = self.root / "instances"
        self.instances.mkdir(exist_ok=True, mode=0o700)
        self.database = self.root / "desktop.sqlite3"
        if self.database.is_symlink() or self.instances.is_symlink():
            raise ValueError("application directories must not be symbolic links")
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
            migrations = {
                "instances": {"phase": "TEXT NOT NULL DEFAULT 'ready'", "marker_json": "TEXT",
                              "desired_state": "TEXT NOT NULL DEFAULT 'running'", "control_rev": "INTEGER NOT NULL DEFAULT 0"},
                "messages": {"request_id": "TEXT", "payload_json": "TEXT", "claim_id": "TEXT"},
                "workspace_reservations": {"version": "TEXT NOT NULL DEFAULT 'legacy'"},
            }
            for table, columns in migrations.items():
                current = {r["name"] for r in connection.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in current:
                        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def creation(self, operation_id: str, request_json: str):
        with self.transaction() as db:
            op = db.execute("SELECT * FROM create_operations WHERE operation_id=?", (operation_id,)).fetchone()
        if op and op["request_json"] != request_json:
            from .desktop_i18n import t
            raise ValueError(t("该 operation_id 已绑定不同的创建参数。"))
        return dict(op) if op else None

    def begin_creation(self, operation_id, request_json, instance, name, plan, workspace_path):
        marker = {"id": instance, "application_root": str(self.root),
                  "source_identity_notice": plan["notice"], "source_details": None}
        with self.transaction() as db:
            db.execute("INSERT INTO create_operations VALUES (?,?,?,?)",
                       (operation_id, request_json, instance, json.dumps(plan)))
            db.execute("INSERT INTO instances(id,project_name,created,phase,marker_json) VALUES (?,?,?,'preparing',?)",
                       (instance, name, time.time(), json.dumps(marker)))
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
        path = self.instances / instance_id
        if path.is_symlink() or path.resolve().parent != self.instances.resolve():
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
        with self.transaction() as connection:
            marker = {"id": instance_id, "application_root": str(self.root),
                      "source_identity_notice": source_identity_notice, "source_details": source_details}
            connection.execute("INSERT INTO instances(id,project_name,created,marker_json) VALUES (?,?,?,?) "
                               "ON CONFLICT(id) DO UPDATE SET marker_json=excluded.marker_json",
                               (instance_id, project_name, time.time(), json.dumps(marker)))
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
        result = []
        for record in rows:
            inst_id = record["id"]
            cnt, latest = msg_stats.get(inst_id, (0, None))
            meta_extra: dict[str, Any] = {
                "created_at": record["created"],
                "message_count": cnt,
                "last_message_at": latest,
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

    def enqueue_message(self, instance_id: str, content: str) -> dict[str, Any]:
        self.get(instance_id)
        if not isinstance(content, str) or not content.strip() or len(content) > 12000:
            raise ValueError("message must contain 1–12000 characters")
        auth_status = self._authoritative_sdk_status(instance_id)
        projection = self.status(instance_id)
        if auth_status in TERMINAL or projection["status"] in TERMINAL:
            raise ValueError("此实例已结束，不能再调度监督对话。")
        identifier = uuid.uuid4().hex
        with self.transaction() as connection:
            if self._authoritative_sdk_status(instance_id) in TERMINAL:
                raise ValueError("此实例已结束，不能再调度监督对话。")
            pending = connection.execute(
                "SELECT count(*) FROM messages WHERE instance=? AND state IN ('queued','running')",
                (instance_id,),
            ).fetchone()[0]
            if pending:
                raise ValueError("Supervisor 正在处理上一条消息，请稍后再发送。")
            connection.execute(
                "INSERT INTO messages(id,instance,content,created,state) VALUES (?,?,?,?,'queued')",
                (identifier, instance_id, content.strip(), time.time()),
            )
        return {"id": identifier, "role": "user", "content": content.strip(), "state": "queued"}

    def queued_message(self, instance_id: str) -> dict[str, Any] | None:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM messages WHERE instance=? AND state IN ('queued','running') ORDER BY created LIMIT 1",
                (instance_id,),
            ).fetchone()
        return dict(row) if row else None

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
            return bool(db.execute("UPDATE messages SET state='completed',task_id=?,reply=?,error=NULL "
                                   "WHERE id=? AND state='running' AND claim_id=?",
                                   (task_id, str(reply)[:24000], message_id, claim_id)).rowcount)

    def fail_message(self, message_id, reason, *, claim_id=None):
        with self.transaction() as db:
            db.execute("UPDATE messages SET state='failed',error=?,reply=NULL WHERE id=? AND "
                       "((state='queued' AND ? IS NULL) OR (state='running' AND claim_id=?))",
                       (str(reason)[:12000], message_id, claim_id, claim_id))

    def messages(self, instance_id: str) -> list[dict[str, Any]]:
        with self.transaction() as connection:
            rows = connection.execute("SELECT * FROM messages WHERE instance=? ORDER BY created DESC LIMIT 50", (instance_id,)).fetchall()
        result = []
        for row in reversed(rows):
            result.append({"id": row["id"], "role": "user", "content": row["content"], "state": row["state"], "created": row["created"]})
            if row["reply"] or row["error"]:
                result.append({"id": row["id"] + ".reply", "role": "supervisor", "content": row["reply"] or row["error"], "state": row["state"], "created": row["created"]})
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
        if record["phase"] in {"preparing", "preparing_workspace", "submitting", "abandoned"} and not (root / "run.json").is_file():
            return {"id": instance_id, "project_name": record["project_name"], "status": record["phase"],
                    "desired_state": record["desired_state"], "budget": {}, "stages": {}, "messages": [],
                    "supervisor": {"busy": False}, "elapsed_seconds": 0, "observed_at": record["created"]}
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
        value["supervisor"] = {"busy": any(m["state"] in {"queued", "running"} for m in value["messages"])}
        token = read_sdk_token_budget_readonly(root, header["run_id"])
        value["budget"]["used_tokens"] = token["used_tokens"]
        value["budget"]["token_usage_complete"] = token["usage_complete"]
        value["budget"]["token_breakdown"] = token["token_breakdown"]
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
        marker_path = root / "desktop-instance.json"
        metadata = (read_json(marker_path, limit=MAX_JSON_BYTES) if marker_path.exists()
                    else json.loads(record["marker_json"] or "{}"))
        from .workspace import validate_workspace_spec

        workspace = header.get("request", {}).get("local_workspace")
        if workspace is not None:
            validate_workspace_spec(workspace)
        value["workspace"] = workspace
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
            value["unblock_action"] = inspect_rework_recommendation_readonly(root, header["run_id"])
        except (OSError, ValueError, RuntimeError):
            value["unblock_action"] = {"can_unblock": False, "block_kind": "unavailable", "disabled_reason": "unavailable", "recommended_targets": [], "recommended_displays": [], "recommended_instructions": None, "available_targets": []}
        return value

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
                for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens", "model_turns"):
                    v = bd.get(k)
                    if isinstance(v, int) and v > 0:
                        bucket[k] += v
            else:
                totals["runs_incomplete"] += 1
        total_in = totals["total_input_tokens"]
        totals["cache_hit_ratio"] = round(totals["cache_read_input_tokens"] / total_in, 6) if total_in > 0 else None
        totals["days"] = int(days)
        totals["by_model"] = by_model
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
                "planned": "queued", "leased": "queued", "running": "running", "succeeded": "completed",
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
        budget = header["request"]["budget"]
        record = state.get(instance_id)
        run_state = str(snapshot["state"])
        if run_state not in TERMINAL:
            run_state = "waiting" if any(w.get("state") == "open" for w in snapshot.get("waits", {}).values()) else ("running" if tasks else "queued")
        app = snapshot.get("application_state") or {}
        acceptance = app.get("acceptance_status", "unverified")
        value: dict[str, Any] = {
            "id": instance_id, "execution_run_id": header["run_id"], "project_name": record["project_name"],
            "status": run_state, "sdk_state": snapshot["state"], "generation": new_gen,
            "elapsed_seconds": max(0, now - header["started_at"]),
            "budget": {"max_seconds": budget["max_seconds"], "max_tokens": budget.get("max_tokens"), "used_tokens": None, "token_usage_complete": False},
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
