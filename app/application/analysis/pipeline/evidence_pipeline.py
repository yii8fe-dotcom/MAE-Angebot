"""Complete, resumable source passes followed by bounded supplier comparisons."""

from app.application.analysis.pipeline.catalogue_comparison import run_catalogue_comparison
from app.application.analysis.pipeline.claim_pipeline import (
    extract_claims,
    route_batches,
    route_claims,
)
from app.application.analysis.pipeline.comparison_resolution import resolve_comparison
from app.application.analysis.pipeline.conditions import aggregate_conditions, plan_conditions
from app.application.analysis.pipeline.criterion_mapping import map_requirements
from app.application.analysis.pipeline.document_structure import (
    SourceBundle,
    document_bundles,
    expand_context,
    project_bundles,
    source_units,
    split_bundle,
    structure_documents,
)
from app.application.analysis.pipeline.pipeline_common import (
    check_pause,
    is_active,
    record_coverage,
    requirement_facts,
    supplier_documents,
    validate_packet,
)
from app.application.analysis.pipeline.positive_safety import GUARD, high_risk, scan_remaining
from app.application.analysis.pipeline.requirement_deduplication import (
    DEDUPLICATE,
    deduplicate_requirements,
)
from app.application.analysis.pipeline.source_extraction import (
    as_bundles,
    bundle_source_task,
    extract_bundle,
    note_partial_failures,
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
    fragment_payloads,
    normalized,
    rank_fragments,
    review_source_fingerprint,
    unique_citations,
)
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_failures import IncompleteTaskError, can_split
from app.application.analysis.tasks.task_prompts import make_prompt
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
    note_issue,
    open_issues,
    resolve_issue,
    resolve_issues_after_planning,
)
from app.infrastructure.budgeting import BudgetExceededError
from app.infrastructure.diagnostics.diagnostics import diagnostic_context, operation, record
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.validation_feedback import invalid_field, prefix_feedback
from app.infrastructure.work_pool import PauseRequested

EVIDENCE_VERSION = "mae-evidence-v13-catalogue-batched"


def result_receipt(result):
    return fingerprint(
        result.model_dump(
            include={
                "status",
                "rationale",
                "evidence",
                "clarification",
                "condition_results",
            }
        )
    )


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


def _criterion_payload(criterion):
    return {
        "id": criterion.id,
        "title": criterion.title,
        "explanation": getattr(criterion, "explanation", ""),
        "example": getattr(criterion, "example", ""),
        "group_id": getattr(criterion, "group_id", ""),
    }


def _validate_condition_packet(result, fragments, request):
    ids = [c.condition_id for c in result.condition_results]
    if result.requirement_id != request["id"]:
        raise invalid_field(
            "Die Anforderungs-ID muss exakt der übergebenen Anforderung entsprechen.",
            "requirement_id",
            rule="requested_id",
            model_reason="The requirement_id must exactly match the requested ID.",
        )
    if len(ids) != len(set(ids)) or set(ids) != {c["id"] for c in request["condition_specs"]}:
        raise invalid_field(
            "Jede Teilbedingung muss genau einmal mit der erlaubten ID geprüft werden.",
            "condition_results",
            "condition_id",
            rule="exact_partition",
            model_reason="Assess every supplied condition ID exactly once.",
        )
    for index, condition in enumerate(result.condition_results):
        if not condition.complete:
            raise invalid_field(
                "Die Anforderung wurde nicht vollständig geprüft.",
                "condition_results",
                index,
                "complete",
                rule="complete_required",
                model_reason="Assess the complete obligation before setting complete=true.",
            )
        try:
            validate_packet(condition, fragments)
        except ValueError as error:
            prefix_feedback(error, "condition_results", index)
            raise


async def _reference_pass(project, runner, fragments):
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


async def _map_requirements(project, runner):
    from app.domain.models import Evidence, Requirement

    project.run.stage = "mapping"
    matrix = getattr(project, "matrix", None)
    catalog = getattr(project, "catalog_requirements", []) or explicit_catalogue(project)
    if matrix:
        candidates = [_criterion_payload(c) for c in matrix.criteria if c.active]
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


