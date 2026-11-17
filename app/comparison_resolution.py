"""Join model judgments using their originals, never a hardcoded semantic vote."""

from .evidence_models import ComparisonResolution, ConditionResult
from .model_view import compact_fragment
from .prompt_registry import RESOLVE
from .retrieval import fingerprint, validate_citations
from .validation_feedback import invalid_field, prefix_feedback


def validate_resolution(response, payload, fragments):
    from .evidence_pipeline import _validate_packet

    for field, expected in (
        ("requirement_id", payload["requirement"]["id"]),
        ("supplier_id", payload["supplier_id"]),
    ):
        if getattr(response, field) != expected:
            raise invalid_field(
                "Die ID muss dem angeforderten Vergleich entsprechen.", field, rule="requested_id"
            )
    for field, actual, expected in (
        (
            "addressed_packet_ids",
            response.addressed_packet_ids,
            [p["packet_id"] for p in payload["packets"]],
        ),
        (
            "concern_resolutions",
            [c.concern_id for c in response.concern_resolutions],
            [c["concern_id"] for c in payload["concerns"]],
        ),
    ):
        if len(actual) != len(set(actual)) or set(actual) != set(expected):
            raise invalid_field(
                "Jede übergebene Kennung muss genau einmal bearbeitet werden.",
                field,
                rule="exact_partition",
            )
    _validate_packet(response, fragments)
    for index, concern in enumerate(response.concern_resolutions):
        try:
            validate_citations(concern.evidence, fragments)
        except ValueError as error:
            prefix_feedback(error, "concern_resolutions", index)
            raise
        if concern.resolved and not concern.evidence:
            raise invalid_field(
                "Eine Auflösung benötigt Originalbelege.",
                "concern_resolutions",
                index,
                "evidence",
                rule="resolution_evidence_required",
            )
    if (
        any(not c.resolved for c in response.concern_resolutions)
        and not response.clarification.strip()
    ):
        raise invalid_field(
            "Ungeklärte Gegenbelege müssen als Klärpunkt kenntlich bleiben.",
            "clarification",
            rule="unresolved_concern",
            model_reason="Explicitly explain unresolved concerns in clarification; assess their relevance to the overall judgment.",
        )


async def resolve_comparison(runner, request, supplier_id, packets, packet_ids, fragments, safety):
    concerns = [
        {"concern_id": "concern-" + fingerprint([i, c.model_dump()])[:24], **c.model_dump()}
        for i, c in enumerate(safety.concerns if safety else [])
    ]
    if safety and safety.uncertainty:
        concerns.append(
            {"concern_id": "scan-uncertainty", "rationale": safety.uncertainty, "evidence": []}
        )
    if len(packets) == 1 and len(packets[0].condition_results) == 1 and not concerns:
        judgment = packets[0].condition_results[0]
        return {
            **judgment.model_dump(exclude={"complete", "condition_id"}),
            "condition_results": [judgment.model_dump()],
        }, None
    payload = {
        "requirement": request,
        "supplier_id": supplier_id,
        "packets": [
            {"packet_id": i, **p.model_dump()} for i, p in zip(packet_ids, packets, strict=True)
        ],
        "concerns": concerns,
        "source_fragments": [compact_fragment(f) for f in fragments],
    }
    response, job = await runner.run(
        "comparison_resolution",
        RESOLVE,
        payload,
        ComparisonResolution,
        lambda value: validate_resolution(value, payload, fragments),
    )
    value = response.model_dump(include={"status", "rationale", "evidence", "clarification"})
    # Keep the historical representation readable while storing the model's whole-unit judgment.
    value["condition_results"] = [
        ConditionResult(
            complete=True, condition_id=request["condition_specs"][0]["id"], **value
        ).model_dump()
    ]
    return value, job
