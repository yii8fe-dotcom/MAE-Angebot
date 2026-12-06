"""Independent inspection of remaining originals after a positive targeted finding."""

from collections import Counter

from app.application.analysis.pipeline.pipeline_common import record_coverage
from app.application.analysis.prompts.prompt_registry import GUARD
from app.application.analysis.retrieval import fragment_payloads, partition_text, validate_citations
from app.application.analysis.tasks.structured_tasks import IncompleteTaskError, can_split
from app.domain.evidence_models import SafetyResponse
from app.infrastructure.budgeting import BudgetExceededError
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.validation_feedback import invalid_field, prefix_feedback


def validate_safety(response, fragments):
    ids = response.reviewed_fragment_ids
    expected = [f.id for f in fragments]
    if len(ids) != len(set(ids)) or set(ids) != set(expected):
        error = invalid_field(
            "reviewed_fragment_ids muss jede ID aus source_fragments genau einmal enthalten. "
            "requirement.reference_context erklärt das Soll und ist kein zusätzlicher Prüfumfang.",
            "reviewed_fragment_ids",
            rule="exact_partition",
        )
        error.validation_feedback[0]["constraints"] = {
            "id_source": "source_fragments[*].id",
            "expected_ids": expected,
            "missing_ids": sorted(set(expected) - set(ids)),
            "unexpected_ids": sorted(set(ids) - set(expected)),
            "duplicate_ids": sorted(key for key, count in Counter(ids).items() if count > 1),
        }
        raise error
    for index, concern in enumerate(response.concerns):
        scope = [f for f in fragments if f.id == concern.fragment_id]
        if not scope:
            raise invalid_field(
                "Der Gegenbelegscan nennt eine fremde Quellenkennung.",
                "concerns",
                index,
                "fragment_id",
                rule="known_id",
            )
        try:
            validate_citations(concern.evidence, scope)
        except ValueError as error:
            prefix_feedback(error, "concerns", index)
            raise


async def scan_remaining(runner, requirement, supplier_id, fragments):
    if not fragments:
        return SafetyResponse(complete=True, reviewed_fragment_ids=[], concerns=[])
    try:
        response, job = await runner.run(
            "positive_safety",
            GUARD,
            {
                "requirement": requirement,
                "supplier_id": supplier_id,
                "source_fragments": fragment_payloads(fragments),
                "review_scope_fragment_ids": [f.id for f in fragments],
            },
            SafetyResponse,
            lambda r: validate_safety(r, fragments),
        )
    except (IncompleteTaskError, BudgetExceededError) as error:
        if not can_split(error):
            raise
        if len(fragments) > 1:
            middle = len(fragments) // 2
            left = await scan_remaining(runner, requirement, supplier_id, fragments[:middle])
            right = await scan_remaining(runner, requirement, supplier_id, fragments[middle:])
            return SafetyResponse(
                complete=True,
                reviewed_fragment_ids=left.reviewed_fragment_ids + right.reviewed_fragment_ids,
                concerns=left.concerns + right.concerns,
                uncertainty="\n".join(filter(None, [left.uncertainty, right.uncertainty])),
            )
        fragment = fragments[0]
        if len(fragment.text.encode()) <= 256:
            # No clean safety certificate: coordinator must compare the original bundle.
            return SafetyResponse(
                complete=True,
                reviewed_fragment_ids=[],
                concerns=[],
                uncertainty="Der unabhängige Gegenbelegscan konnte nicht vollständig bestätigt werden.",
            )
        children = [
            fragment.model_copy(
                update={
                    "id": "guard-" + fingerprint([fragment.id, start, end])[:24],
                    "text": text,
                    "start": fragment.start + start,
                    "end": fragment.start + end,
                }
            )
            for start, end, text in partition_text(fragment.text, len(fragment.text.encode()) // 2)
        ]
        return await scan_remaining(runner, requirement, supplier_id, children)
    for fragment in fragments:
        record_coverage(
            runner.project, runner.store, fragment, "safety", job, requirement["id"], supplier_id
        )
    return response


def high_risk(project, requirement):
    return (
        requirement.priority.casefold() in {"muss", "must", "mandatory"}
        or requirement.id.startswith("mandatory:")
        or bool(
            project.matrix
            and any(
                c.active
                and c.must
                and (c.id in requirement.criterion_ids or requirement.id in c.requirement_ids)
                for c in project.matrix.criteria
            )
        )
    )
