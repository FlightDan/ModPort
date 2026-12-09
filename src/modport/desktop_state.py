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
from .lifecycle import read_driver_observation_readonly
from .platform_files import FileLock
from .runner import is_driver_lease_held
from .sdk_compat import open_sdk_state_readonly, sdk_state_db_path

TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
IRREVERSIBLE_TERMINAL = frozenset({"succeeded", "cancelled"})
INSTANCE_ID = re.compile(r"desktop-[a-f0-9]{32}\Z")
MAX_JSON_BYTES = 4 * 1024 * 1024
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


def read_sdk_token_budget_readonly(run_dir: str | Path, run_id: str | None = None) -> dict[str, Any]:
    """Read token and call budget consumption strictly read-only from state.sqlite3."""
    root = Path(run_dir).resolve()
    db_path = sdk_state_db_path(root)
    result: dict[str, Any] = {"used_tokens": None, "max_tokens": None, "limit_tokens": None, "exhausted": False, "usage_complete": False}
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
                    result["used_tokens"] = sum(int((json.loads(r[0]) if r[0] else {}).get("tokens") or 0) for r in top_rows)
                    result["usage_complete"] = True
                return result
            brow = conn.execute(
                "SELECT limits_json, used_json FROM sdk_budgets WHERE scope_id = ?",
                (f"run:{eff_id}",),
            ).fetchone()
            extra_rows = conn.execute(
                "SELECT used_json FROM sdk_budgets WHERE root_run_id = ? AND parent_scope_id IS NULL AND scope_id != ?",
                (eff_id, f"run:{eff_id}"),
            ).fetchall()
            extra_tok = sum(int((json.loads(r[0]) if r[0] else {}).get("tokens") or 0) for r in extra_rows)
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
                if isinstance(max_tok, int) and not isinstance(max_tok, bool):
                    result["max_tokens"] = max_tok
                    result["limit_tokens"] = max_tok
                    if (result["used_tokens"] or 0) >= max_tok:
                        result["exhausted"] = True
                if isinstance(max_calls, int) and not isinstance(max_calls, bool) and isinstance(used_calls, int):
                    if used_calls >= max_calls and max_calls == 0:
                        result["exhausted"] = True
            elif extra_rows:
                result["used_tokens"] = extra_tok
                result["usage_complete"] = True
        finally:
            conn.close()
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return result
    return result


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
    err = obs.get("error") if isinstance(obs.get("error"), Mapping) else {}
    rep = err.get("report") if isinstance(err.get("report"), Mapping) else {}
    msg = str(err.get("message") or err.get("type") or "")
    return bool(err.get("type") == "BudgetError" or rep.get("hard_stop") is True or "quota" in msg)


def _driver_history_process_alive(obs: Mapping[str, Any]) -> bool:
    from .run_monitor import driver_namespace_match, process_identity_state

    hist = obs.get("driver_history")
    if not isinstance(hist, Mapping):
        return False
    if driver_namespace_match(hist) is False:
        return False
    pid = hist.get("pid")
    birth = hist.get("birth")
    if not isinstance(birth, str) or not birth:
        boot, ticks = hist.get("boot_id"), hist.get("start_ticks")
        if boot and ticks is not None:
            birth = f"{boot}:{ticks}"
    return process_identity_state(pid if type(pid) is int else None, birth if isinstance(birth, str) else None) is True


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


