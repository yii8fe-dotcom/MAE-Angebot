"""Supplier comparison pass: reference context per requirement, bounded comparison packets per supplier and their resolution into results."""

from app.application.analysis.pipeline.comparison_resolution import resolve_comparison
from app.application.analysis.pipeline.conditions import aggregate_conditions
from app.application.analysis.pipeline.document_structure import (
    SourceBundle,
    document_bundles,
    expand_context,
    split_bundle,
)
from app.application.analysis.pipeline.pipeline_common import (
    check_pause,
    record_coverage,
    requirement_facts,
    supplier_documents,
    validate_packet,
)
from app.application.analysis.pipeline.positive_safety import GUARD, high_risk, scan_remaining
from app.application.analysis.pipeline.source_extraction import (
    as_bundles,
    bundle_source_task,
)
from app.application.analysis.prompts.prompt_registry import (
    COMPARE,
    REFERENCE_CONTEXT,
    RESOLVE,
)
from app.application.analysis.retrieval import (
    fragment_payloads,
    normalized,
    rank_fragments,
    review_source_fingerprint,
)
from app.application.analysis.tasks.task_failures import IncompleteTaskError, can_split
from app.application.analysis.tasks.task_prompts import make_prompt
from app.domain.evidence_models import (
    ComparisonResolution,
    ConditionPacket,
    ReferenceContextResponse,
    SafetyResponse,
)
from app.domain.processing_issues import (
    note_issue,
    resolve_issue,
)
from app.infrastructure.budgeting import BudgetExceededError
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.validation_feedback import invalid_field, prefix_feedback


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


def validate_condition_packet(result, fragments, request):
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


async def collect_reference_context(requirement, project, runner, reference_fragments):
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
            lambda value: validate_condition_packet(value, scope, request),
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


async def comparison_pass(project, runner, reference_fragments, suppliers):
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
        lambda r: collect_reference_context(r, project, runner, reference_fragments),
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
