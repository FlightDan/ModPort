"""Bound and observe host input preparation independently of model execution."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import json
import math
import os
from pathlib import Path
import signal
import threading
import time
from typing import Any

from .atomic_resource import atomic_publish_file

DEFAULT_PREPARATION_TIMEOUT = 300.0
_CURRENT: ContextVar[InputPreparation | None] = ContextVar("modport_input_preparation", default=None)


class InputPreparationError(RuntimeError):
    code = "input_preparation_audit_failed"


class InputPreparationTimeout(InputPreparationError):
    def __init__(self, message: str, code: str = "input_preparation_timeout") -> None:
        super().__init__(message)
        self.code = code


class InputPreparation:
    def __init__(self, root: Path | str, step_id: str, *, run_deadline: float | None = None) -> None:
        raw = os.environ.get("MODPORT_INPUT_PREPARATION_TIMEOUT_SECONDS", str(DEFAULT_PREPARATION_TIMEOUT))
        try:
            self.limit = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("input preparation timeout must be positive and finite") from exc
        if not math.isfinite(self.limit) or not 0 < self.limit <= DEFAULT_PREPARATION_TIMEOUT:
            raise ValueError("input preparation timeout must be positive and no more than 300 seconds")
        self.step_id = str(step_id)
        self.run_deadline = run_deadline
        if self.run_deadline is not None and (
            isinstance(self.run_deadline, bool)
            or not isinstance(self.run_deadline, (int, float))
            or not math.isfinite(self.run_deadline)
        ):
            raise ValueError("Run deadline must be finite")
        self.root = Path(root).resolve()
        safe_name = self.step_id.replace("/", "_").replace(":", "_")
        self.path = self.root / "artifacts" / "input-preparation" / f"{safe_name}.json"
        self.started = time.monotonic()
        self.excluded = 0.0
        self.paused_at: float | None = None
        self.pause_depth = 0
        self.phase = "initialization"
        self.phases: dict[str, dict[str, Any]] = {}
        self.counters: dict[str, int] = {}
        self.last_save = 0.0
        self.status = "preparing"
        self.owns_alarm = False
        self.old_alarm_handler: Any = None
        self.audit_interrupted = False

    def elapsed(self) -> float:
        now = self.paused_at if self.paused_at is not None else time.monotonic()
        return max(0.0, now - self.started - self.excluded)

    def _expired(self) -> InputPreparationTimeout:
        self.status = "timed_out"
        if self.run_deadline is not None and time.time() >= self.run_deadline:
            return InputPreparationTimeout(
                f"Run deadline reached during host input preparation in {self.phase}", "budget_exhausted"
            )
        return InputPreparationTimeout(f"host input preparation exceeded {self.limit:g}s in {self.phase}")

    def _alarm(self, _signum: int, _frame: Any) -> None:
        raise self._expired()

    def start(self) -> None:
        if (
            threading.current_thread() is threading.main_thread()
            and hasattr(signal, "setitimer")
            and signal.getsignal(signal.SIGALRM) == signal.SIG_DFL
            and signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
        ):
            self.old_alarm_handler = signal.getsignal(signal.SIGALRM)
            signal.signal(signal.SIGALRM, self._alarm)
            self.owns_alarm = True
        self.arm()
        self.checkpoint(force=True)

    def has_alarm(self) -> bool:
        return self.owns_alarm and signal.getsignal(signal.SIGALRM) == self._alarm

    def arm(self) -> None:
        if self.has_alarm():
            remaining = self.limit - self.elapsed()
            if self.run_deadline is not None:
                remaining = min(remaining, self.run_deadline - time.time())
            remaining = 0.0 if self.pause_depth else max(0.000001, remaining)
            signal.setitimer(signal.ITIMER_REAL, remaining)

    def close(self) -> None:
        if self.has_alarm():
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, self.old_alarm_handler)
        self.owns_alarm = False

    def save(self) -> None:
        record = {
            "schema_version": 1,
            "step_id": self.step_id,
            "status": self.status,
            "phase": self.phase,
            "timeout_seconds": self.limit,
            "host_seconds": self.elapsed(),
            "excluded_model_seconds": self.excluded
            + (time.monotonic() - self.paused_at if self.paused_at is not None else 0.0),
            "interrupt_mode": "signal" if self.has_alarm() else "checkpoints",
            "phases": self.phases,
            "counters": self.counters,
            "updated_at_epoch": time.time(),
        }
        try:
            atomic_publish_file(self.path, json.dumps(record, sort_keys=True) + "\n", fsync=False)
        except InputPreparationTimeout:
            self.audit_interrupted = True
            raise
        except OSError as exc:
            self.audit_interrupted = True
            self.status = "audit_failed"
            raise InputPreparationError(f"input preparation progress could not be written (errno={exc.errno})") from exc
        self.last_save = time.monotonic()

    def checkpoint(self, *, count: str | None = None, amount: int = 1, force: bool = False) -> None:
        if count is not None:
            self.counters[count] = self.counters.get(count, 0) + amount
        if not self.pause_depth and (
            self.elapsed() >= self.limit or (self.run_deadline is not None and time.time() >= self.run_deadline)
        ):
            self.save()
            raise self._expired()
        if force or time.monotonic() - self.last_save >= 1.0:
            self.save()


@contextmanager
def preparation_phase(name: str):
    progress = _CURRENT.get()
    if progress is None:
        yield
        return
    previous = progress.phase
    progress.phase = name
    started = progress.elapsed()
    progress.checkpoint(force=True)
    try:
        yield
    finally:
        row = progress.phases.setdefault(name, {"calls": 0, "host_seconds": 0.0})
        row["calls"] += 1
        row["host_seconds"] += max(0.0, progress.elapsed() - started)
        if progress.status not in {"timed_out", "audit_failed"}:
            progress.checkpoint(force=True)
            progress.phase = previous


def preparation_step(name: str):
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            with preparation_phase(name):
                return function(*args, **kwargs)

        return wrapped

    return decorate


def preparation_checkpoint(*, count: str | None = None, amount: int = 1) -> None:
    progress = _CURRENT.get()
    if progress is not None:
        progress.checkpoint(count=count, amount=amount)


@contextmanager
def model_work(name: str):
    progress = _CURRENT.get()
    if progress is None:
        yield
        return
    progress.checkpoint()
    previous = progress.phase
    progress.phase = name
    progress.status = "model_running"
    if progress.pause_depth == 0:
        progress.paused_at = time.monotonic()
    progress.pause_depth += 1
    if progress.pause_depth == 1:
        progress.close()
        progress.save()
    try:
        yield
    finally:
        progress.pause_depth -= 1
        if progress.pause_depth == 0 and progress.paused_at is not None:
            progress.excluded += time.monotonic() - progress.paused_at
            progress.paused_at = None
            progress.status = "preparing"
        progress.phase = "settlement" if previous == "initialization" else previous
        progress.save()
        progress.arm()


def prepare_inputs(function):
    """Decorator bounding host preparation time on @step callables."""

    @wraps(function)
    def wrapped(*args, **kwargs):
        ctx = next((a for a in args[:2] if hasattr(a, "ticket_id") and hasattr(a, "blobs")), None)
        if ctx is None:
            return function(*args, **kwargs)
        existing = _CURRENT.get()
        if existing is not None and existing.step_id == ctx.ticket_id:
            return function(*args, **kwargs)
        from .lifecycle import read_run_config_readonly
        from .triad_contracts import run_dir_from_ctx

        root = run_dir_from_ctx(ctx)
        dl = getattr(ctx, "run_deadline", None)
        if dl is None:
            dl = read_run_config_readonly(root).get("deadline_epoch")
        progress = InputPreparation(root, ctx.ticket_id, run_deadline=dl)
        token = _CURRENT.set(progress)
        try:
            progress.start()
            res = function(*args, **kwargs)
            progress.checkpoint()
            progress.status = "finished"
            progress.save()
            return res
        except InputPreparationTimeout:
            if not progress.audit_interrupted:
                try:
                    progress.save()
                except Exception:
                    pass
            raise
        finally:
            try:
                progress.close()
            finally:
                _CURRENT.reset(token)

    return wrapped
