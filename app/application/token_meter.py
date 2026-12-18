"""Hands the usage of every model call to the local ledger.

A meter is created before its Copilot session opens and keeps the comparison it belongs
to, because SDK callbacks may run outside the context of the run. Counting never
disturbs the work: every failure ends here.
"""

import contextvars
import logging
import time
from contextlib import contextmanager
from typing import Any

from app.application.ports import usage_sink
from app.domain.models import now
from app.domain.token_usage import RunStart, UsageArea, is_usage, run_settings, usage_entry

logger = logging.getLogger(__name__)
_scope: contextvars.ContextVar[tuple[str | None, str | None]] = contextvars.ContextVar(
    "usage_scope", default=(None, None)
)
_failure_logged = False


@contextmanager
def usage_scope(project_id: str, run_id: str | None = None):
    """Model calls started inside belong to this comparison."""
    token = _scope.set((project_id, run_id))
    try:
        yield
    finally:
        _scope.reset(token)


@contextmanager
def _undisturbed():
    global _failure_logged
    try:
        yield
    except Exception as error:  # noqa: BLE001 — counting never disturbs the work
        if not _failure_logged:
            _failure_logged = True
            logger.warning(
                "Token-Verbrauch konnte nicht gespeichert werden (%s).", type(error).__name__
            )


@contextmanager
def measured_run(project: Any):
    """Records which models a run used and how long it took, however it ends."""
    run_id, started = project.run.id, time.perf_counter()
    with _undisturbed():
        if sink := usage_sink():
            sink.start_run(RunStart(run_id, project.id, now(), run_settings(project.run)))
    try:
        yield
    finally:
        seconds = time.perf_counter() - started
        # A run that ends without a final status was ended by an error.
        status = project.run.status if project.run.status != "running" else "failed"
        with _undisturbed():
            if sink := usage_sink():
                sink.finish_run(run_id, now(), status, seconds)


class UsageMeter:
    """Takes every SDK event of one session and records the usage events."""

    def __init__(self, area: UsageArea, kind: str | None = None):
        self._area = area
        self._project_id, self._run_id = _scope.get()
        self.begin(kind)

    def begin(self, kind: str | None) -> None:
        """The next request of the session starts now."""
        self._kind, self._since = kind, time.perf_counter()

    def __call__(self, event: Any) -> None:
        with _undisturbed():
            if not is_usage(event) or not (sink := usage_sink()):
                return
            # Several model calls can answer one request; each counts from the previous one.
            before, self._since = self._since, time.perf_counter()
            duration = round((self._since - before) * 1000)
            sink.add(
                usage_entry(event, self._area, self._project_id, self._run_id, self._kind, duration)
            )


def usage_meter(area: UsageArea, kind: str | None = None) -> UsageMeter:
    """Created right before the session opens, so the measured time includes opening it."""
    return UsageMeter(area, kind)
