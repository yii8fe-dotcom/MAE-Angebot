"""Complete multi-label classification; batching changes context, never candidate coverage."""

from .budgeting import BudgetExceededError
from .evidence_models import BatchMappingResponse, CriteriaMappingResponse, MappingRecord
from .matrix_models import GROUPS
from .prompt_registry import MAP, MAP_BATCH
from .retrieval import fingerprint
from .structured_tasks import IncompleteTaskError, TaskValidationError, make_prompt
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


# Requirements per mapping call. One call per requirement made a 400-entry catalogue
# cost 400 calls; the criteria list is short and identical for every requirement.
MAPPING_BATCH_SIZE = 25


def validate_batch_mapping(response, atomics, candidates):
    expected = [a.id for a in atomics]
    returned = [r.requirement_id for r in response.requirements]
    if sorted(returned) != sorted(expected):
        raise invalid_field(
            "Jede übergebene Anforderung braucht genau einen Zuordnungseintrag.",
            "requirements",
            "requirement_id",
            rule="exact_partition",
            model_reason="Return exactly one entry for every supplied requirement_id.",
        )
    for index, entry in enumerate(response.requirements):
        try:
            validate_mapping(entry, candidates)
        except ValueError as error:
            for item in getattr(error, "validation_feedback", []):
                item["field"] = ["requirements", index, *item["field"]]
            raise


def batch_payload(atomics, candidates, candidate_fingerprint):
    return {
        "requirements": [a.model_dump(exclude={"criterion_ids"}) for a in atomics],
        "criteria": candidates,
        "candidate_fingerprint": candidate_fingerprint,
    }


def _records(requirement_id, response, job_id, catalog_hash):
    records = [
        MappingRecord(
            requirement_id=requirement_id,
            criterion_id=match.criterion_id,
            rationale=match.rationale,
            job_id=job_id,
            candidate_fingerprint=catalog_hash,
        )
        for match in response.matches
    ]
    if not records:
        records.append(
            MappingRecord(
                requirement_id=requirement_id,
                rationale=response.unmapped_reason,
                job_id=job_id,
                candidate_fingerprint=catalog_hash,
            )
        )
    return records


async def map_batch(runner, atomics, candidates, profile_id=""):
    """Records for several requirements from as few calls as the budget allows.

    A batch that does not fit is halved; a single requirement that does not fit with
    all criteria falls back to map_atomic, which splits the criteria instead. A batch
    whose answer stays invalid after its correction is halved too, so one bad answer
    never leaves a whole batch unmapped; at one requirement this is the former
    per-requirement mapping.
    """
    catalog_hash = fingerprint([profile_id, candidates])
    if not candidates:
        return {
            a.id: [
                MappingRecord(
                    requirement_id=a.id,
                    rationale="Keine aktiven Kriterien.",
                    job_id="",
                    candidate_fingerprint=catalog_hash,
                )
            ]
            for a in atomics
        }
    if len(atomics) == 1:
        return {atomics[0].id: await map_atomic(runner, atomics[0], candidates, profile_id)}
    try:
        response, job_id = await runner.run(
            "mapping_batch",
            MAP_BATCH,
            batch_payload(atomics, candidates, catalog_hash),
            BatchMappingResponse,
            lambda value: validate_batch_mapping(value, atomics, candidates),
        )
    except (BudgetExceededError, IncompleteTaskError, TaskValidationError) as error:
        from .structured_tasks import can_split

        rejected = isinstance(error, TaskValidationError) and error.recoverable_for_item
        if not (rejected or can_split(error)):
            raise
        middle = len(atomics) // 2
        return {
            **await map_batch(runner, atomics[:middle], candidates, profile_id),
            **await map_batch(runner, atomics[middle:], candidates, profile_id),
        }
    return {
        entry.requirement_id: _records(entry.requirement_id, entry, job_id, catalog_hash)
        for entry in response.requirements
    }
