"""Reference specification pass: atomic requirements from the reference documents, then their mapping to the active criteria."""

from app.application.analysis.pipeline.criterion_mapping import map_requirements
from app.application.analysis.pipeline.document_structure import (
    source_units,
)
from app.application.analysis.pipeline.pipeline_common import (
    record_coverage,
)
from app.application.analysis.pipeline.source_extraction import (
    as_bundles,
    extract_bundle,
    note_partial_failures,
)
from app.application.analysis.prompts.prompt_registry import (
    EXTRACT,
)
from app.application.analysis.retrieval import (
    normalized,
    unique_citations,
)
from app.domain.evidence_models import (
    ReferenceResponse,
)
from app.domain.processing_issues import (
    note_issue,
    open_issues,
    resolve_issue,
)
from app.infrastructure.fingerprint import fingerprint

MANUAL_SOURCE = "Manuell festgelegte Anforderung"


def explicit_catalogue(project):
    """Catalogue entries supplied by the user, never requirements an analysis extracted.

    In catalogue_batched mode project.requirements holds the extracted specification
    after a run. Treating it as the catalogue again maps every requirement against
    the extracted list itself on the next start.
    """
    analysed = {
        a.id for a in [*project.analysis.extracted_requirements, *project.analysis.requirements]
    }
    return [
        r
        for r in project.requirements
        if r.id not in analysed
        and not (getattr(r, "evidence", None) and r.original_source != MANUAL_SOURCE)
    ]


def criterion_payload(criterion):
    return {
        "id": criterion.id,
        "title": criterion.title,
        "explanation": getattr(criterion, "explanation", ""),
        "example": getattr(criterion, "example", ""),
        "group_id": getattr(criterion, "group_id", ""),
    }


async def reference_pass(project, runner, fragments):
    project.run.stage = "mapping"
    project.analysis.coverage = {
        k: v for k, v in project.analysis.coverage.items() if v.phase != "reference"
    }
    atomic = {}
    global_fragments = set()
    for document in project.documents:
        plan = project.analysis.document_plans.get(document.id)
        if document.active and document.kind == "reference" and plan:
            units = source_units(document, plan.spans)
            global_fragments.update(units[i].id for i in plan.global_context_ids)
            global_fragments.update(
                units[i].id
                for group in plan.groups
                if group.role == "global_context"
                for i in group.primary_ids
            )

    bundles = as_bundles(fragments)

    async def extract(bundle):
        return await extract_bundle(runner, bundle, "reference", EXTRACT, ReferenceResponse)

    extracted = await runner.collect(
        bundles,
        extract,
        phase="reference_extraction",
        key=lambda b: b.id,
        target=lambda b: {
            "document_id": b.primary[0].document_id,
            "fragment_ids": [f.id for f in b.primary],
        },
    )
    runner.assert_current()
    for bundle, (results, failures) in extracted:
        # collect() resolved this unit's old issue; rejected parts reopen it.
        note_partial_failures(project, "reference_extraction", bundle, failures)
        for actual, response, job in results:
            for fragment in actual:
                record_coverage(project, runner.store, fragment, "reference", job)
            # Global applicability belongs to the model's document structure.
            # Extraction uncertainty does not make an entire local source bundle
            # mandatory context for every unrelated requirement. Its originals,
            # evidence and semantic neighbors remain available for their own scope.
            for requirement in response.requirements:
                identifier = (
                    "ref-"
                    + fingerprint(
                        [
                            sorted({e.document_id for e in requirement.evidence}),
                            normalized(requirement.text),
                            normalized(requirement.conditions),
                        ]
                    )[:24]
                )
                if identifier in atomic:
                    atomic[identifier].evidence = unique_citations(
                        atomic[identifier].evidence + requirement.evidence
                    )
                else:
                    atomic[identifier] = requirement.model_copy(update={"id": identifier})
    project.analysis.extracted_requirements = list(atomic.values())
    project.analysis.requirements = [r.model_copy(deep=True) for r in atomic.values()]
    project.analysis.global_reference_fragment_ids = sorted(global_fragments)
    project.analysis.reference_complete = not open_issues(project, "reference_extraction")
    runner.save()
    return True


