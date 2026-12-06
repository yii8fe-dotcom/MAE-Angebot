"""Join model judgments using their originals, never a hardcoded semantic vote."""

from app.application.analysis.pipeline.pipeline_common import validate_packet
from app.application.analysis.prompts.prompt_registry import RESOLVE, RESOLVE_PARTS
from app.application.analysis.retrieval import citation_texts, fragment_payloads, validate_citations
from app.domain.evidence_models import ComparisonResolution, ConditionResult, ResolutionBatch
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.validation_feedback import invalid_field, prefix_feedback


def validate_comparison_row(row, fragments):
    if not row.complete:
        raise invalid_field(
            "Evaluate the whole requirement before setting complete=true.",
            "complete",
            rule="complete_required",
        )
    if row.status is None:
        if not row.requirement_issue.strip():
            raise invalid_field(
                "Explain the missing target meaning in requirement_issue, "
                "or use a comparison status.",
                "requirement_issue",
            )
        if row.evidence:
            # Even an unclear requirement cannot carry fabricated citations.
            validate_citations(row.evidence, fragments)
    else:
        validate_packet(row, fragments)


def validate_resolution(response, payload, fragments):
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
            [c.concern_id for c in getattr(response, "concern_resolutions", [])],
            [c["concern_id"] for c in payload.get("concerns", [])],
        ),
    ):
        if len(actual) != len(set(actual)) or set(actual) != set(expected):
            raise invalid_field(
                "Jede übergebene Kennung muss genau einmal bearbeitet werden.",
                field,
                rule="exact_partition",
            )
    if "concerns" not in payload:
        validate_comparison_row(response, fragments)
        return
    validate_packet(response, fragments)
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
        "source_fragments": fragment_payloads(fragments),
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


def part_resolution_input(requirement, supplier_id, parts, partition):
    packets, originals = [], {}
    for part in parts:
        row = partition.rows[part.label][requirement["id"]].row
        packets.append(
            {"packet_id": part.label, **row.model_dump(exclude={"complete", "requirement_id"})}
        )
        for citation in row.evidence:
            for f in part.fragments:
                if (f.document_id, f.section_id) == (
                    citation.document_id,
                    citation.section_id,
                ) and any(citation.quote in text for text in citation_texts(f)):
                    key = (f.document_id, f.section_id, f.start, f.end)
                    originals[key] = f, part.originals[key]
    return {"supplier_id": supplier_id, "requirement": requirement, "packets": packets}, originals


async def resolve_parts(runner, inputs, identities):
    payloads = {key: data for key, (data, _) in inputs.items()}
    originals = {key: f for _, sources in inputs.values() for key, f in sources.items()}

    def validate(batch):
        ids = [r.requirement_id for r in batch.results]
        if len(ids) != len(inputs) or set(ids) != inputs.keys():
            raise invalid_field("Jede angeforderte Kennung muss genau einmal vorliegen.", "results")
        for index, row in enumerate(batch.results):
            try:
                validate_resolution(
                    row,
                    payloads[row.requirement_id],
                    [f for f, _ in inputs[row.requirement_id][1].values()],
                )
            except ValueError as error:
                prefix_feedback(error, "results", index)
                raise

    response, job_id = await runner.run(
        "comparison_part_resolution",
        RESOLVE_PARTS,
        {
            "requirements": list(payloads.values()),
            "source_fragments": [source for _, source in originals.values()],
        },
        ResolutionBatch,
        validate,
        reuse_scope=fingerprint(identities),
    )
    return response.results, runner.project.analysis.jobs[job_id]
