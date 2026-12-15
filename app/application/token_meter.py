"""Hands the usage of every model call to the local ledger.

A meter is created before its Copilot session opens and keeps the comparison it belongs
to, because SDK callbacks may run outside the context of the run. Counting never
disturbs the work: every failure ends here.
"""

import contextvars
import logging
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

from app.application.ports import usage_sink
from app.domain.token_usage import UsageArea, usage_entry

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


def usage_meter(area: UsageArea) -> Callable[[Any], None]:
    """Takes every SDK event of one session and records the usage events."""
    project_id, run_id = _scope.get()

    def observe(event: Any) -> None:
        global _failure_logged
        try:
            sink = usage_sink()
            entry = usage_entry(event, area, project_id, run_id) if sink else None
            if entry is not None:
                sink.add(entry)
        except Exception as error:  # noqa: BLE001 — counting never disturbs the work
            if not _failure_logged:
                _failure_logged = True
                logger.warning(
                    "Token-Verbrauch konnte nicht gespeichert werden (%s).", type(error).__name__
                )

    return observe
