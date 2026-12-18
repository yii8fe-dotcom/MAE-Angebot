"""Token usage as Copilot reports it after each model call."""

import math
from dataclasses import dataclass
from typing import Any, Literal

from app.domain.model_policy import role_choice, session_options
from app.domain.models import now

UsageArea = Literal["reading", "analysis", "chat", "connection_test"]

# The part of the work each kind of model call belongs to, in the order of a run.
STEP_KINDS = {
    "reading": ("vision", "word_image"),
    "structuring": ("document_structuring", "document_structure_boundary"),
    "extraction": ("reference", "citation_correction"),
    "deduplication": ("requirement_deduplication",),
    "mapping": ("mapping", "mapping_correction"),
    "comparison": (
        "comparison",
        "comparison_batch",
        "comparison_batch_correction",
        "comparison_part",
        "comparison_part_correction",
        "comparison_part_resolution",
        "comparison_resolution",
        "offer_part_plan",
        "offer_element_subdivision",
        "claim_extraction",
        "claim_routing",
        "reference_context",
        "positive_safety",
    ),
    "evidence": ("criterion_evidence", "criterion_part_evidence"),
    "scoring": ("criterion_scoring",),
    "weight_advice": ("weight_advice",),
}
_STEP_OF_KIND = {kind: step for step, kinds in STEP_KINDS.items() for kind in kinds}


def usage_step(area: str, kind: str | None) -> str:
    """The step of a call; calls without a known kind stay with their area."""
    return _STEP_OF_KIND.get(kind or "", area)


@dataclass(frozen=True)
class UsageEntry:
    """One model call. None means that Copilot did not report the number.

    Cached tokens are part of the input and reasoning tokens part of the output.
    """

    at: str
    project_id: str | None
    run_id: str | None
    area: UsageArea
    kind: str | None
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    reasoning_tokens: int | None
    nano_credits: float | None
    # Measured by MAE: from sending the request until its usage arrived.
    duration_ms: int | None


@dataclass(frozen=True)
class RunStart:
    """One analysis run; the settings hold model names and options, no contents."""

    run_id: str
    project_id: str
    started_at: str
    settings: dict


def run_settings(run: Any) -> dict:
    """The models chosen for a run. Roles without an own model name the evaluation model."""

    def choice(model, options):
        return {"model": model, **options}

    reader = run.reader_model or run.model
    return {
        "evaluation": choice(run.model, session_options(run)),
        "reading": choice(reader, session_options(run, reader=True)),
        "mapping": choice(*role_choice(run, "mapping")),
        "scoring": choice(*role_choice(run, "scoring")),
        "text_concurrency": run.text_concurrency,
    }


def _amount(value: Any) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return value


def _tokens(data: Any, name: str) -> int | None:
    value = _amount(getattr(data, name, None))
    return None if value is None else int(value)


def is_usage(event: Any) -> bool:
    name = getattr(event, "type", None)
    return getattr(name, "value", name) == "assistant.usage"


def usage_entry(
    event: Any,
    area: UsageArea,
    project_id: str | None,
    run_id: str | None,
    kind: str | None = None,
    duration_ms: int | None = None,
) -> UsageEntry:
    """The numbers of one usage event."""
    data = getattr(event, "data", None)
    model = getattr(data, "model", None)
    return UsageEntry(
        at=now(),
        project_id=project_id,
        run_id=run_id,
        area=area,
        kind=kind,
        model=model if isinstance(model, str) else None,
        input_tokens=_tokens(data, "input_tokens"),
        output_tokens=_tokens(data, "output_tokens"),
        cache_read_tokens=_tokens(data, "cache_read_tokens"),
        cache_write_tokens=_tokens(data, "cache_write_tokens"),
        reasoning_tokens=_tokens(data, "reasoning_tokens"),
        nano_credits=_amount(getattr(getattr(data, "copilot_usage", None), "total_nano_aiu", None)),
        duration_ms=duration_ms,
    )