def _execution_liveness(root: Path, header: Mapping[str, Any], value: dict[str, Any]) -> str | None:
    """Add bounded read-only process facts without changing Run lifecycle state."""
    from .run_monitor import process_identity_state, read_run_availability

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
            from .execution_progress import read_execution_progress

            observed = read_run_availability(root, header["run_id"], sample_limit=100, effect_scan_limit=0)
            value["sdk_state"] = observed.run_state
            value["sdk_observed_at"] = observed.observed_at
            summaries = {item.execution_id: item for item in observed.summaries}
            until = time.monotonic() + 0.3
            for item in active[:16]:
                summary = summaries.get(item.get("execution_id"))
                if summary is None or summary.task_id != item["id"]:
                    item["worker_process"]["reason"] = "current_sdk_execution_not_observed"
                    continue
                item["sdk_state"] = summary.state
                if summary.state != "running":
                    item["sdk_active_agents"] = item["active_agents"] = 0
                    item["worker_process"]["reason"] = "sdk_execution_not_running"
                    continue
                if until - time.monotonic() <= 0 or observed.snapshot_consistency == "concurrent_change":
                    item["worker_process"]["reason"] = "observation_budget_or_consistency_unknown"
                    continue
                prog = read_execution_progress(root, summary.execution_id) if summary.execution_id else None
                w_pid = prog.get("worker_pid") if isinstance(prog, dict) else None
                w_birth = prog.get("worker_birth") if isinstance(prog, dict) else None
                if isinstance(w_pid, int) and w_pid > 0 and isinstance(w_birth, str) and w_birth:
                    alive = process_identity_state(w_pid, w_birth)
                    if alive is True:
                        item["worker_process"] = {"state": "alive", "reason": "worker_pid_verified", "identity": {"pid": w_pid, "birth": w_birth}, "observed_at": now}
                        item["active_agents"] = 1
                    elif alive is False:
                        item["worker_process"] = {"state": "exited", "reason": "sdk_process_exit_observed", "identity": {"pid": w_pid, "birth": w_birth}, "observed_at": now}
                        item["active_agents"] = 0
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
        from .telemetry import record_event, redact

        record_event(
            header["run_dir"], f"desktop-error:{header['run_id']}:{phase}:{revision}",
            "desktop.error", {"phase": phase, "error_type": type(error).__name__, "detail": redact(str(error))},
            run_id=header["run_id"],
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
            connection.execute(
                "INSERT INTO instances(id,project_name,created) VALUES (?,?,?)",
                (instance_id, project_name, time.time()),
            )
        atomic_json(root / "desktop-instance.json", {
            "id": instance_id, "application_root": str(self.root),
            "source_identity_notice": source_identity_notice, "source_details": source_details,
        })

    def reserve_workspace(self, instance_id: str, path: str | Path) -> None:
        self.run_dir(instance_id)
        resolved = Path(path).resolve(strict=True)
        with self.transaction() as connection:
            for row in connection.execute("SELECT path,instance FROM workspace_reservations").fetchall():
                if row["instance"] == instance_id:
                    if Path(row["path"]) != resolved:
                        raise ValueError("实例不能更换已经预留的开发目录。")
                    return
                other = Path(row["path"])
                if resolved == other or resolved in other.parents or other in resolved.parents:
                    raise ValueError("该目录与另一迁移实例的开发区重叠；请先结束该实例或选择独立开发区。")
            connection.execute("INSERT INTO workspace_reservations(path,instance) VALUES (?,?)", (str(resolved), instance_id))

    def release_workspace(self, instance_id: str) -> None:
        with self.transaction() as connection:
            connection.execute("DELETE FROM workspace_reservations WHERE instance=?", (instance_id,))

    def ensure_workspace_reserved(self, instance_id: str, path: str | Path) -> None:
        self.reserve_workspace(instance_id, path)

    def release_workspace_if_quiescent(
        self, instance_id: str, run_root: str | Path, *,
        state: str | None = None, watchdog_terminal: bool = False,
    ) -> bool:
        """Release direct workspace reservation only when all 4 quiescence & terminal conditions hold."""
        root = Path(run_root).resolve()
        if is_driver_lease_held(root):
            return False
        obs = read_driver_observation_readonly(root)
        if _driver_history_process_alive(obs):
            return False
        auth_state = obs.get("status") if obs.get("status") != "unknown" else state
        terminal_ok = (
            auth_state in IRREVERSIBLE_TERMINAL
            or (auth_state == "failed" and (watchdog_terminal or _is_unrecoverable_failure(obs)))
        )
        if not terminal_ok:
            return False
        with self.transaction() as connection:
            if is_driver_lease_held(root):
                return False
            connection.execute("DELETE FROM workspace_reservations WHERE instance=?", (instance_id,))
        return True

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

    def recent(self, limit: int = 15) -> list[dict[str, Any]]:
        with self.transaction() as connection:
            rows = connection.execute("SELECT * FROM instances ORDER BY created DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for record in rows:
            try:
                status = self.status(record["id"])
                result.append({key: status[key] for key in ("id", "project_name", "status")})
            except (OSError, ValueError, KeyError):
                result.append({"id": record["id"], "project_name": record["project_name"], "status": "unknown"})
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
                "SELECT * FROM messages WHERE instance=? AND state='queued' ORDER BY created LIMIT 1",
                (instance_id,),
            ).fetchone()
        return dict(row) if row else None

    def complete_message(self, message_id: str, reply: str, *, task_id: str | None = None) -> None:
        with self.transaction() as connection:
            connection.execute(
                "UPDATE messages SET state='completed',task_id=COALESCE(?,task_id),reply=? WHERE id=?",
                (task_id, str(reply)[:24000], message_id),
            )

    def fail_message(self, message_id: str, reason: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "UPDATE messages SET state='failed',error=? WHERE id=? AND state IN ('queued','running')",
                (str(reason)[:12000], message_id),
            )

    def messages(self, instance_id: str) -> list[dict[str, Any]]:
        with self.transaction() as connection:
            rows = connection.execute("SELECT * FROM messages WHERE instance=? ORDER BY created DESC LIMIT 50", (instance_id,)).fetchall()
        result = []
        for row in reversed(rows):
            result.append({"id": row["id"], "role": "user", "content": row["content"], "state": row["state"]})
            if row["reply"] or row["error"]:
                result.append({"id": row["id"] + ".reply", "role": "supervisor", "content": row["reply"] or row["error"], "state": row["state"]})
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
                    connection.execute("UPDATE messages SET state='completed',task_id=?,reply=? WHERE id=?", (task_id, reply, row["id"]))
                elif execution_state in {"failed", "cancelled", "rejected", "timed_out", "dead"} or result.get("status") in {"failed", "blocked"}:
                    detail = result.get("detail") or json.dumps(attempt.get("error") or {}, ensure_ascii=False) or execution_state
                    connection.execute("UPDATE messages SET state='failed',task_id=?,error=? WHERE id=?", (task_id, str(detail)[:12000], row["id"]))
                elif execution_state != "planned":
                    if snapshot["state"] in TERMINAL:
                        connection.execute(
                            "UPDATE messages SET state='failed',task_id=?,error=? WHERE id=?",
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
            from .run_monitor import read_run_availability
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
        metadata = read_json(root / "desktop-instance.json", limit=8192)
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
        return value


def managed_state(header: Mapping[str, Any]) -> DesktopState | None:
    root = Path(header["run_dir"])
    marker = root / "desktop-instance.json"
    if not marker.exists():
        return None
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("desktop instance marker must be a regular file")
    key = (info.st_mtime_ns, info.st_size)
    cached = _managed_stores.get(str(root))
    if cached and cached[0] == key:
        return cached[1]
    value = read_json(marker, limit=4096)
    state = DesktopState(value["application_root"])
    if state.run_dir(value["id"]).resolve() != root.resolve():
        raise ValueError("desktop instance marker lies outside its application root")
    state.get(value["id"])
    _managed_stores[str(root)] = (key, state)
    return state


def managed_instance_id(header: Mapping[str, Any]) -> str | None:
    return Path(header["run_dir"]).name if managed_state(header) is not None else None


def group_for_stage(stage: str) -> str:
    if stage == "supervisor":
        return "preparation"
    if stage in {"coder", "goal_prepare", "implementation", "development_integrate", "code_cleanup"}:
        return "implementation"
    if stage in {"target_build", "code_review", "delivery", "final_cleanup"} or stage.startswith(("acceptance_", "client_", "artifact_")):
        return "testing"
    return "preparation"


def _publish_monitor_status(header: Mapping[str, Any], snapshot: Mapping[str, Any], now: float) -> bool:
    from .execution_progress import read_execution_progress

    run_root = Path(header["run_dir"])
    tasks = snapshot.get("tasks") or {}
    waits = snapshot.get("waits") or {}
    app = snapshot.get("application_state") or {}
    active_samples, progress_rows = [], []
    active_leases = queued_ready = recovery_req = 0
    for tid, task in sorted(tasks.items()):
        atts = (task or {}).get("attempts") or ()
        if not atts:
            continue
        cur = atts[-1]
        st = str(cur.get("state") or "")
        if st in {"running", "leased"}:
            active_leases += 1
            exec_id = str((cur.get("command") or {}).get("execution_id") or "")[:128]
            if len(active_samples) < 8:
                active_samples.append({"task_id": tid[:256], "execution_id": exec_id, "state": st})
            if exec_id and len(progress_rows) < 8:
                prog_doc = read_execution_progress(run_root, exec_id)
                if isinstance(prog_doc, dict):
                    progress_rows.append(prog_doc)
        elif st in {"queued", "pending_dispatch"}:
            queued_ready += 1
        elif st == "recovery_required":
            recovery_req += 1
    open_waits = sum(1 for w in waits.values() if isinstance(w, dict) and w.get("state") == "open")
    run_state = str(snapshot.get("state") or "running")
    overall = run_state if run_state in TERMINAL else ("waiting" if open_waits > 0 else ("running" if tasks else "queued"))
    acc = str(app.get("acceptance_status") or "unverified")
    err_reason = app.get("terminal_reason") or app.get("stop_reason")
    monitor_doc = {
        "run_id": header["run_id"],
        "generation": int(snapshot.get("generation", 1) or 1),
        "revision": snapshot.get("revision"),
        "run_state": run_state, "overall_status": overall, "observed_at": now,
        "complete": True, "snapshot_consistency": "consistent",
        "acceptance": {"status": acc if acc in {"unverified", "verified", "failed"} else "unverified", "source": "modport_run_index"},
        "counts": {"task_count": len(tasks), "active_leases": active_leases, "queued_ready": queued_ready, "open_waits": open_waits, "recovery_required": recovery_req},
        "active_samples": active_samples, "execution_progress": progress_rows,
        **({"error": str(err_reason)[:300]} if err_reason else {}),
    }
    try:
        monitor_path = run_root / "artifacts" / "monitor" / "monitor-status.json"
        if not monitor_path.is_symlink():
            prev_mon = read_json(monitor_path, limit=524288) if monitor_path.is_file() else None
            if _is_stale_projection(
                prev_mon, run_id=header["run_id"], run_id_key="run_id", state_key="run_state", rev_key="revision",
                new_gen=int(snapshot.get("generation", 1) or 1),
                new_rev=snapshot.get("revision") if type(snapshot.get("revision")) is int else None,
                new_state=run_state,
            ):
                return False
            atomic_json(monitor_path, monitor_doc)
    except (OSError, ValueError):
        pass
    return True


def publish_snapshot(header: Mapping[str, Any], snapshot: Mapping[str, Any], *, force: bool = False) -> None:
    """Publish monotonic read-only desktop-status.json and monitor-status.json projections."""
    if snapshot.get("run_id", header["run_id"]) != header["run_id"]:
        raise ValueError("desktop snapshot names a different execution Run")
    now = time.time()
    new_gen = int(snapshot.get("generation", 1) or 1)
    new_rev = snapshot.get("revision") if type(snapshot.get("revision")) is int else None
    key = (header["run_dir"], header["run_id"], new_gen, new_rev, snapshot["state"])
    with _publish_lock:
        previous = _published.get(header["run_dir"])
        if not force and previous and previous[0] == key and now - previous[1] < 3:
            return
        _published[header["run_dir"]] = (key, now)
    run_root = Path(header["run_dir"])
    lock_dir = run_root / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with FileLock(lock_dir / "projection.lock"):
        if not _publish_monitor_status(header, snapshot, now):
            return
        state = managed_state(header)
        if state is None:
            return
        instance_id = managed_instance_id(header)
        assert instance_id is not None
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
            return
        if snapshot["state"] in TERMINAL:
            state.release_workspace_if_quiescent(
                instance_id, run_root, state=str(snapshot["state"]),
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
