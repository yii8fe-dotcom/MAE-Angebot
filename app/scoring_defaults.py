"""Editable application scoring rules, separate from imported source descriptions."""

from collections.abc import Iterable

from .matrix_models import Criterion

LEGACY_RUBRIC_VERSION = "relative-evidence-v1"
LEGACY_SCORING_RUBRIC = """Use the supplied criterion title, effective explanation and assigned
requirements to identify the relevant properties. Compare all supplied suppliers under the same
project conditions using their validated documentary evidence and comparison findings.

Apply the relative 0-10 scale: the best evidenced comparable solution among suppliers with
scoring_ready=true receives 10. Give equivalent solutions equal scores. Use professional judgment
to justify lower scores through concrete, project-relevant disadvantages; do not mechanically
convert compliance states into points or invent fixed score buckets.

Where evidence is missing, conflicting or insufficient for comparison, leave points=null and
explain the specific gap. A supplier with scoring_ready=false receives points=null. Missing
evidence is not proven noncompliance and does not justify zero points. Do not invent external
supplier experience, acceptance thresholds, properties or weights. Template examples are not
supplier commitments or binding requirements. Keep mandatory compliance separate from relative
scoring; the best comparable solution may still fail a mandatory requirement."""

ADVISORY_RUBRIC_VERSION = "relative-evidence-v2-advisory"
ADVISORY_SCORING_RUBRIC = """Use the criterion title, effective explanation and assigned requirements
to compare all suppliers under the same project conditions using the original offers and
validated findings. Assess known properties even when some details, comparisons or assignments
are missing or unclear. Explain every material gap or contradiction and its effect on the
assessment. Use professional judgment to decide whether the available common evidence supports
a defensible relative score; individual uncertainties do not automatically prohibit scoring.

On the 0-10 scale the best evidenced comparable solution receives 10. Equivalent solutions
receive equal scores. Justify lower scores through actual project-relevant disadvantages;
do not mechanically convert compliance states into points or invent fixed score buckets.

If an individual supplier cannot meaningfully be scored on the available evidence, leave its
points=null, state the concrete reason and continue the others. Never replace missing data by
zero or invent commitments, external supplier experience, thresholds, properties or weights.
Template examples are not binding supplier commitments. Keep mandatory compliance separate
from relative scoring. Mark limitations openly; no proposal implies human confirmation."""

BEST_TEN_RUBRIC_VERSION = "relative-best-ten-v3"
BEST_TEN_SCORING_RUBRIC = """Use the criterion title, effective explanation and assigned requirements
to compare all suppliers under the same project conditions using the original offers, the
validated findings and any internal_information about a supplier. Decide on the available
evidence like an experienced buyer; gaps and open details never stop the assessment.

Score every supplier with a readable offer using whole points from 0 to 10. The best solution
for this criterion always receives 10. Equivalent solutions receive equal points. Lower points
require an actual project-relevant disadvantage compared with the best solution; do not
mechanically convert compliance states into points or invent fixed score buckets. A property
that a supplier does not describe earns no advantage, but silence alone is not proven
noncompliance and never justifies 0. If the evidence shows no relevant difference, all
suppliers receive 10.

Criteria based on the buyer's own experience with a supplier (delivery reliability, LEB/LPB
results, communication, contract situation) use internal_information where supplied and
relevant offer statements otherwise. Missing internal information is never a disadvantage;
if no supplier has relevant information, all receive 10 (neutral for the ranking).
Never invent commitments, thresholds, properties or weights. Template examples are not supplier
commitments. Keep mandatory compliance separate from relative scoring."""

DEFAULT_RUBRIC_VERSION = "relative-best-ten-v4"
DEFAULT_SCORING_RUBRIC = """Compare the offered scope and commitments under the same project
conditions, accounting for options, reservations and operating limits."""

# Unchanged application defaults that may be replaced by the current default.
KNOWN_DEFAULT_RUBRICS = {
    LEGACY_SCORING_RUBRIC: LEGACY_RUBRIC_VERSION,
    ADVISORY_SCORING_RUBRIC: ADVISORY_RUBRIC_VERSION,
    BEST_TEN_SCORING_RUBRIC: BEST_TEN_RUBRIC_VERSION,
    DEFAULT_SCORING_RUBRIC: DEFAULT_RUBRIC_VERSION,
}


def upgrade_default_rubrics(criteria: Iterable[Criterion]) -> list[str]:
    """Upgrade only an unchanged, known application rule during explicit processing."""
    changed = []
    for criterion in criteria:
        version = KNOWN_DEFAULT_RUBRICS.get(criterion.rubric)
        if (
            version is not None
            and version != DEFAULT_RUBRIC_VERSION
            and criterion.rubric_default_version in (None, version)
        ):
            criterion.rubric = DEFAULT_SCORING_RUBRIC
            criterion.rubric_default_version = DEFAULT_RUBRIC_VERSION
            changed.append(criterion.id)
    return changed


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
        criterion.rubric_default_version = KNOWN_DEFAULT_RUBRICS.get(criterion.rubric)
