"""Editable application scoring rules, separate from imported source descriptions."""

from collections.abc import Iterable

from app.domain.matrix_models import Criterion

DEFAULT_RUBRIC_VERSION = "relative-best-ten-v4"
DEFAULT_SCORING_RUBRIC = """Compare the offered scope and commitments under the same project
conditions, accounting for options, reservations and operating limits."""


def fill_missing_rubrics(criteria: Iterable[Criterion]) -> list[str]:
    """Fill only blank rules in an explicitly chosen configuration; preserve custom rules."""
    filled = []
    for criterion in criteria:
        if not criterion.rubric.strip():
            criterion.rubric = DEFAULT_SCORING_RUBRIC
            criterion.rubric_default_version = DEFAULT_RUBRIC_VERSION
            filled.append(criterion.id)
    return filled


def normalize_rubric_provenance(criteria: Iterable[Criterion]) -> None:
    """A changed rule must not keep an application's unchanged-default provenance label."""
    for criterion in criteria:
        criterion.rubric_default_version = (
            DEFAULT_RUBRIC_VERSION if criterion.rubric == DEFAULT_SCORING_RUBRIC else None
        )
