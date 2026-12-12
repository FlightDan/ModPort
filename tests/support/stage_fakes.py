"""Deterministic Triad @step and Role handlers & clock fakes for ModPort 2.0.0 integration tests."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any
import zipfile

from dispatcher_sdk.workflows import Decision, StepContext
from dispatcher_sdk.workflows.contracts import synthesize_mock
from dispatcher_sdk.workflows.testrun import _choose_mock_git_path

from modport.contracts import ExecutionError
from modport.evidence import current_lock_fds
from modport.sdk_workflows import ALL_WORKFLOW_ROLES
from modport.triad_contracts import run_dir_from_ctx


def write_fixture_declared_artifacts(ctx: StepContext) -> None:
    """Materialize valid declared artifact files in `ctx.workspace` matching `ctx.role`."""
    c_obj = ALL_WORKFLOW_ROLES.get(ctx.role)
    if c_obj is None:
        return
    if hasattr(c_obj, "for_instance"):
        c_obj = c_obj.for_instance(ctx.instance_key)
    for art_name, decl in c_obj.declared_artifacts.items():
        if not decl.path:
            continue
        dest = ctx.workspace / decl.path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.suffix == ".jar" or dest.suffix == ".zip":
            with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("META-INF/neoforge.mods.toml", 'modLoader="javafml"\n[[mods]]\nmodId="examplemod"\n')
        elif decl.kind == "json" or dest.suffix == ".json":
            if art_name in {"development_plan", "development_plan_raw", "normalized_dev_plan"}:
                payload: dict[str, Any] = {"tasks": [{"id": "unit_core", "dependencies": [], "owned_paths": ["src/main/**"]}]}
            elif art_name == "locked_manifest":
                payload = {"minecraft_version": "1.21.1", "neoforge_version": "21.1.77", "java_version": 21, "gradle_version": "8.10.2"}
            elif art_name in {"goal_report", "coder_goal_report"}:
                payload = {"status": "completed", "unit": ctx.instance_key or "unit_core", "touched_files": ["src/main/Mock.java"]}
            elif art_name == "skill_lookup_manifest":
                payload = {"requested_kinds": ["platform", "java"], "reusable_kinds": [], "identities": {}}
            elif art_name == "probe_bundle":
                payload = {"source": "fixture", "files": {}}
            elif art_name == "probe_validation":
                payload = {"status": "passed", "phase": "completed", "errors": [], "unverified_checks": []}
            elif art_name == "probe_candidate_bundle":
                payload = {"target_loader": "neoforge", "files": {}}
            else:
                payload = {"fixture_artifact": art_name, "role": ctx.role, "rev": ctx.rev}
            dest.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        else:
            dest.write_text(f"# Fixture {art_name} ({ctx.role} rev={ctx.rev})\n", encoding="utf-8")

    if c_obj.produces_git_commit and not any(
        d.path and d.include_in_git for d in c_obj.declared_artifacts.values()
    ):
        rel = _choose_mock_git_path(c_obj, ticket_id=ctx.ticket_id)
        tracked = ctx.workspace / rel
        tracked.parent.mkdir(parents=True, exist_ok=True)
        tracked.write_text(f"// fixture commit {ctx.ticket_id} v{ctx.rev}\n", encoding="utf-8")


@dataclass
class FixtureHandler:
    fail_stage: str = ""
    fail_count: int = 0
    reject_stage: str = ""
    raise_stage: str = ""
    raise_message: str = "uncertain external modification"
    resolve_research_gaps: bool = False
    overrides: Mapping[str, Callable[..., Any]] = field(default_factory=dict)
    _attempts: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __call__(self, ctx: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(ctx, Mapping) and not hasattr(ctx, "role"):
            if ctx.get("kind") == "escalation_audit":
                audit_override = (
                    self.overrides.get("escalation_audit")
                    or self.overrides.get("modport.escalation_audit")
                    or self.overrides.get("supervisor")
                    or self.overrides.get("modport.supervisor")
                )
                if audit_override is not None:
                    return audit_override(ctx, *args, **kwargs)
                if isinstance(ctx.get("proposed_decision"), Mapping):
                    return Decision.coerce(ctx["proposed_decision"])
                return Decision.escalate("fixture escalation confirmed")
            override = self.overrides.get("supervisor") or self.overrides.get("modport.supervisor")
            if override is not None:
                return override(ctx, *args, **kwargs)
            if ctx.get("kind") == "periodic":
                return Decision.ok("periodic supervision ok")
            incident = ctx.get("incident") if isinstance(ctx.get("incident"), Mapping) else ctx
            fault_role = str((incident or {}).get("role") or "")
            if not fault_role:
                return Decision.ok("supervision ok")
            with self._lock:
                sup_attempt = self._attempts.get(f"sup:{fault_role}", 0) + 1
                self._attempts[f"sup:{fault_role}"] = sup_attempt
            if self.raise_stage and fault_role == self.raise_stage:
                return Decision.escalate("uncertain external modification")
            if self.fail_stage and fault_role == self.fail_stage and sup_attempt <= max(1, self.fail_count):
                return Decision.retry("fixture supervisor retry")
            return Decision.escalate("fixture supervisor escalate")

        role = ctx.role
        phase_key = f"{role}[{ctx.instance_key}]" if ctx.instance_key else ""
        override = (
            (self.overrides.get(phase_key) if phase_key else None)
            or self.overrides.get(role)
            or self.overrides.get(f"modport.{role}")
        )
        if override is not None:
            return override(ctx, *args, **kwargs)

        with self._lock:
            attempt = self._attempts.get(role, 0) + 1
            self._attempts[role] = attempt

        root = run_dir_from_ctx(ctx)
        if role == self.raise_stage or (phase_key and phase_key == self.raise_stage):
            (root / "partial.txt").write_text("partial external action", encoding="utf-8")
            raise RuntimeError(self.raise_message)
        if (role == self.fail_stage or (phase_key and phase_key == self.fail_stage)) and attempt <= self.fail_count:
            raise ExecutionError("fixture result", code="fixture_failure", retryable=True)

        c_obj = ALL_WORKFLOW_ROLES.get(role)
        if c_obj is not None and hasattr(c_obj, "for_instance"):
            c_obj = c_obj.for_instance(ctx.instance_key)
        if c_obj is not None and c_obj.session_mode == "keyed":
            ctx.bind_session(ctx.session_id or f"fixture-sess:{role}:{ctx.instance_key or 'default'}")

        if ctx.ticket_kind == "decision" or role in {"code_review", "skill_review", "supervisor"}:
            dctx = ctx.decision_context or {}
            if role == "supervisor":
                incident = dctx.get("incident") if isinstance(dctx.get("incident"), Mapping) else dctx
                fault_role = str((incident or {}).get("role") or "")
                if fault_role == self.raise_stage:
                    return Decision.escalate("uncertain external modification")
                if fault_role == self.fail_stage and attempt <= max(1, self.fail_count):
                    return Decision.retry("fixture supervisor retry")
                return Decision.escalate("fixture supervisor escalate")
            if role == self.reject_stage and attempt <= self.fail_count:
                allowed = list(dctx.get("allowed_rework_targets") or ())
                if allowed:
                    coder_targets = [t["ticket_id"] for t in allowed if t.get("role") == "coder"]
                    target_tid = coder_targets[0] if coder_targets else allowed[0]["ticket_id"]
                    return Decision.rework(target_tid, instructions="repair this exact failure")
            return Decision.ok("fixture approved")

        write_fixture_declared_artifacts(ctx)
        if role == "delivery":
            pkg = root / "artifacts" / "packages" / "examplemod-1.0.0.jar"
            pkg.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(pkg, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("META-INF/neoforge.mods.toml", 'modLoader="javafml"\n[[mods]]\nmodId="examplemod"\n')
            (root / "artifacts" / "delivery-report.json").write_text(
                json.dumps({"delivered": True, "packages": [pkg.relative_to(root).as_posix()]}, indent=2) + "\n",
                encoding="utf-8",
            )

        out = synthesize_mock(c_obj.output_schema) if (c_obj is not None and c_obj.output_schema is not None) else {"status": "completed"}
        if isinstance(out, dict):
            if role == "environment":
                out.update(minecraft_version="1.21.1", neoforge_version="21.1.77", java_version=21, gradle_version="8.10.2")
            elif role == "probe_prepare":
                out.update(status="ready", source="cache", needs_adapt=False, target_loader="neoforge", target_minecraft="26.1", loader_version="26.1.0")
            elif role == "probe_validate":
                out.update(status="passed", phase="completed", errors=[])
            elif role == "probe_lock":
                out.update(status="locked", locked_dir="artifacts/harness-wiring/locked-probe", source="cache")
            elif role == "probe_adapter":
                out.update(status="submitted", target_loader="neoforge", files_written=[])
            elif role == "coder" and ctx.instance_key:
                out["unit"] = str(ctx.instance_key)
            elif role == "skill_diff" and ctx.instance_key in {"platform", "java"}:
                out["kind"] = str(ctx.instance_key)
            elif role == "target_integrate_build":
                out["status"] = "passed"
                out["needs_integration_fix"] = False
                out["alignment_status"] = "passed"
            elif role == "target_verify":
                scope_arg = kwargs.get("scope")
                is_cp = scope_arg == "compile_package"
                out["preflight_status"] = "passed"
                out["alignment_status"] = "passed"
                out["server_probe_status"] = "unverified" if is_cp else "passed"
                out["client_probe_status"] = "unverified" if is_cp else "passed"
            elif role == "delivery":
                ver_in = kwargs.get("verify")
                ver_data = getattr(ver_in, "data", ver_in)
                is_unv = isinstance(ver_data, Mapping) and ver_data.get("server_probe_status") == "unverified"
                out["status"] = "unverified" if is_unv else "succeeded"
        return out


def registry(**kwargs: Any) -> dict[str, Callable[..., Any]]:
    """Return a full native Triad stage/role handler mapping backed by a shared FixtureHandler."""
    shared = FixtureHandler(**kwargs)
    return {role_name: shared for role_name in ALL_WORKFLOW_ROLES}


class Clock:
    """Mutable deterministic clock callable for timeout/budget tests."""

    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class SlowFixture:
    """Subprocess-spawning Triad handler used to verify process-tree cancellation."""

    def __call__(self, ctx: StepContext, *args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        root = run_dir_from_ctx(ctx)
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            pass_fds=current_lock_fds(),
            start_new_session=True,
        )
        (root / "child-pid").write_text(str(child.pid), encoding="utf-8")
        try:
            deadline = time.monotonic() + 60.0
            while child.poll() is None and time.monotonic() < deadline:
                if callable(getattr(ctx, "_cancel_check", None)):
                    ctx._cancel_check()
                time.sleep(0.05)
        finally:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait(timeout=5.0)
        raise AssertionError("timeout or cancellation must stop the process tree")
