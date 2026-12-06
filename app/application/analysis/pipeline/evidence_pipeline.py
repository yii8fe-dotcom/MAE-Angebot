"""Complete, resumable source passes followed by bounded supplier comparisons."""

from app.application.analysis.pipeline.catalogue_comparison import run_catalogue_comparison
from app.application.analysis.pipeline.claim_pipeline import (
    extract_claims,
    route_batches,
    route_claims,
)
from app.application.analysis.pipeline.comparison_pass import (
    comparison_pass,
)
from app.application.analysis.pipeline.conditions import plan_conditions
from app.application.analysis.pipeline.document_structure import (
    project_bundles,
    source_units,
    structure_documents,
)
from app.application.analysis.pipeline.pipeline_common import (
    is_active,
    requirement_facts,
    supplier_documents,
)
from app.application.analysis.pipeline.positive_safety import GUARD, high_risk
from app.application.analysis.pipeline.reference_pass import (
    criterion_payload,
    map_to_criteria,
    reference_pass,
)
from app.application.analysis.pipeline.requirement_deduplication import (
    DEDUPLICATE,
    deduplicate_requirements,
)
from app.application.analysis.prompts.prompt_registry import (
    CITATION_CORRECTION,
    COMPARE,
    EXTRACT,
    REFERENCE_CONTEXT,
    RESOLVE,
)
from app.application.analysis.retrieval import (
    assert_complete_coverage,
)
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.domain.evidence_models import (
    CitationCorrectionResponse,
    ComparisonResolution,
    ConditionPacket,
    ReferenceContextResponse,
    ReferenceResponse,
    RequirementDeduplicationResponse,
    SafetyResponse,
)
from app.domain.processing_issues import (
    open_issues,
    resolve_issues_after_planning,
)
from app.infrastructure.diagnostics.diagnostics import diagnostic_context, operation, record
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.work_pool import PauseRequested

EVIDENCE_VERSION = "mae-evidence-v13-catalogue-batched"


def _routing_batches(runner, requirements, fragment):
    return route_batches(
        runner,
        [requirement_facts(r) for r in requirements],
        [{"id": fragment.id, "text": fragment.text}],
    )


async def _structure_required_documents(project, runner, documents):
    with resolve_issues_after_planning(project):
        if not await structure_documents(project, runner, documents):
            return False
        missing = [d for d in documents if d.id not in project.analysis.document_plans]
        if missing:
            # Both passes contribute their successful jobs to the same stage receipt.
            record("document_structure.retry_missing_plans", document_count=len(missing))
            return await structure_documents(project, runner, missing)
        return True


def _require_document_plans(project, documents):
    missing = [d for d in documents if d.id not in project.analysis.document_plans]
    if not missing:
        return
    reasons = {i.unit_key: i.reason for i in open_issues(project, "document_structuring")}
    by_reason = {}
    for document in missing:
        kind = "Lastenheft" if document.kind == "reference" else "Angebot"
        reason = reasons.get(document.id, "Es liegt kein Strukturplan vor.")
        by_reason.setdefault(reason, []).append(f"das {kind} „{document.name}“")
    details = " ".join(
        f"Die Gliederung für {', '.join(names)} ist fehlgeschlagen. {reason}"
        for reason, names in by_reason.items()
    )
    raise ValueError(
        f"{details} Gespeicherte Teilergebnisse bleiben erhalten. "
        "Mit „Fortsetzen“ wird die Gliederung erneut versucht."
    )


