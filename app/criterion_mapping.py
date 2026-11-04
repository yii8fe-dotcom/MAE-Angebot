"""Complete multi-label classification; batching changes context, never candidate coverage."""

from .budgeting import BudgetExceededError
from .evidence_models import CriteriaMappingResponse, MappingRecord
from .matrix_models import GROUPS
from .prompt_registry import MAP
from .retrieval import fingerprint
from .structured_tasks import IncompleteTaskError, make_prompt
from .validation_feedback import invalid_field


def validate_mapping(response, candidates):
    allowed = {c["id"] for c in candidates}
    ids = [m.criterion_id for m in response.matches]
    if len(ids) != len(set(ids)) or not set(ids) <= allowed:
        raise invalid_field(
            "Die Zuordnung enthält eine doppelte oder nicht übergebene Kriterienkennung.",
            "matches",
            "criterion_id",
            rule="known_unique_ids",
            model_reason="Use only supplied criterion IDs, without duplicates.",
        )
    if not ids and not response.unmapped_reason.strip():
        raise invalid_field(
            "Eine leere Zuordnung benötigt einen nachvollziehbaren Grund.",
            "unmapped_reason",
            rule="nonempty_reason",
            model_reason="An empty mapping requires a specific nonempty unmapped_reason.",
        )


def mapping_payload(atomic, candidates, candidate_fingerprint):
    return {
        "requirement": atomic.model_dump(exclude={"criterion_ids"}),
        "criteria": candidates,
        "candidate_fingerprint": candidate_fingerprint,
    }


def mapping_batches(runner, atomic, candidates, candidate_fingerprint):
    def fits(batch):
        make_prompt(
            "mapping",
            MAP,
            mapping_payload(atomic, batch, candidate_fingerprint),
            CriteriaMappingResponse,
            runner.budget,
        )

    if len({c["id"] for c in candidates}) != len(candidates):
        raise ValueError("Kriterienkennungen müssen eindeutig sein.")
    if not candidates:
        return []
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
            try:
                fits([*current, candidate])
            except BudgetExceededError:
                if not current:
                    raise
                batches.append(current)
                current = [candidate]
                fits(current)
            else:
                current.append(candidate)
        if current:
            batches.append(current)
    assert sorted(c["id"] for b in batches for c in b) == sorted(c["id"] for c in candidates)
    return batches


async def map_atomic(runner, atomic, candidates, profile_id=""):
    catalog_hash = fingerprint([profile_id, candidates])
    records = []

    async def process(batch):
        try:
            response, job_id = await runner.run(
                "mapping",
                MAP,
                mapping_payload(atomic, batch, catalog_hash),
                CriteriaMappingResponse,
                lambda value: validate_mapping(value, batch),
            )
        except IncompleteTaskError as error:
            from .structured_tasks import can_split

            if not can_split(error):
                raise
            if len(batch) <= 1:
                raise
            middle = len(batch) // 2
            await process(batch[:middle])
            await process(batch[middle:])
            return
        for match in response.matches:
            records.append(
                MappingRecord(
                    requirement_id=atomic.id,
                    criterion_id=match.criterion_id,
                    rationale=match.rationale,
                    job_id=job_id,
                    candidate_fingerprint=catalog_hash,
                )
            )
        if not response.matches:
            records.append(
                MappingRecord(
                    requirement_id=atomic.id,
                    rationale=response.unmapped_reason,
                    job_id=job_id,
                    candidate_fingerprint=catalog_hash,
                )
            )

    for batch in mapping_batches(runner, atomic, candidates, catalog_hash):
        await process(batch)
    if not candidates:
        records.append(
            MappingRecord(
                requirement_id=atomic.id,
                rationale="Keine aktiven Kriterien.",
                job_id="",
                candidate_fingerprint=catalog_hash,
            )
        )
    return records
