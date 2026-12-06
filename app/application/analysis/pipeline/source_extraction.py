"""Read source bundles into validated items; split a bundle only when its size demands it.

Shared by the reference extraction in evidence_pipeline and the offer claim extraction
in claim_pipeline.
"""

from app.application.analysis.pipeline.document_structure import SourceBundle, split_bundle
from app.application.analysis.processing_issues import note_issue, retryable_failure
from app.application.analysis.prompts.prompt_registry import CITATION_CORRECTION
from app.application.analysis.retrieval import normalized, unique_citations, validate_citations
from app.application.analysis.tasks.structured_tasks import (
    IncompleteTaskError,
    TaskValidationError,
    can_split,
)
from app.domain.evidence_models import (
    AtomicRequirementRecord,
    CitationCorrectionResponse,
    CitationRepairPlan,
    ClaimDraft,
    ReferenceContextResponse,
    ReferenceResponse,
    SourceCitation,
)
from app.infrastructure.budgeting import BudgetExceededError
from app.infrastructure.validation_feedback import combine_errors, invalid_field


def source_evidence(evidence, fragments, primary):
    valid, reasons = [], []
    for citation in evidence:
        try:
            validate_citations([citation], fragments)
        except ValueError as error:
            reasons.extend(entry["reason"] for entry in error.validation_feedback)
        else:
            valid.append(citation)
    if any(
        citation.document_id == f.document_id
        and citation.section_id == f.section_id
        and normalized(citation.quote) in normalized(f.text)
        for citation in valid
        for f in primary
    ):
        return valid, []
    reasons.append("At least one exact citation from primary_fragment_ids is required.")
    return valid, list(dict.fromkeys(reasons))


def validate_source_response(result, fragments, primary=None):
    if isinstance(result, ReferenceContextResponse):
        validate_citations(result.evidence, fragments)
        return
    field = "requirements" if isinstance(result, ReferenceResponse) else "claims"
    items = getattr(result, field)
    drafts, reasons, accepted, id_errors = {}, {}, [], []
    for index, item in enumerate(items):
        if isinstance(item, AtomicRequirementRecord) and (item.id or item.criterion_ids):
            id_errors.append(
                invalid_field(
                    "Die Extraktion darf keine Kriterien- oder Anforderungs-IDs erfinden.",
                    field,
                    index,
                    "id" if item.id else "criterion_ids",
                    rule="no_generated_ids",
                    model_reason="Do not invent criterion or requirement IDs during extraction.",
                )
            )
            continue
        if primary is None:
            validate_citations(item.evidence, fragments)
            continue
        item.evidence, errors = source_evidence(item.evidence, fragments, primary)
        if errors:
            drafts[index] = item.model_dump()
            reasons[index] = errors
        else:
            accepted.append(item)
    if id_errors:
        raise combine_errors(id_errors)
    if drafts:
        setattr(result, field, accepted)
        return CitationRepairPlan(drafts=drafts, reasons=reasons)


async def correct_citations(runner, bundle, result, job):
    plan = runner.project.analysis.jobs[job].citation_repair
    if not plan:
        return
    sources = bundle.sources
    field = "requirements" if isinstance(result, ReferenceResponse) else "claims"
    model = AtomicRequirementRecord if field == "requirements" else ClaimDraft
    repaired = {}
    items = {
        str(i): {
            "id": str(i),
            **{k: draft[k] for k in ("title", "text") if k in draft},
            "reasons": plan.reasons[i],
        }
        for i, draft in plan.drafts.items()
    }

    def anchored(row):
        row.evidence, reasons = source_evidence(row.evidence, sources, bundle.primary)
        return not reasons

    rows, error = await runner.correct_rows(
        "citation_correction",
        CITATION_CORRECTION,
        bundle.payload(),
        "items",
        items,
        CitationCorrectionResponse,
        anchored,
    )
    for row, _ in rows:
        index = int(row.id)
        draft = plan.drafts[index]
        previous = [SourceCitation.model_validate(e) for e in draft["evidence"]]
        repaired[index] = model.model_validate(
            {
                **draft,
                "evidence": unique_citations(previous + row.evidence),
            }
        )
    # A draft whose verified citations lie only in context passages keeps them when the
    # correction found no primary quote: dropping it would lose a requirement that is
    # verbatim in this packet; at worst it duplicates one that deduplication merges.
    for index, draft in plan.drafts.items():
        if index not in repaired and draft["evidence"]:
            repaired[index] = model.model_validate(draft)
    if all(index in repaired for index in plan.drafts):
        error = None
    accepted = getattr(result, field)
    originals = iter(accepted)
    setattr(
        result,
        field,
        [
            repaired[i] if i in repaired else next(originals)
            for i in range(len(accepted) + len(plan.drafts))
            if i not in plan.drafts or i in repaired
        ],
    )
    return error