async def _run_evidence_pipeline(project, client, store) -> bool:
    """After document preparation and model discovery. No document or live access here."""
    runner = StructuredTaskRunner(project, client, store)
    project.analysis.execution_mode = getattr(project.run, "analysis_mode", "targeted")
    batched = project.run.analysis_mode == "catalogue_batched"
    reference = [d for d in project.documents if d.kind == "reference" and is_active(d)]
    offers = (
        [
            (
                s,
                [
                    d
                    for d in project.documents
                    if d.active
                    and d.kind == "offer"
                    and d.id in (set(s.document_ids) | {s.document_id})
                ],
            )
            for s in project.suppliers
        ]
        if batched
        else [(s, supplier_documents(project, s)) for s in project.suppliers]
    )
    documents = list({d.id: d for d in [*reference, *(d for _, ds in offers for d in ds)]}.values())
    structured_documents = reference if batched else documents
    if not reference or not offers:
        raise ValueError(
            "Alle aktiven Referenz- und Angebotsdokumente müssen vollständig erfasst sein."
        )
    matrix = getattr(project, "matrix", None)
    factual_catalog = (
        {
            "criteria": [criterion_payload(c) for c in matrix.criteria if c.active],
            "mandatory": [m.model_dump() for m in matrix.mandatory if m.active],
            "manual_requirements": [r.model_dump() for r in matrix.manual_requirements],
        }
        if matrix
        else [requirement_facts(r) for r in project.catalog_requirements or project.requirements]
    )
    current = fingerprint(
        [
            [[d.id, d.sha256, d.model_dump()] for d in documents],
            factual_catalog,
            project.run.model,
            runner.options,
            project.analysis.execution_mode,
            runner.budget.context_tokens,
            runner.budget.input_tokens,
            runner.budget.output_tokens,
        ]
    )
    from app.application.analysis.pipeline.claim_pipeline import CLAIMS, ROUTE
    from app.application.analysis.pipeline.pipeline_stages import run_stage as checkpoint_stage
    from app.application.analysis.prompts.prompt_registry import MAP, MAP_CORRECTION
    from app.domain.evidence_models import (
        ClaimExtractionResponse,
        ClaimRoutingResponse,
        CriteriaMappingResponse,
    )

    async def run_stage(*args, **kwargs):
        stage = args[2]
        prior_hits = project.analysis.metrics.get("stage_cache_hits", 0)
        with diagnostic_context(stage=stage), operation("pipeline.stage"):
            record("pipeline.stage_started")
            result = await checkpoint_stage(*args, **kwargs)
            reused = project.analysis.metrics.get("stage_cache_hits", 0) > prior_hits
            if result:
                record(
                    "pipeline.stage_completed",
                    disposition="cache_reused" if reused else "executed",
                    reused_job_count=len(project.analysis.stages[stage].jobs) if reused else 0,
                )
            else:
                record("pipeline.stage_paused")
            return result

    project.analysis.version = EVIDENCE_VERSION
    project.analysis.fingerprint = current
    mapping_runner = StructuredTaskRunner(project, client, store, role="mapping")

    def signature(target, kind, instruction, response):
        return target.signature(kind, instruction, response)

    def dependencies(*names):
        return {
            name: fingerprint(
                project.analysis.stages[name].model_dump(
                    include={"fingerprint", "output_fingerprint", "status", "issue_ids"}
                )
            )
            for name in names
        }

    def coverage(phase):
        return [c.model_dump() for c in project.analysis.coverage.values() if c.phase == phase]

    from app.application.analysis.prompts.prompt_registry import STRUCTURE, STRUCTURE_BOUNDARY
    from app.domain.evidence_models import DocumentStructureResponse

    if not await run_stage(
        project,
        runner,
        "document_structuring",
        [
            signature(runner, "document_structuring", STRUCTURE, DocumentStructureResponse),
            signature(
                runner, "document_structure_boundary", STRUCTURE_BOUNDARY, DocumentStructureResponse
            ),
            [d.model_dump() for d in structured_documents],
        ],
        lambda: _structure_required_documents(project, runner, structured_documents),
        lambda: {
            d.id: plan.model_dump() if (plan := project.analysis.document_plans.get(d.id)) else None
            for d in structured_documents
        },
    ):
        return False
    _require_document_plans(project, structured_documents)
    reference_bundles = project_bundles(project, reference)
    reference_fragments = [
        f
        for d in reference
        for f in source_units(d, project.analysis.document_plans[d.id].spans).values()
    ]
    suppliers = [
        (
            s,
            [
                f
                for d in ds
                for f in source_units(d, project.analysis.document_plans[d.id].spans).values()
            ],
        )
        for s, ds in offers
        if not batched
    ]
    offer_fragments = list({f.id: f for _, fs in suppliers for f in fs}.values())
    offer_documents = list({d.id: d for _, ds in offers for d in ds}.values())
    offer_bundles = [] if batched else project_bundles(project, offer_documents)
    assert_complete_coverage(reference_fragments + offer_fragments, structured_documents)

    if not await run_stage(
        project,
        runner,
        "reference_extraction",
        [
            signature(runner, "reference", EXTRACT, ReferenceResponse),
            signature(
                runner, "citation_correction", CITATION_CORRECTION, CitationCorrectionResponse
            ),
            [f.model_dump() for f in reference_fragments],
        ],
        lambda: reference_pass(project, runner, reference_bundles),
        lambda: [
            [
                r.model_dump(exclude={"criterion_ids"})
                for r in project.analysis.extracted_requirements
            ],
            project.analysis.global_reference_fragment_ids,
            coverage("reference"),
        ],
        dependencies=dependencies("document_structuring"),
        completion_flag="reference_complete",
    ):
        return False
    if not await run_stage(
        project,
        runner,
        "requirement_deduplication",
        [
            signature(
                runner, "requirement_deduplication", DEDUPLICATE, RequirementDeduplicationResponse
            ),
            [
                r.model_dump(exclude={"criterion_ids"})
                for r in project.analysis.extracted_requirements
            ],
        ],
        lambda: deduplicate_requirements(project, runner),
        lambda: [
            [r.model_dump(exclude={"criterion_ids"}) for r in project.analysis.requirements],
            [g.model_dump() for g in project.analysis.requirement_duplicates],
            project.analysis.requirement_id_map,
        ],
        dependencies("reference_extraction"),
    ):
        return False
    if not await run_stage(
        project,
        mapping_runner,
        "criterion_mapping",
        [
            signature(mapping_runner, "mapping", MAP, CriteriaMappingResponse),
            signature(
                mapping_runner, "mapping_correction", MAP_CORRECTION, CriteriaMappingResponse
            ),
            factual_catalog,
            getattr(matrix, "profile_id", ""),
            [r.model_dump(exclude={"criterion_ids"}) for r in project.analysis.requirements],
        ],
        lambda: map_to_criteria(project, mapping_runner),
        lambda: [
            [r.model_dump() for r in project.requirements],
            [r.model_dump() for r in project.analysis.mappings],
            [[r.id, r.criterion_ids] for r in project.analysis.requirements],
            project.analysis.unassigned_requirement_ids,
            [[c.id, c.requirement_ids] for c in matrix.criteria] if matrix else [],
        ],
        dependencies("requirement_deduplication"),
    ):
        return False
    project.run.stage = "indexing"
    if batched:
        return await run_catalogue_comparison(project, runner, run_stage, dependencies)
    if not await run_stage(
        project,
        runner,
        "offer_claim_extraction",
        [
            signature(runner, "claim_extraction", CLAIMS, ClaimExtractionResponse),
            signature(
                runner, "citation_correction", CITATION_CORRECTION, CitationCorrectionResponse
            ),
            [f.model_dump() for f in offer_fragments],
        ],
        lambda: extract_claims(project, runner, offer_bundles),
        lambda: [
            [c.model_dump() for c in project.analysis.claims],
            project.analysis.uncertain_offer_fragment_ids,
            coverage("offer"),
        ],
        dependencies=dependencies("document_structuring"),
    ):
        return False
    if not await run_stage(
        project,
        runner,
        "claim_routing",
        [
            signature(runner, "claim_routing", ROUTE, ClaimRoutingResponse),
            [c.model_dump() for c in project.analysis.claims],
            project.analysis.uncertain_offer_fragment_ids,
            [requirement_facts(r) for r in project.requirements],
        ],
        lambda: route_claims(project, runner),
        lambda: [
            project.analysis.candidate_graph,
            [r.model_dump() for r in project.analysis.claim_routes],
        ],
        dependencies("offer_claim_extraction", "criterion_mapping"),
        completion_flag="offers_complete",
    ):
        return False
    if not await run_stage(
        project,
        runner,
        "condition_planning",
        [
            "whole-extracted-requirement-v1",
            [requirement_facts(r) for r in project.requirements],
        ],
        lambda: plan_conditions(project, runner),
        lambda: {
            k: [c.model_dump() for c in v] for k, v in project.analysis.condition_plans.items()
        },
        dependencies("criterion_mapping"),
    ):
        return False
    # One logical pair starts with a joint packet; budget splits, fallback checks
    # and corrections may add calls. Cached/blocked pairs need no fresh call.
    project.analysis.planned_comparison_packets = len(project.requirements) * len(suppliers)
    return await run_stage(
        project,
        runner,
        "comparison",
        [
            signature(runner, "comparison", COMPARE, ConditionPacket),
            runner.signature("comparison_resolution", RESOLVE, ComparisonResolution),
            signature(runner, "positive_safety", GUARD, SafetyResponse),
            signature(runner, "reference_context", REFERENCE_CONTEXT, ReferenceContextResponse),
            [[r.id, high_risk(project, r)] for r in project.requirements],
            {k: [c.model_dump() for c in v] for k, v in project.analysis.condition_plans.items()},
            [requirement_facts(r) for r in project.requirements],
            [f.model_dump() for f in reference_fragments],
            [[s.model_dump(), [f.model_dump() for f in fs]] for s, fs in suppliers],
            project.analysis.candidate_graph,
            project.analysis.execution_mode,
        ],
        lambda: comparison_pass(project, runner, reference_fragments, suppliers),
        lambda: [r.model_dump() for r in project.results],
        dependencies("claim_routing", "condition_planning", "reference_extraction"),
    )


async def run_evidence_pipeline(project, client, store) -> bool:
    guard = StructuredTaskRunner(project, client, store)
    try:
        return await _run_evidence_pipeline(project, client, store)
    except PauseRequested:
        guard.assert_current()
        project.run.status = "paused"
        store.save(project)
        return False
