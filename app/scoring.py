"""Rubric-based comparative point proposals, independent of weighting scenarios."""

import math

from pydantic import BaseModel, ConfigDict, Field

from .budgeting import BudgetExceededError
from .document_structure import expand_context, source_units
from .matrix_models import ScoreReview
from .model_view import compact_fragment, section_aliases
from .processing_issues import advisory_upgrade_ids, open_issues, resolve_issue
from .prompt_registry import SCORE_INSTRUCTION
from .response_validation import RequiredText
from .retrieval import normalized
from .scoring_payload import (
    SCORING_PAYLOAD_INSTRUCTION,
    SCORING_PAYLOAD_VERSION,
    pack_scoring_payload,
    unpack_scoring_payload,
)
from .structured_tasks import StructuredTaskRunner, TaskValidationError, make_prompt
from .validation_feedback import invalid_field


class PointProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    supplier_id: str
    points: float | None = Field(default=None, ge=0, le=10)
    rationale: RequiredText
    warnings: list[RequiredText] = Field(default_factory=list)


class PointResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    complete: bool
    scores: list[PointProposal]


def _pause(project, store):
    if project.run.pause_requested:
        project.run.status = "paused"
        store.save(project)
        return True
    return False


def _review_required(project, store, criterion, reason):
    label = f"Kriterium {criterion.position} ({criterion.title}): Punktvorschlag benötigt fachliche Prüfung."
    message = f"{label} {reason}"
    if message not in project.analysis.review_required:
        project.analysis.review_required.append(message)
    known = {(s.supplier_id, s.criterion_id): s for s in project.matrix.scores}
    for supplier in project.suppliers:
        key = (supplier.id, criterion.id)
        if key not in known or not known[key].confirmed:
            known[key] = ScoreReview(
                supplier_id=supplier.id,
                criterion_id=criterion.id,
                points=None,
                rationale=message,
                confirmed=False,
            )
    project.matrix.scores = list(known.values())
    store.save(project)