def _routing_batches(runner, requirements, fragment):
    return route_batches(
        runner,
        [requirement_facts(r) for r in requirements],
        [{"id": fragment.id, "text": fragment.text}],
    )


async def _offer_pass(project, runner, offer_fragments):
    project.run.stage = "indexing"
    return await extract_claims(project, runner, offer_fragments) and await route_claims(
        project, runner
    )


def reference_context_bundles(runner, requirement, bundles):
    """Read the original reference scope together; split only the actual full prompt."""
    if not bundles:
        return []
    extra = {"requirement": requirement_facts(requirement)}
    if len(bundles) == 1:
        return [(bundles[0], extra)]
    merged = SourceBundle(
        id=fingerprint([b.id for b in bundles]),
        topic="Gemeinsame Prüfung der Referenzbedingungen",
        role="content",
        primary=list({f.id: f for b in bundles for f in b.primary}.values()),
        context=list({f.id: f for b in bundles for f in b.context}.values()),
        uncertainty="\n".join(dict.fromkeys(b.uncertainty for b in bundles if b.uncertainty)),
    )
    extra["theme_blocks"] = [
        {key: value for key, value in b.payload().items() if key != "source_fragments"}
        for b in bundles
    ]
    try:
        make_prompt(
            "reference_context",
            REFERENCE_CONTEXT,
            {**merged.payload(), **extra},
            ReferenceContextResponse,
            runner.budget,
        )
    except BudgetExceededError:
        middle = len(bundles) // 2
        return reference_context_bundles(
            runner, requirement, bundles[:middle]
        ) + reference_context_bundles(runner, requirement, bundles[middle:])
    return [(merged, extra)]


async def _reference_context(requirement, project, runner, reference_fragments):
    """Inspect all reference blocks for local and global conditions, including cross-references."""
    if project.analysis.execution_mode == "targeted":
        matching = [
            a
            for a in project.analysis.requirements
            if a.id == requirement.id or requirement.id in a.criterion_ids
        ]
        evidence = [
            *getattr(requirement, "evidence", []),
            *(e for a in matching for e in a.evidence),
        ]
        if evidence:
            return expand_context(
                project,
                [
                    fragment
                    for fragment in reference_fragments
                    if fragment.id in project.analysis.global_reference_fragment_ids
                    or any(
                        e.document_id == fragment.document_id
                        and e.section_id == fragment.section_id
                        and normalized(e.quote) in normalized(fragment.text)
                        for e in evidence
                    )
                ],
            )
    context = {
        f.id: f
        for f in reference_fragments
        if f.id in project.analysis.global_reference_fragment_ids
    }
    for bundle, extra in reference_context_bundles(
        runner, requirement, selected_bundles(project, reference_fragments)
    ):
        if check_pause(project, runner.store):
            return []
        checked = await bundle_source_task(
            runner,
            bundle,
            "reference_context",
            REFERENCE_CONTEXT,
            ReferenceContextResponse,
            extra,
        )
        for actual, result, job in checked:
            for fragment in actual:
                record_coverage(project, runner.store, fragment, "context", job, requirement.id)
            for citation in result.evidence:
                context.update(
                    {
                        f.id: f
                        for f in bundle.sources
                        if citation.document_id == f.document_id
                        and citation.section_id == f.section_id
                        and normalized(citation.quote) in normalized(f.text)
                    }
                )
            if result.uncertainty:
                context.update({f.id: f for f in bundle.sources})
        for evidence in getattr(requirement, "evidence", []):
            if any(
                evidence.document_id == f.document_id
                and evidence.section_id == f.section_id
                and normalized(evidence.quote) in normalized(f.text)
                for f in bundle.sources
            ):
                context.update({f.id: f for f in bundle.sources})
    return expand_context(project, list(context.values()))


