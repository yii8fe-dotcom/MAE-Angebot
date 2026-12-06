"""Complete multi-label classification; batching changes context, never candidate coverage."""

from itertools import batched

from app.application.analysis.prompts.prompt_registry import MAP, MAP_CORRECTION
from app.application.analysis.tasks.structured_tasks import make_prompt
from app.application.analysis.tasks.task_failures import ProviderTaskError, can_split
from app.domain.evidence_models import CriteriaMappingResponse, MappingRecord
from app.domain.matrix_models import GROUPS
from app.domain.processing_issues import note_issue
from app.infrastructure.budgeting import BudgetExceededError
from app.infrastructure.fingerprint import fingerprint

# Requirements per call; the budget may still force smaller packets.
MAPPING_PACKET_SIZE = 15


def valid_mapping(row, allowed):
    ids = [match.criterion_id for match in row.matches]
    return (
        len(ids) == len(set(ids))
        and set(ids) <= allowed
        and bool(ids) != bool(row.unmapped_reason.strip())
    )


def mapping_batches(runner, requirements, candidates):
    def fits(batch):
        make_prompt(
            "mapping",
            MAP,
            {"criteria": batch, "requirements": requirements},
            CriteriaMappingResponse,
            runner.budget,
        )

    try:
        fits(candidates)
        return [candidates]
    except BudgetExceededError:
        pass
    batches = []
    # Four domain groups, followed by generic catalogue entries. Every ID exactly once.
    groups = [
        *GROUPS,
        *dict.fromkeys(
            c.get("group_id", "") for c in candidates if c.get("group_id", "") not in GROUPS
        ),
    ]
    for group in groups:
        current = []
        for candidate in (c for c in candidates if c.get("group_id", "") == group):
            if current:
                try:
                    fits([*current, candidate])
                except BudgetExceededError:
                    batches.append(current)
                    current = []
            current.append(candidate)
        if current:
            batches.append(current)
    return batches


def _smaller_packets(runner, items, criteria, error):
    if isinstance(error, BudgetExceededError) and len(criteria) > 1:
        # Keep the catalogue whole when shortening the requirement packet can suffice.
        shortest = min(items, key=lambda item: sum(map(len, item.values())))
        batches = mapping_batches(runner, [shortest], criteria)
        if len(batches) > 1:
            return [(items, batch) for batch in batches]
    if len(items) > 1:
        middle = len(items) // 2
        return [(items[:middle], criteria), (items[middle:], criteria)]
    if len(criteria) > 1:
        middle = len(criteria) // 2
        return [(items, criteria[:middle]), (items, criteria[middle:])]
    return []


async def map_requirements(runner, requirements, candidates, profile_id=""):
    """Classify in catalogue order, preserving the job for every accepted decision."""
    if len({c["id"] for c in candidates}) != len(candidates):
        raise ValueError("Kriterienkennungen müssen eindeutig sein.")
    catalog_hash = fingerprint([profile_id, candidates])
    fields = {"id", "title", "text", "conditions", "priority", "comparison_uncertainty"}
    phase = "criterion_mapping"

    async def classify(packet):
        records, failures = [], {}

        def record(identifier, criterion, rationale, job):
            records.append(
                MappingRecord(
                    requirement_id=identifier,
                    criterion_id=criterion,
                    rationale=rationale,
                    job_id=job,
                    candidate_fingerprint=catalog_hash,
                )
            )

        async def process(items, criteria):
            allowed = {c["id"] for c in criteria}
            expected = {item["id"]: item for item in items}

            def valid(row):
                return valid_mapping(row, allowed)

            try:
                response, job = await runner.run(
                    "mapping",
                    MAP,
                    {"criteria": criteria, "requirements": items},
                    CriteriaMappingResponse,
                    lambda value: value.retain(expected, valid),
                )
            except ValueError as error:
                if not (
                    isinstance(error, BudgetExceededError)
                    or getattr(error, "recoverable_for_item", False)
                ):
                    raise
                parts = _smaller_packets(runner, items, criteria, error) if can_split(error) else []
                if parts:
                    for subset, batch in parts:
                        await process(subset, batch)
                else:
                    runner.allow_retry_on_resume(error)
                    failures.update(dict.fromkeys(expected, error))
                return

            rows = [(row, job) for row in response.rows]
            missing = expected.keys() - {row.id for row in response.rows}
            if missing:
                pending = {k: v for k, v in expected.items() if k in missing}
                repaired, error = await runner.correct_rows(
                    "mapping_correction",
                    MAP_CORRECTION,
                    {"criteria": criteria},
                    "requirements",
                    pending,
                    CriteriaMappingResponse,
                    valid,
                )
                rows.extend(repaired)
                if error:
                    failures.update(dict.fromkeys(missing - {row.id for row, _ in repaired}, error))
            for row, job_id in rows:
                if row.matches:
                    for match in row.matches:
                        record(row.id, match.criterion_id, match.rationale, job_id)
                else:
                    record(row.id, None, row.unmapped_reason, job_id)

        if candidates:
            await process([a.model_dump(include=fields) for a in packet], candidates)
            if not records and len(set(failures.values())) == 1:
                error = next(iter(failures.values()))
                if isinstance(error, ProviderTaskError):
                    raise error  # Preserve the pool's provider outage circuit breaker.
        else:
            for a in packet:
                record(a.id, None, "Keine aktiven Kriterien.", "")
        return records, failures

    completed = await runner.collect(
        batched(requirements, MAPPING_PACKET_SIZE),
        classify,
        phase=phase,
        members=lambda packet: packet,
        key=lambda a: a.id,
        target=lambda a: {"requirement_id": a.id},
    )
    records = []
    valid_ids = set()
    for packet, (mapped, failures) in completed:
        records.extend(mapped)
        valid_ids.update(a.id for a in packet if a.id not in failures)
        for identifier, error in failures.items():
            note_issue(
                runner.project,
                phase,
                identifier,
                error=error,
                requirement_id=identifier,
                reason="Das vollständige Arbeitspaket passt nicht ins Eingabebudget."
                if isinstance(error, BudgetExceededError)
                else None,
            )
    position = {a.id: i for i, a in enumerate(requirements)}
    records.sort(key=lambda r: position[r.requirement_id])
    runner.save()
    return records, valid_ids