def _payload(project, criterion):
    from .catalogue_comparison import EXCERPT_NOTE, offer_excerpt_projection, offer_projection

    batched = project.run.analysis_mode == "catalogue_batched"
    documents = {d.id: d for d in project.documents if d.active}
    requirements = {r.id: r for r in project.requirements}
    identifiers = set(criterion.requirement_ids)
    identifiers.update(r.id for r in project.requirements if criterion.id in r.criterion_ids)
    if any(i not in requirements for i in identifiers):
        raise ValueError("Die Kriterienzuordnung enthält eine unbekannte Anforderungs-ID.")
    relevant = [requirements[i] for i in sorted(identifiers)]
    judgments = {}
    for result in project.results:
        if result.requirement_id not in identifiers:
            continue
        key = (result.supplier_id, result.requirement_id)
        if key in judgments:
            raise ValueError(
                "Doppelte atomare Bewertung verhindert einen eindeutigen Punktvergleich."
            )
        judgments[key] = result
    sources = {}

    def evidence(citations, allowed):
        values = []
        for citation in citations:
            document = documents.get(citation.document_id)
            if document is None or document.id not in allowed:
                raise ValueError(
                    "Punktvorschlag enthält einen unzulässigen oder unvollständigen Beleg."
                )
            section = next((s for s in document.sections if s.id == citation.section_id), None)
            if (
                not citation.quote.strip()
                or section is None
                or normalized(citation.quote) not in normalized(section.text)
            ):
                raise ValueError("Originalbeleg für Punktvorschlag ist nicht mehr nachweisbar.")
            key = (document.id, section.id)
            sources[key] = {
                "document_id": document.id,
                "revision": document.revision,
                "sha256": document.sha256,
                "kind": document.kind,
                "section_id": section.id,
                "label": section.label,
                "text": section.text,
            }
            values.append(citation.model_dump())
        return values

    reference_ids = {d.id for d in documents.values() if d.kind == "reference"}
    reqs = [
        {
            "id": r.id,
            "title": r.title,
            "text": r.text,
            "conditions": r.conditions,
            "priority": r.priority,
            "comparison_uncertainty": r.comparison_uncertainty,
            **({} if batched else {"evidence": evidence(r.evidence, reference_ids)}),
        }
        for r in relevant
    ]
    suppliers = []
    for supplier in sorted(project.suppliers, key=lambda s: s.id):
        offer_ids = set(supplier.document_ids) | {supplier.document_id}
        allowed = (set() if batched else reference_ids) | {
            i for i in offer_ids if i in documents and documents[i].kind == "offer"
        }
        offered_documents = [
            d for d in documents.values() if d.id in offer_ids and d.kind == "offer"
        ]
        offer_alias = {
            (d.id, identifier): alias
            for d in offered_documents
            for identifier, alias in section_aliases(d).items()
        }
        gaps = []
        if not relevant:
            gaps.append(
                "Keine Anforderungen zugeordnet; Kriterienbeschreibung und Angebote prüfen."
            )
        if not offered_documents:
            gaps.append("Keine aktiven Angebotsdokumente für diesen Lieferanten vorhanden.")
        available_ids = {document.id for document in offered_documents}
        for identifier in sorted(offer_ids - available_ids):
            gaps.append(
                f"Zugeordnetes Angebotsdokument {identifier} fehlt oder ist nicht aktiv verfügbar."
            )
        for document in offered_documents:
            if not document.read_complete or document.unprocessed_objects:
                gaps.append(f"Angebotsdokument {document.name}: Erfassung ist unvollständig.")
            for image in document.images:
                if image.status not in ("completed", "unsupported"):
                    gaps.append(
                        f"Angebotsdokument {document.name}: Bildinhalt {image.id} ist offen."
                    )
        results = []
        cited = set()
        for requirement in relevant:
            if requirement.comparison_uncertainty:
                gaps.append(f"Referenz {requirement.id}: {requirement.comparison_uncertainty}")
            result = judgments.get((supplier.id, requirement.id))
            if result is None:
                gaps.append(
                    f"Anforderung {requirement.id}: Angebotsvergleich noch nicht vorhanden."
                )
                results.append({"requirement_id": requirement.id, "status": "not_processed"})
                continue
            quoted = evidence(result.evidence, allowed)
            cited.update(
                (c["document_id"], c["section_id"]) for c in quoted if c["document_id"] in offer_ids
            )
            # Offer citations use the same short section aliases as the offer view.
            shown = [
                {
                    **c,
                    "section_id": offer_alias.get(
                        (c["document_id"], c["section_id"]), c["section_id"]
                    ),
                }
                for c in quoted
            ]
            has_offer = any(c["document_id"] in offer_ids for c in quoted)
            if result.status in ("not_evidenced", "contradictory"):
                label = "nicht belegt" if result.status == "not_evidenced" else "widersprüchlich"
                gaps.append(f"Anforderung {requirement.id}: bisheriger Befund {label}.")
            if not has_offer:
                gaps.append(f"Anforderung {requirement.id}: bisher kein Angebotszitat zugeordnet.")
            if result.clarification:
                gaps.append(f"Anforderung {requirement.id}: {result.clarification}")
            for condition in result.condition_results:
                if (
                    condition.status in ("not_evidenced", "contradictory", "partial")
                    or condition.clarification
                ):
                    gaps.append(
                        f"Anforderung {requirement.id}, Bedingung {condition.condition_id}: "
                        f"{condition.clarification or condition.rationale}"
                    )
            results.append(
                {
                    "requirement_id": requirement.id,
                    "status": result.status,
                    "rationale": result.rationale,
                    "clarification": result.clarification,
                    "evidence": shown,
                    "condition_results": [c.model_dump() for c in result.condition_results],
                }
            )
        suppliers.append(
            {
                "supplier_id": supplier.id,
                "name": supplier.name,
                # Requirement comparisons already read the complete offers; scoring reads
                # their cited sections in context. Without assigned requirements the
                # criterion can only be judged against the complete offers.
                "documents": offer_excerpt_projection(offered_documents, cited)
                if relevant
                else offer_projection(offered_documents),
                "unavailable_document_ids": sorted(offer_ids - available_ids),
                "evidence_available": any(
                    section.text.strip() for d in offered_documents for section in d.sections
                ),
                "data_gaps": list(dict.fromkeys(gaps)),
                "results": results,
            }
        )
    # Scoring receives the same original introductions, headings, units, exceptions
    # and global context as the requirement comparison, not only isolated quotations.
    context_ids = set() if batched else set(project.analysis.global_reference_fragment_ids)
    context_ids.update(
        i
        for r in relevant
        for i in (project.analysis.requirement_context_ids.get(r.id, []) if not batched else [])
    )
    selected = []
    for document in documents.values():
        if batched:
            continue
        plan = project.analysis.document_plans.get(document.id)
        for fragment in source_units(document, plan.spans if plan else {}).values():
            if (document.id, fragment.section_id) in sources or fragment.id in context_ids:
                selected.append(fragment)
    for fragment in expand_context(project, selected):
        document = documents[fragment.document_id]
        section = next(s for s in document.sections if s.id == fragment.section_id)
        sources[(document.id, section.id)] = {
            **compact_fragment(fragment),
            "text": section.text,
            "revision": document.revision,
            "sha256": document.sha256,
        }
    return {
        **({"offer_scope": EXCERPT_NOTE} if relevant else {}),
        "criterion": {
            "id": criterion.id,
            "title": criterion.title,
            "explanation": criterion.explanation,
            "rubric": criterion.rubric,
        },
        "requirements": reqs,
        "suppliers": suppliers,
        "source_fragments": [sources[key] for key in sorted(sources)],
        "processing_notices": [
            {
                "phase": issue.phase,
                "requirement_id": issue.requirement_id,
                "supplier_id": issue.supplier_id,
                "reason": issue.reason,
            }
            for issue in open_issues(project)
            if issue.phase != "scoring"
            and (
                issue.phase != "comparison"
                or issue.requirement_id is None
                or issue.requirement_id in identifiers
            )
        ],
    }