def comparison_payload(request, supplier_id, reference, bundle, themes=()):
    scope = list({f.id: f for f in [*reference, *bundle.sources]}.values())
    payload = {
        **bundle.payload(),
        "requirement": request,
        "supplier_id": supplier_id,
        "source_fragments": fragment_payloads(scope),
    }
    if themes:
        payload["theme_blocks"] = [
            {key: value for key, value in theme.payload().items() if key != "source_fragments"}
            for theme in themes
        ]
    return scope, payload


def check_fixed_comparison_context(runner, request, supplier_id, reference):
    """Splitting an offer cannot reduce an oversized fixed reference payload."""
    empty = SourceBundle("fixed-context", "", "content", [])
    _, payload = comparison_payload(request, supplier_id, reference, empty)
    try:
        make_prompt("comparison", COMPARE, payload, ConditionPacket, runner.budget)
    except BudgetExceededError:
        error = BudgetExceededError(
            "Der Referenzkontext allein überschreitet das Eingabebudget; "
            "eine weitere Aufteilung des Angebots kann dies nicht beheben."
        )
        error.validation_feedback = [
            {
                "field": ["source_fragments", "reference"],
                "rule": "fixed_reference_input_budget",
                "reason": str(error),
            }
        ]
        raise error from None


async def compare_bundle(runner, request, supplier_id, reference, bundle, themes=()):
    scope, payload = comparison_payload(request, supplier_id, reference, bundle, themes)
    try:
        result, job = await runner.run(
            "comparison",
            COMPARE,
            payload,
            ConditionPacket,
            lambda value: _validate_condition_packet(value, scope, request),
        )
        return [(bundle.primary, result, job)]
    except (IncompleteTaskError, BudgetExceededError) as error:
        if not can_split(error):
            raise
        if isinstance(error, BudgetExceededError):
            check_fixed_comparison_context(runner, request, supplier_id, reference)
        try:
            parts = split_bundle(bundle)
        except BudgetExceededError:
            raise error from None
        result = []
        for child in parts:
            runner.check_pause()
            result.extend(await compare_bundle(runner, request, supplier_id, reference, child))
    return result


async def compare_bundles(runner, request, supplier_id, reference, bundles):
    """Keep the full supplied offer scope together whenever its actual prompt fits."""
    if not bundles:
        return []
    if len(bundles) == 1:
        return await compare_bundle(runner, request, supplier_id, reference, bundles[0])
    merged = SourceBundle(
        id=fingerprint([b.id for b in bundles]),
        topic="Gemeinsame Prüfung zusammengehöriger Angebotsblöcke",
        role="content",
        primary=list({f.id: f for b in bundles for f in b.primary}.values()),
        context=list({f.id: f for b in bundles for f in b.context}.values()),
        uncertainty="\n".join(dict.fromkeys(b.uncertainty for b in bundles if b.uncertainty)),
    )
    _, payload = comparison_payload(request, supplier_id, reference, merged, bundles)
    try:
        make_prompt("comparison", COMPARE, payload, ConditionPacket, runner.budget)
    except BudgetExceededError:
        check_fixed_comparison_context(runner, request, supplier_id, reference)
        middle = len(bundles) // 2
        first = await compare_bundles(runner, request, supplier_id, reference, bundles[:middle])
        return first + await compare_bundles(
            runner, request, supplier_id, reference, bundles[middle:]
        )
    return await compare_bundle(runner, request, supplier_id, reference, merged, bundles)


def selected_bundles(project, fragments):
    selected = {f.id for f in fragments}
    result, assigned = [], set()
    for document in project.documents:
        plan = project.analysis.document_plans.get(document.id)
        if not document.active or not plan:
            continue
        for bundle in document_bundles(document, plan):
            if any(f.id in selected for f in bundle.primary):
                result.append(bundle)
                assigned.update(f.id for f in bundle.primary)
    return result + as_bundles([f for f in fragments if f.id not in assigned])


