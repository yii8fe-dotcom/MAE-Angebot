"""Source-covered condition plans and deterministic AND reduction."""

from .evidence_models import ConditionResult, ConditionSpec
from .retrieval import unique_citations
from .validation_feedback import invalid_field


def validate_plan(response, text):
    if any(not s.strip() for s in response.segments) or "".join(response.segments) != text:
        raise invalid_field(
            "Teilbedingungen müssen den vollständigen Anforderungstext lückenlos bewahren.",
            "segments",
            rule="lossless_text_partition",
        )


async def plan_conditions(project, runner):
    from .evidence_pipeline import _check_pause

    plans = {}
    for requirement in project.requirements:
        if _check_pause(project, runner.store):
            return False
        # Extraction already decides the semantic unit. Retain the complete unit
        # in the legacy condition representation without another decomposition call.
        plans[requirement.id] = [
            ConditionSpec(
                id=f"{requirement.id}:c1", text=requirement.text, start=0, end=len(requirement.text)
            )
        ]
    runner.assert_current()
    project.analysis.condition_plans = plans
    runner.save()
    return True


def reduce_condition(packets):
    statuses = {p.status for p in packets}
    if "contradictory" in statuses or {"fulfilled", "not_fulfilled"} <= statuses:
        return "contradictory"
    if "not_fulfilled" in statuses:
        return "not_fulfilled"
    # A partial statement can contain an unresolved scope or option. A positive
    # statement elsewhere cannot deterministically resolve that qualification.
    if "partial" in statuses:
        return "partial"
    if "fulfilled" in statuses:
        return "fulfilled"
    return "not_evidenced"


def aggregate_conditions(packets):
    if not packets or any(not p.complete for p in packets):
        raise ValueError("Teilbedingungen benötigen vollständige Quellenprüfungen.")
    expected = [c.condition_id for c in packets[0].condition_results]
    if not expected or len(expected) != len(set(expected)):
        raise ValueError("Eindeutige Teilbedingungen fehlen.")
    results = []
    for packet in packets:
        if (
            packet.requirement_id != packets[0].requirement_id
            or {c.condition_id for c in packet.condition_results} != set(expected)
            or len(packet.condition_results) != len(expected)
        ):
            raise ValueError("Die Quellenprüfungen enthalten unterschiedliche Teilbedingungen.")
        if any(not c.complete for c in packet.condition_results):
            raise ValueError("Eine Teilbedingung wurde nicht vollständig geprüft.")
    for identifier in expected:
        parts = [c for p in packets for c in p.condition_results if c.condition_id == identifier]
        status = reduce_condition(parts)
        clarification = "\n".join(dict.fromkeys(p.clarification for p in parts if p.clarification))
        if status == "contradictory":
            clarification += (
                "\nGeltung gegensätzlicher Belege dieser Teilbedingung fachlich klären."
            )
        results.append(
            ConditionResult(
                complete=True,
                condition_id=identifier,
                status=status,
                rationale="\n\n".join(dict.fromkeys(p.rationale for p in parts)),
                evidence=unique_citations([e for p in parts for e in p.evidence]),
                clarification=clarification.strip(),
            )
        )
    statuses = {c.status for c in results}
    status = (
        "contradictory"
        if "contradictory" in statuses
        else "not_fulfilled"
        if "not_fulfilled" in statuses
        else "fulfilled"
        if statuses == {"fulfilled"}
        else "partial"
        if statuses & {"fulfilled", "partial"}
        else "not_evidenced"
    )
    return {
        "status": status,
        "rationale": "Vollständige Prüfung der ausgewählten Quellenpakete je notwendiger Teilbedingung.\n\n"
        + "\n\n".join(f"{c.condition_id}: {c.rationale}" for c in results),
        "evidence": [
            e.model_dump() for e in unique_citations([e for c in results for e in c.evidence])
        ],
        "clarification": "\n".join(
            dict.fromkeys(c.clarification for c in results if c.clarification)
        ),
        "condition_results": [c.model_dump() for c in results],
    }