def _validate_proposals(response, payload):
    expected = {s["supplier_id"]: s["evidence_available"] for s in payload["suppliers"]}
    ids = [s.supplier_id for s in response.scores]
    if len(ids) != len(set(ids)) or set(ids) != set(expected):
        raise invalid_field(
            "Punktvorschläge müssen jeden bekannten Lieferanten genau einmal enthalten.",
            "scores",
            "supplier_id",
            rule="exact_partition",
            model_reason="Return exactly one score entry for every supplied supplier ID.",
        )
    for index, score in enumerate(response.scores):
        if not expected[score.supplier_id] and score.points is not None:
            raise invalid_field(
                "Ohne Originalangebot kann keine Punktzahl belegt werden.",
                "scores",
                index,
                "points",
                rule="original_offer_required",
                model_reason="There is no original offer evidence for this supplier. Return points=null, explain the gap, and continue the other suppliers.",
            )
    numeric = [s.points for s in response.scores if s.points is not None]
    if numeric and not math.isclose(max(numeric), 10, abs_tol=1e-8):
        raise invalid_field(
            "Die beste vergleichbare Lösung muss auf der relativen Skala 10 erhalten.",
            "scores",
            "points",
            rule="relative_best_is_ten",
            model_reason="The best comparable supplier must receive 10 on the relative scale.",
        )


def _scoring_input(payload, budget):
    """Use exact shared values only if the ordinary complete input exceeds its budget."""
    try:
        make_prompt("criterion_scoring", SCORE_INSTRUCTION, payload, PointResponse, budget)
    except BudgetExceededError:
        packed = pack_scoring_payload(payload, budget.strategy)
        if unpack_scoring_payload(packed) != payload:
            raise RuntimeError(
                "Die verlustfreie Angebotsdarstellung konnte nicht bestätigt werden."
            )
        return packed, SCORE_INSTRUCTION + "\n\n" + SCORING_PAYLOAD_INSTRUCTION
    return payload, SCORE_INSTRUCTION


