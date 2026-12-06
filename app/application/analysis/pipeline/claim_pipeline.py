"""Requirement-independent claim extraction and lossless claim-to-requirement routing."""

from app.application.analysis.pipeline.pipeline_common import (
    check_pause,
    record_coverage,
    requirement_facts,
)
from app.application.analysis.pipeline.source_extraction import (
    as_bundles,
    extract_bundle,
    note_partial_failures,
)
from app.application.analysis.prompts.prompt_registry import CLAIMS, ROUTE
from app.application.analysis.retrieval import normalized
from app.application.analysis.tasks.structured_tasks import make_prompt
from app.application.analysis.tasks.task_failures import IncompleteTaskError, can_split
from app.domain.evidence_models import (
    ClaimExtractionResponse,
    ClaimRouteRecord,
    ClaimRoutingResponse,
    OfferClaim,
)
from app.infrastructure.budgeting import BudgetExceededError
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.validation_feedback import invalid_field


def claim_payload(claim):
    return {key: getattr(claim, key) for key in ("id", "text", "limitation", "claim_kind", "scope")}


def validate_routes(response, claims, requirements):
    ids = [r.claim_id for r in response.routes]
    if len(ids) != len(set(ids)) or set(ids) != {c["id"] for c in claims}:
        raise invalid_field(
            "Jede übergebene Aussage muss genau einmal zugeordnet werden.",
            "routes",
            "claim_id",
            rule="exact_partition",
        )
    allowed = {r["id"] for r in requirements}
    for index, route in enumerate(response.routes):
        if (
            len(route.requirement_ids) != len(set(route.requirement_ids))
            or not set(route.requirement_ids) <= allowed
        ):
            raise invalid_field(
                "Aussagenzuordnung verweist auf eine fremde oder doppelte Anforderung.",
                "routes",
                index,
                "requirement_ids",
                rule="known_unique_ids",
            )


async def extract_claims(project, runner, fragments):
    claims, uncertain = {}, set()
    project.analysis.coverage = {
        k: v for k, v in project.analysis.coverage.items() if v.phase != "offer"
    }

    bundles = as_bundles(fragments)

    async def extract(bundle):
        return await extract_bundle(
            runner,
            bundle,
            "claim_extraction",
            CLAIMS,
            ClaimExtractionResponse,
        )

    extracted = await runner.collect(
        bundles,
        extract,
        phase="offer_claim_extraction",
        key=lambda b: b.id,
        target=lambda b: {
            "document_id": b.primary[0].document_id,
            "fragment_ids": [f.id for f in b.primary],
        },
    )
    valid_ids = {b.id for b, _ in extracted}
    uncertain.update(f.id for b in bundles if b.id not in valid_ids for f in b.sources)
    runner.assert_current()
    for bundle, (results, failures) in extracted:
        # Rejected parts stay visible: their originals are compared as uncertain sources.
        note_partial_failures(project, "offer_claim_extraction", bundle, failures)
        uncertain.update(f.id for child, _ in failures for f in child.sources)
        for actual, response, job in results:
            for fragment in actual:
                record_coverage(project, runner.store, fragment, "offer", job)
            if response.uncertainty or bundle.uncertainty or bundle.role == "uncertain":
                uncertain.update(f.id for f in bundle.sources)
            for draft in response.claims:
                identifier = (
                    "claim-"
                    + fingerprint(
                        [bundle.primary[0].document_id, normalized(draft.text), draft.model_dump()]
                    )[:24]
                )
                if identifier in claims:
                    claims[identifier].fragment_ids = sorted(
                        set(claims[identifier].fragment_ids) | {f.id for f in bundle.sources}
                    )
                else:
                    claims[identifier] = OfferClaim(
                        **draft.model_dump(),
                        id=identifier,
                        fragment_ids=[f.id for f in bundle.sources],
                    )
    runner.assert_current()
    project.analysis.claims = list(claims.values())
    project.analysis.uncertain_offer_fragment_ids = sorted(uncertain)
    runner.save()
    return True


def route_batches(runner, requirements, claims):
    batches, current = [], []
    for requirement in requirements:
        try:
            make_prompt(
                "claim_routing",
                ROUTE,
                {"requirements": [*current, requirement], "claims": claims},
                ClaimRoutingResponse,
                runner.budget,
            )
        except BudgetExceededError:
            if not current:
                raise
            batches.append(current)
            current = [requirement]
            make_prompt(
                "claim_routing",
                ROUTE,
                {"requirements": current, "claims": claims},
                ClaimRoutingResponse,
                runner.budget,
            )
        else:
            current.append(requirement)
    return [*batches, current] if current else batches


async def route_claims(project, runner):
    requirements = [requirement_facts(r) for r in project.requirements]
    graph = {r["id"]: set(project.analysis.uncertain_offer_fragment_ids) for r in requirements}
    stored = {c.id: c for c in project.analysis.claims}
    records = []

    async def route(claims, reqs):
        try:
            response, job = await runner.run(
                "claim_routing",
                ROUTE,
                {"requirements": reqs, "claims": claims},
                ClaimRoutingResponse,
                lambda v: validate_routes(v, claims, reqs),
            )
        except (IncompleteTaskError, BudgetExceededError) as error:
            if not can_split(error):
                raise
            # Both dimensions are divisible, and no route can silently disappear.
            # Every claim requires an output row even when no requirement matches.
            # Reduce those rows first on output overflow; shrinking requirements
            # alone repeats the same mandatory rows and their rationales.
            if isinstance(error, IncompleteTaskError) and len(claims) > 1:
                middle = len(claims) // 2
                await route(claims[:middle], reqs)
                await route(claims[middle:], reqs)
            elif len(reqs) > 1:
                middle = len(reqs) // 2
                await route(claims, reqs[:middle])
                await route(claims, reqs[middle:])
            elif len(claims) > 1:
                middle = len(claims) // 2
                await route(claims[:middle], reqs)
                await route(claims[middle:], reqs)
            else:
                raise
            return
        for value in response.routes:
            records.append(ClaimRouteRecord(**value.model_dump(), job_id=job))
            claim = stored[value.claim_id]
            targets = (
                [r["id"] for r in reqs]
                if value.uncertain or claim.scope != "local"
                else value.requirement_ids
            )
            for target in targets:
                graph[target].update(claim.fragment_ids)

    # Bundle claims across fragments, but bound the serialized input first. Extraction
    # is cached independently even if every requirement is later edited.
    claims = [claim_payload(c) for c in stored.values()]
    if claims and requirements:
        if check_pause(project, runner.store):
            return False
        try:
            batches = route_batches(runner, requirements, claims)
        except BudgetExceededError:
            # The claim axis also needs subdivision; the recursive planner handles both.
            batches = [requirements]
        routed = await runner.collect(
            batches,
            lambda batch: route(claims, batch),
            phase="claim_routing",
            key=lambda batch: fingerprint(batch),
        )
        valid_batches = {fingerprint(batch) for batch, _ in routed}
        for batch in batches:
            if fingerprint(batch) not in valid_batches:
                for requirement in batch:
                    graph[requirement["id"]].update(
                        f for c in stored.values() for f in c.fragment_ids
                    )
    if check_pause(project, runner.store):
        return False
    runner.assert_current()
    project.analysis.claim_routes = records
    project.analysis.candidate_graph = {k: sorted(v) for k, v in graph.items()}
    project.analysis.offers_complete = True
    runner.save()
    return True