def as_bundles(sources):
    return [
        source
        if isinstance(source, SourceBundle)
        else SourceBundle(id=source.id, topic=source.label, role="content", primary=[source])
        for source in sources
    ]


async def bundle_source_task(runner, bundle, kind, instruction, response_model, extra_payload=None):
    """Read semantic primary units with their original context. Never truncate."""
    try:
        result, job = await runner.run(
            kind,
            instruction,
            {
                **bundle.payload(),
                **(extra_payload or {}),
                **(
                    {"extraction_scope": "primary_with_context"} if kind in EXTRACTION_KINDS else {}
                ),
            },
            response_model,
            lambda value: validate_source_response(
                value,
                bundle.sources,
                bundle.primary if kind in EXTRACTION_KINDS else None,
            ),
        )
        if kind in EXTRACTION_KINDS:
            error = await correct_citations(runner, bundle, result, job)
            if error:
                # Retain the validated items without certifying full block coverage.
                raise PartialBundleError([([], result, job)], [(bundle, error)])
        return [(bundle.primary, result, job)]
    except (IncompleteTaskError, BudgetExceededError, TaskValidationError) as error:
        if not (can_split(error) or _rejected_extraction(kind, error)):
            raise
        try:
            parts = split_bundle(bundle)
        except BudgetExceededError:
            # Keep the terminal model failure and its durable job identity.
            # A minimum-sized source is not itself proof of an input overflow.
            raise error from None
        children, failures = [], []
        for child in parts:
            runner.check_pause()
            try:
                children.extend(
                    await bundle_source_task(
                        runner, child, kind, instruction, response_model, extra_payload
                    )
                )
            except PartialBundleError as partial:
                children.extend(partial.results)
                failures.extend(partial.failures)
            except (IncompleteTaskError, BudgetExceededError, TaskValidationError) as failure:
                # Extraction parts are independent catalogue sources: one rejected
                # part must not discard its validated siblings. Other task kinds
                # keep their all-or-nothing contract.
                if kind not in EXTRACTION_KINDS or not _item_failure(failure):
                    raise
                runner.allow_retry_on_resume(failure)
                failures.append((child, failure))
        if failures:
            raise PartialBundleError(children, failures)
        return children


EXTRACTION_KINDS = {"reference", "claim_extraction"}
# Malformed JSON or schema is no evidence of packet size and is not split. A complete=false
# answer is the model's own size signal, so a smaller part has a real chance to validate.
_REJECTED_RESPONSES = {"source_validation", "model_incomplete"}


class PartialBundleError(Exception):
    """Some split parts of one source bundle stayed rejected; validated parts remain usable."""

    def __init__(self, results, failures):
        super().__init__("Teile des Quellenpakets wurden nicht gültig verarbeitet.")
        self.results = results
        self.failures = failures


def _rejected_extraction(kind, error):
    return (
        kind in EXTRACTION_KINDS
        and isinstance(error, (TaskValidationError, IncompleteTaskError))
        and getattr(error, "response_failure_reason", None) in _REJECTED_RESPONSES
    )


def _item_failure(error):
    return isinstance(error, BudgetExceededError) or getattr(error, "recoverable_for_item", False)


async def extract_bundle(runner, bundle, kind, instruction, response_model):
    """Return (validated part results, rejected parts) for one extraction bundle."""
    try:
        return await bundle_source_task(runner, bundle, kind, instruction, response_model), []
    except PartialBundleError as partial:
        return partial.results, partial.failures


def note_partial_failures(project, phase, bundle, failures):
    if failures:
        note_issue(
            project,
            phase,
            bundle.id,
            error=next((e for _, e in failures if retryable_failure(e)), failures[0][1]),
            document_id=bundle.primary[0].document_id,
            fragment_ids=[f.id for child, _ in failures for f in child.primary],
        )