async def _propose_scores(project, client, store, runner) -> bool:
    """Run cached jobs only for active criteria with an explicit scoring rubric."""
    matrix = project.matrix
    if matrix is None:
        return True
    candidates = [c for c in matrix.criteria if c.active and c.rubric.strip()]
    if not candidates:
        return True

    async def score_criterion(criterion):
        runner.check_pause()
        confirmed = {
            s.supplier_id for s in matrix.scores if s.criterion_id == criterion.id and s.confirmed
        }
        if project.suppliers and confirmed == {s.id for s in project.suppliers}:
            resolve_issue(project, "scoring", "dependency:" + criterion.id)
            return
        project.run.stage = "reviewing"
        project.run.current_requirement = criterion.id
        project.run.current_supplier = None
        try:
            payload = _payload(project, criterion)
        except ValueError as error:
            failure = TaskValidationError(str(error))
            failure.recoverable_for_item = True
            failure.response_failure_reason = "source_validation"
            raise failure from error
        if not project.suppliers:
            _review_required(
                project,
                store,
                criterion,
                "Es sind noch keine Lieferanten vorhanden.",
            )
            return
        resolve_issue(project, "scoring", "dependency:" + criterion.id)
        model_payload, instruction = _scoring_input(payload, runner.budget)
        response, _ = await runner.run(
            "criterion_scoring",
            instruction,
            model_payload,
            PointResponse,
            lambda value: _validate_proposals(value, payload),
        )
        runner.check_pause()
        # Re-read reviews after the await: a manual confirmation remains authoritative.
        known = {(s.supplier_id, s.criterion_id): s for s in matrix.scores}
        for proposal in response.scores:
            key = (proposal.supplier_id, criterion.id)
            if key in known and known[key].confirmed:
                continue
            known[key] = ScoreReview(
                supplier_id=proposal.supplier_id,
                criterion_id=criterion.id,
                points=proposal.points,
                rationale=proposal.rationale,
                confirmed=False,
                warnings=list(
                    dict.fromkeys(
                        [
                            *next(
                                supplier["data_gaps"]
                                for supplier in payload["suppliers"]
                                if supplier["supplier_id"] == proposal.supplier_id
                            ),
                            *[
                                notice["reason"]
                                for notice in payload["processing_notices"]
                                if not notice["supplier_id"]
                                or notice["supplier_id"] == proposal.supplier_id
                            ],
                            *proposal.warnings,
                        ]
                    )
                ),
            )
        matrix.scores = list(known.values())
        current_scores = [score for score in matrix.scores if score.criterion_id == criterion.id]
        numeric = [score.points for score in current_scores if score.points is not None]
        if numeric and not math.isclose(max(numeric), 10, abs_tol=1e-8):
            warning = (
                "Beibehaltene manuell bestätigte Punkte weichen von der neuen KI-Skala ab; "
                "die relative Bestwertung von 10 ist gemeinsam fachlich zu prüfen."
            )
            for score in current_scores:
                if warning not in score.warnings:
                    score.warnings.append(warning)
        prefix = f"Kriterium {criterion.position} ({criterion.title}): Punktvorschlag benötigt fachliche Prüfung."
        project.analysis.review_required = [
            m for m in project.analysis.review_required if not m.startswith(prefix)
        ]
        if any(s.points is None for s in response.scores):
            project.analysis.review_required.append(
                prefix + " Einzelne Lieferanten sind noch nicht bewertbar."
            )
        runner.save()

    valid = await runner.collect(
        candidates,
        score_criterion,
        phase="scoring",
        key=lambda c: c.id,
        target=lambda c: {"criterion_id": c.id},
    )
    valid_ids = {c.id for c, _ in valid}
    for criterion in candidates:
        if criterion.id not in valid_ids:
            issue = next(
                (
                    item
                    for item in open_issues(project, "scoring")
                    if item.criterion_id == criterion.id
                ),
                None,
            )
            _review_required(
                project,
                store,
                criterion,
                issue.reason if issue else "Es liegt kein gültiger Punktvorschlag vor.",
            )
    return True


async def propose_scores(project, client, store) -> bool:
    from .models import now
    from .pipeline_stages import run_stage
    from .prompt_registry import SYSTEM, SYSTEM_POLICY_VERSION, prompt_version
    from .scoring_defaults import fill_missing_rubrics, upgrade_default_rubrics
    from .work_pool import PauseRequested

    matrix = project.matrix
    if matrix is None:
        return True
    if _pause(project, store):
        return False
    criteria = [criterion.model_copy(deep=True) for criterion in matrix.criteria]
    changed = set(upgrade_default_rubrics(criteria)) | set(fill_missing_rubrics(criteria))
    advisory_ids = advisory_upgrade_ids(project)
    if changed or advisory_ids:
        reason = "Bewertungsregeln: fachliche Lücken als Hinweise weiterverarbeiten"
        if hasattr(store, "archive"):
            store.archive(project, reason)
        for identifier in advisory_ids:
            project.analysis.processing_issues[identifier].status = "warning"
        matrix.criteria = criteria
        matrix.revision += 1
        matrix.history.append({"revision": matrix.revision, "reason": reason})
        for score in matrix.scores:
            if score.criterion_id in changed:
                score.confirmed = False
        project.revision += 1
        project.history.append(
            {"revision": project.revision, "reason": reason, "created_at": now()}
        )
        store.save(project)
    runner = StructuredTaskRunner(project, client, store)
    inputs = [
        runner.model,
        runner.options,
        runner.budget.__dict__,
        SYSTEM,
        SYSTEM_POLICY_VERSION,
        prompt_version("criterion_scoring"),
        SCORE_INSTRUCTION,
        PointResponse.model_json_schema(),
        [c.model_dump(exclude={"source", "example", "position"}) for c in matrix.criteria],
        [r.model_dump() for r in project.requirements],
        [r.model_dump() for r in project.results],
        [s.model_dump() for s in project.suppliers],
        [d.model_dump() for d in project.documents if d.active],
        {k: v.model_dump() for k, v in project.analysis.document_plans.items()},
        project.analysis.requirement_context_ids,
        [i.model_dump() for i in open_issues(project) if i.phase != "scoring"],
        project.run.analysis_mode,
        SCORING_PAYLOAD_VERSION,
    ]
    try:
        return await run_stage(
            project,
            runner,
            "scoring",
            inputs,
            lambda: _propose_scores(project, client, store, runner),
            lambda: [s.model_dump() for s in matrix.scores],
        )
    except PauseRequested:
        runner.assert_current()
        project.run.status = "paused"
        runner.save()
        return False