async def _comparison_pass(project, runner, reference_fragments, suppliers):
    from app.domain.models import Result

    def reviewed(requirement, supplier):
        return any(
            r.requirement_id == requirement.id
            and r.supplier_id == supplier.id
            and r.reviewed_at
            and r.reviewer.strip()
            and r.review_source_fingerprint
            == review_source_fingerprint(project, requirement.id, supplier.id)
            for r in project.results
        )

    wanted = [
        r
        for r in project.requirements
        if any(not reviewed(r, supplier) for supplier, _ in suppliers)
    ]
    contexts = await runner.collect(
        wanted,
        lambda r: _reference_context(r, project, runner, reference_fragments),
        phase="comparison",
        key=lambda r: "context:" + r.id,
        target=lambda r: {"requirement_id": r.id},
    )
    references = {r.id: value for r, value in contexts}
    project.analysis.requirement_context_ids = {
        r.id: [f.id for f in value] for r, value in contexts
    }
    work = []
    source_warnings = {}
    unreadable = set()
    for requirement in project.requirements:
        for supplier, fragments in suppliers:
            key = f"{requirement.id}:{supplier.id}"
            if reviewed(requirement, supplier):
                resolve_issue(project, "comparison", key)
                continue
            incomplete_reference = any(
                d.active
                and d.kind == "reference"
                and (not d.read_complete or d.id not in project.analysis.document_plans)
                for d in project.documents
            )
            incomplete_offer = any(
                not d.read_complete or d.id not in project.analysis.document_plans
                for d in supplier_documents(project, supplier)
            )
            if not fragments:
                unreadable.add(supplier.id)
                resolve_issue(project, "comparison", key)
                project.results = [
                    r
                    for r in project.results
                    if (r.requirement_id, r.supplier_id) != (requirement.id, supplier.id)
                ]
                continue
            if requirement.id not in references or incomplete_reference or incomplete_offer:
                source_warnings[key] = (
                    "Die Quellen oder ihre Kontextzuordnung sind unvollständig. "
                    "Verfügbare Originalinhalte werden verglichen; fehlende Inhalte bleiben ungeklärt."
                )
            work.append((requirement, supplier, fragments))
    for supplier, _ in suppliers:
        key = "supplier:" + supplier.id
        if supplier.id in unreadable:
            note_issue(
                project,
                "comparison",
                key,
                blocked=True,
                supplier_id=supplier.id,
                reason="Keine lesbaren Angebotsinhalte vorhanden.",
            )
        else:
            resolve_issue(project, "comparison", key)
    runner.save()

    async def compare_pair(item):
        requirement, supplier, fragments = item
        runner.check_pause()
        project.run.stage = "comparing"
        project.run.current_requirement = requirement.id
        project.run.current_supplier = supplier.id
        ref = references.get(requirement.id, reference_fragments)
        request = {
            **requirement_facts(requirement),
            "condition_specs": [
                c.model_dump() for c in project.analysis.condition_plans[requirement.id]
            ],
        }
        source_warning = source_warnings.get(f"{requirement.id}:{supplier.id}", "")
        if source_warning:
            request["source_completeness_warning"] = (
                "Sources or their context selection are incomplete. Assess the available originals; "
                "identify limitations and missing information without inventing facts."
            )
        candidate_ids = set(project.analysis.candidate_graph.get(requirement.id, []))
        selected = [f for f in fragments if f.id in candidate_ids]
        if (
            project.analysis.execution_mode == "exhaustive"
            or high_risk(project, requirement)
            or not selected
        ):
            selected = list(fragments)
        pair_fingerprint = fingerprint(
            [
                request,
                [f.model_dump() for f in ref],
                [f.model_dump() for f in fragments],
                project.analysis.version,
                project.analysis.execution_mode,
                [f.id for f in selected],
                [b.payload() for b in selected_bundles(project, fragments)],
                runner.signature("comparison", COMPARE, ConditionPacket),
                runner.signature("comparison_resolution", RESOLVE, ComparisonResolution),
                runner.signature("positive_safety", GUARD, SafetyResponse),
            ]
        )
        existing = next(
            (
                r
                for r in project.results
                if r.requirement_id == requirement.id
                and r.supplier_id == supplier.id
                and r.input_fingerprint == pair_fingerprint
                and (
                    r.output_fingerprint == result_receipt(r)
                    or (r.reviewed_at and r.reviewer.strip() and not r.review_source_fingerprint)
                )
            ),
            None,
        )
        if existing:
            return existing
        # A changed or failed comparison must never leave a stale scoreable judgment.
        project.results = [
            r
            for r in project.results
            if (r.requirement_id, r.supplier_id) != (requirement.id, supplier.id)
        ]
        runner.save()
        packets, packet_ids, processed, originals = [], [], set(), {f.id: f for f in ref}

        async def process(sequence):
            bundles = selected_bundles(project, rank_fragments(requirement.text, sequence))
            checked = await compare_bundles(runner, request, supplier.id, ref, bundles)
            for bundle in bundles:
                originals.update({f.id: f for f in bundle.sources})
                processed.update(f.id for f in bundle.primary)
            for actual, packet, job in checked:
                packets.append(packet)
                packet_ids.append(job)
                originals.update({f.id: f for f in actual})
                for fragment in actual:
                    record_coverage(
                        project,
                        runner.store,
                        fragment,
                        "comparison",
                        job,
                        requirement.id,
                        supplier.id,
                    )

        await process(selected)
        runner.check_pause()
        preliminary = aggregate_conditions(packets)
        remaining = [f for f in fragments if f.id not in processed]
        safety = None
        if preliminary["status"] == "fulfilled" and remaining:
            guard_request = {**request, "reference_context": fragment_payloads(ref)}
            safety_sources = expand_context(project, remaining)
            safety = await scan_remaining(runner, guard_request, supplier.id, safety_sources)
            originals.update({f.id: f for f in safety_sources})
        if preliminary["status"] != "fulfilled" or (
            safety and (safety.concerns or safety.uncertainty)
        ):
            if remaining:
                project.analysis.metrics["full_fallbacks"] = (
                    project.analysis.metrics.get("full_fallbacks", 0) + 1
                )
            await process([f for f in fragments if f.id not in processed])
            runner.check_pause()
        value, resolution_job = await resolve_comparison(
            runner, request, supplier.id, packets, packet_ids, list(originals.values()), safety
        )
        runner.check_pause()
        if resolution_job:
            for fragment in originals.values():
                record_coverage(
                    project,
                    runner.store,
                    fragment,
                    "comparison_resolution",
                    resolution_job,
                    requirement.id,
                    supplier.id,
                )
        project.analysis.metrics["comparison_pairs"] = (
            project.analysis.metrics.get("comparison_pairs", 0) + 1
        )
        if len(processed) < len(fragments):
            value["rationale"] = (
                "Gezielte Prüfung: Nicht jedes Fragment wurde einzeln verglichen; die übrigen Originalstellen wurden unabhängig auf Gegenbelege geprüft.\n\n"
                + value["rationale"]
            )
            project.analysis.metrics["targeted_pairs"] = (
                project.analysis.metrics.get("targeted_pairs", 0) + 1
            )
        if source_warning:
            value["clarification"] = "\n".join(
                text for text in (value["clarification"], source_warning) if text
            )
        result = Result(
            **value,
            requirement_id=requirement.id,
            supplier_id=supplier.id,
            mode="copilot",
            model=project.run.model,
            prompt_version=project.analysis.version,
            input_fingerprint=pair_fingerprint,
        )
        result.output_fingerprint = result_receipt(result)
        if not reviewed(requirement, supplier):
            project.results = [
                r
                for r in project.results
                if (r.requirement_id, r.supplier_id) != (requirement.id, supplier.id)
            ] + [result]
        runner.save()
        return result

    await runner.collect(
        work,
        compare_pair,
        phase="comparison",
        key=lambda item: f"{item[0].id}:{item[1].id}",
        target=lambda item: {"requirement_id": item[0].id, "supplier_id": item[1].id},
    )
    return True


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
            "criteria": [_criterion_payload(c) for c in matrix.criteria if c.active],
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
        lambda: _reference_pass(project, runner, reference_bundles),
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
        lambda: _map_requirements(project, mapping_runner),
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
        lambda: _comparison_pass(project, runner, reference_fragments, suppliers),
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
