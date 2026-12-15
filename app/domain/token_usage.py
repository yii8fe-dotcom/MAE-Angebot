"""Token usage as Copilot reports it after each model call."""

import math
from dataclasses import dataclass
from typing import Any, Literal

from app.domain.models import now

UsageArea = Literal["reading", "analysis", "chat", "connection_test"]


@dataclass(frozen=True)
class UsageEntry:
    """One model call. None means that Copilot did not report the number.

    Cached tokens are part of the input and reasoning tokens part of the output.
    """

    at: str
    project_id: str | None
    run_id: str | None
    area: UsageArea
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    reasoning_tokens: int | None
    nano_credits: float | None


def _amount(value: Any) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return value


def _tokens(data: Any, name: str) -> int | None:
    value = _amount(getattr(data, name, None))
    return None if value is None else int(value)


def usage_entry(
    event: Any, area: UsageArea, project_id: str | None, run_id: str | None
) -> UsageEntry | None:
    """The usage in one SDK event, or None for every other kind of event."""
    kind = getattr(event, "type", None)
    if getattr(kind, "value", kind) != "assistant.usage":
        return None
    data = getattr(event, "data", None)
    model = getattr(data, "model", None)
    return UsageEntry(
        at=now(),
        project_id=project_id,
        run_id=run_id,
        area=area,
        model=model if isinstance(model, str) else None,
        input_tokens=_tokens(data, "input_tokens"),
        output_tokens=_tokens(data, "output_tokens"),
        cache_read_tokens=_tokens(data, "cache_read_tokens"),
        cache_write_tokens=_tokens(data, "cache_write_tokens"),
        reasoning_tokens=_tokens(data, "reasoning_tokens"),
        nano_credits=_amount(getattr(getattr(data, "copilot_usage", None), "total_nano_aiu", None)),
    )