async def map_to_criteria(project, runner):
    from app.domain.models import Evidence, Requirement

    project.run.stage = "mapping"
    matrix = getattr(project, "matrix", None)
    catalog = getattr(project, "catalog_requirements", []) or explicit_catalogue(project)
    if matrix:
        candidates = [criterion_payload(c) for c in matrix.criteria if c.active]
    else:
        candidates = [
            {"id": c.id, "title": c.title, "explanation": c.text, "example": ""} for c in catalog
        ]

    records, valid_ids = await map_requirements(
        runner, project.analysis.requirements, candidates, matrix.profile_id if matrix else ""
    )
    runner.assert_current()
    project.analysis.mappings = records
    assigned = {}
    for mapping in records:
        if mapping.criterion_id:
            assigned.setdefault(mapping.requirement_id, set()).add(mapping.criterion_id)
    for atomic in project.analysis.requirements:
        atomic.criterion_ids = sorted(assigned.get(atomic.id, ()))
    if matrix:
        requirements = [
            Requirement(
                id=a.id,
                title=a.title,
                text=a.text,
                conditions=a.conditions,
                comparison_uncertainty=a.comparison_uncertainty,
                priority=a.priority,
                source="; ".join(f"{e.document_id}/{e.section_id}" for e in a.evidence),
                evidence=[Evidence(**e.model_dump()) for e in a.evidence],
                criterion_ids=a.criterion_ids,
            )
            for a in project.analysis.requirements
        ]
        for mandatory in matrix.mandatory:
            if mandatory.active:
                sources = "; ".join(f"{s.sheet}!{s.cell}" for s in mandatory.source)
                requirements.append(
                    Requirement(
                        id="mandatory:" + mandatory.id,
                        title=mandatory.title,
                        text=mandatory.title,
                        priority="Muss",
                        source=sources or "Excel-Musskriterium",
                        criterion_ids=[],
                    )
                )
        requirements.extend(
            Requirement(
                id=r.id,
                title=r.title,
                text=r.text,
                priority=r.priority,
                source="Manuell festgelegte Anforderung",
                original_source="Manuell festgelegte Anforderung",
                criterion_ids=r.criterion_ids,
            )
            for r in matrix.manual_requirements
        )
        if not requirements:
            note_issue(
                project,
                "criterion_mapping",
                "no_requirements",
                warning=True,
                reason="Es liegen keine gültig extrahierten Anforderungen vor.",
            )
        else:
            resolve_issue(project, "criterion_mapping", "no_requirements")
        project.requirements = requirements
        for criterion in matrix.criteria:
            criterion.requirement_ids = [
                a.id for a in requirements if criterion.id in a.criterion_ids
            ]
    else:
        # Preserve the explicit generic catalogue, including source and priority.
        project.requirements = list(catalog)
        if project.run.analysis_mode == "catalogue_batched":
            # The comparison catalogue is the extracted specification, not the
            # Excel categories. Explicit manual catalogue entries remain available.
            extracted = [
                Requirement(
                    id=a.id,
                    title=a.title,
                    text=a.text,
                    conditions=a.conditions,
                    comparison_uncertainty=a.comparison_uncertainty,
                    priority=a.priority,
                    criterion_ids=a.criterion_ids,
                    source="; ".join(f"{e.document_id}/{e.section_id}" for e in a.evidence),
                    evidence=[Evidence(**e.model_dump()) for e in a.evidence],
                )
                for a in project.analysis.requirements
            ]
            project.requirements = extracted + [
                r for r in catalog if r.original_source == "Manuell festgelegte Anforderung"
            ]
    project.analysis.unassigned_requirement_ids = [
        a.id for a in project.analysis.requirements if not a.criterion_ids and a.id in valid_ids
    ]
    runner.save()
    return True
