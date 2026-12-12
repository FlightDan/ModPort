"""Advisory desktop conversations processed inside the active Driver's mounted AgentApp."""

from __future__ import annotations

from collections.abc import Mapping
import time
from typing import Any

from .desktop_state import TERMINAL, managed_instance_id, managed_state, read_sdk_token_budget_readonly
from .telemetry import redact


def build_chat_evidence(snapshot: Mapping[str, Any], header: Mapping[str, Any]) -> dict[str, Any]:
    app = snapshot.get("application_state") or {}
    evidence: dict[str, Any] = {
        "run_state": snapshot.get("state"),
        "sdk_revision": snapshot.get("revision"),
        "acceptance_status": app.get("acceptance_status", "unverified"),
        "stop_reason": app.get("stop_reason"),
        "agent_assignments": app.get("agent_assignments"),
        "deadline_epoch": header.get("deadline_epoch"),
        "tasks": [],
    }
    for identifier, task in list((snapshot.get("tasks") or {}).items())[-100:]:
        attempts = task.get("attempts") or []
        if not attempts:
            continue
        attempt = attempts[-1]
        value = (attempt.get("result") or {}).get("value") or {}
        value = value if isinstance(value, dict) else {}
        evidence["tasks"].append({
            "task_id": identifier,
            "state": attempt.get("state"),
            "execution_id": (attempt.get("command") or {}).get("execution_id"),
            "detail": str(value.get("detail") or attempt.get("error") or "")[:1500],
        })
    return evidence


def process_queued_desktop_chat(
    agent_app: Any, header: Mapping[str, Any], snapshot: Mapping[str, Any], *, clock: Any = time.time,
) -> bool:
    """Process at most one queued advisory UI message via the active Driver's mounted AgentApp."""
    store = managed_state(header)
    instance_id = managed_instance_id(header)
    app = snapshot.get("application_state") or {}
    if store is None or instance_id is None or snapshot.get("state") in TERMINAL or app.get("stop_reason"):
        return False
    deadline = header.get("deadline_epoch")
    if deadline is not None and (isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or clock() >= deadline):
        return False
    request = store.queued_message(instance_id)
    if request is None:
        return False
    from .platform_files import FileLock

    try:
        with FileLock(store.root / f"chat-{request['id']}.lock", blocking=False):
            return _dispatch_chat(store, agent_app, request, header, snapshot, app)
    except BlockingIOError:
        return False


def _dispatch_chat(store, agent_app, request, header, snapshot, app):
    import json

    budget = (header.get("request") or {}).get("budget") or {}
    limit = budget.get("max_agent_assignments")
    if request["state"] == "queued" and limit is not None and int(app.get("agent_assignments", 0) or 0) >= int(limit):
        store.fail_message(request["id"], "原有 assignment 预算已用完，监督消息未调度；没有延长预算。")
        return False
    if request["state"] == "queued" and read_sdk_token_budget_readonly(header["run_dir"], header.get("run_id"))["exhausted"]:
        store.fail_message(request["id"], "原有 Token 预算已用完，监督消息未调度；没有延长预算。")
        return False
    if agent_app is None or not callable(getattr(agent_app, "ask", None)):
        return False
    task_id = f"desktop.chat.{request['id']}"
    payload = {
        "kind": "desktop_chat",
        "desktop_chat": True,
        "message_id": request["id"],
        "message": request["content"],
        "evidence": build_chat_evidence(snapshot, header),
    }
    if request["state"] == "running" and not request.get("claim_id"):
        if request.get("request_id") and request.get("payload_json"):
            store.reconnect_message(request["id"], request["request_id"], json.loads(request["payload_json"]))
        elif callable(getattr(agent_app, "list_invocations", None)):
            # A truncated SDK scan cannot prove uniqueness for pre-upgrade messages.
            rows = agent_app.list_invocations(agent="supervisor", run_id=str(header["run_id"]), limit=1001)
            matches = [r for r in rows if isinstance(r.get("input"), Mapping) and
                       r["input"].get("message_id") == request["id"] and r["input"].get("kind") == "desktop_chat"
                       and r["input"].get("message") == request["content"]]
            if len(rows) <= 1000 and len(matches) == 1:
                store.reconnect_message(request["id"], matches[0]["request_id"], matches[0]["input"])
    claim = store.claim_message(request["id"], payload)
    if claim is None:
        return False
    try:
        resp = agent_app.ask(
            "supervisor",
            json.loads(claim["payload_json"]), request_id=claim["request_id"],
            root_run_id=str(header["run_id"]),
            parent_budget_scope_id=f"run:{header['run_id']}",
            charge_parent_call=True,
        )
        raw_reply = (
            getattr(resp, "output_text", None)
            or (resp.get("reason") if isinstance(resp, Mapping) else None)
            or getattr(resp, "reason", None)
            or str(resp)
        )
        text = str(raw_reply).strip()
        if not text:
            raise RuntimeError("Supervisor returned an empty answer")
        return store.complete_message(request["id"], text[:24000], task_id=task_id, claim_id=claim["claim_id"])
    except Exception as error:
        store.fail_message(request["id"], redact(str(error)), claim_id=claim["claim_id"])
        return False
