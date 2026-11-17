"""Rubric-based comparative point proposals, independent of weighting scenarios."""

import math

from pydantic import BaseModel, ConfigDict, Field

from .budgeting import BudgetExceededError
from .document_structure import expand_context, source_units
from .matrix_models import ScoreReview
from .processing_issues import note_issue, open_issues, resolve_issue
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
    # Whole points as in the customer's evaluation template (06_Evaluation).
    points: int | None = Field(default=None, ge=0, le=10)
    rationale: RequiredText
    warnings: list[RequiredText] = Field(default_factory=list)


MAX_SCORE_WARNINGS = 2


def fixed_by_user(score) -> bool:
    """A confirmed or manually corrected value is kept when points are assigned again."""
    return (score.confirmed or score.manual) and score.points is not None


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
    label = f"Kriterium {criterion.position} ({criterion.title}): Punkte konnten nicht automatisch ermittelt werden."
    message = f"{label} {reason}"
    if message not in project.analysis.review_required:
        project.analysis.review_required.append(message)
    known = {(s.supplier_id, s.criterion_id): s for s in project.matrix.scores}
    for supplier in project.suppliers:
        key = (supplier.id, criterion.id)
        if key not in known or not fixed_by_user(known[key]):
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
    from .catalogue_comparison import offer_projection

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
                "section_id": section.id,
                "label": section.label,
                "text": section.text,
            }
            if not batched:
                sources[key].update(
                    revision=document.revision, sha256=document.sha256, kind=document.kind
                )
            values.append(
                citation.model_dump(
                    exclude={"quote"} if batched and citation.quote == section.text else set()
                )
            )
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
    supplier_information = {}
    for supplier in sorted(project.suppliers, key=lambda s: s.id):
        offer_ids = set(supplier.document_ids) | {supplier.document_id}
        allowed = (set() if batched else reference_ids) | {
            i for i in offer_ids if i in documents and documents[i].kind == "offer"
        }
        offered_documents = [
            d for d in documents.values() if d.id in offer_ids and d.kind == "offer"
        ]
        gaps = []
        if not relevant and not batched:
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
        for requirement in relevant:
            if requirement.comparison_uncertainty and not batched:
                gaps.append(f"Referenz {requirement.id}: {requirement.comparison_uncertainty}")
            result = judgments.get((supplier.id, requirement.id))
            if result is None:
                gaps.append(
                    f"Anforderung {requirement.id}: Angebotsvergleich noch nicht vorhanden."
                )
                results.append({"requirement_id": requirement.id, "status": "not_processed"})
                continue
            # A human review may legitimately quote the reference specification; the
            # batched model packets stay restricted to the original offer.
            result_sources = allowed | reference_ids if result.reviewed_at else allowed
            quoted = evidence(result.evidence, result_sources)
            if not batched and result.status in ("not_evidenced", "contradictory"):
                label = "nicht belegt" if result.status == "not_evidenced" else "widersprüchlich"
                gaps.append(f"Anforderung {requirement.id}: bisheriger Befund {label}.")
            if (quoted or not batched) and not any(c["document_id"] in offer_ids for c in quoted):
                gaps.append(f"Anforderung {requirement.id}: bisher kein Angebotszitat zugeordnet.")
            finding = {
                "requirement_id": requirement.id,
                "status": result.status,
                "rationale": result.rationale,
                "clarification": result.clarification,
                "evidence": quoted,
            }
            if batched:
                conditions = _distinct_conditions(result)
                if conditions:
                    finding["condition_results"] = [
                        {
                            **c.model_dump(exclude={"evidence"}),
                            "evidence": evidence(c.evidence, result_sources),
                        }
                        for c in conditions
                    ]
            else:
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
                finding["condition_results"] = [c.model_dump() for c in result.condition_results]
            results.append(finding)
        fixed = next(
            (
                s
                for s in (project.matrix.scores if project.matrix else [])
                if s.supplier_id == supplier.id
                and s.criterion_id == criterion.id
                and fixed_by_user(s)
            ),
            None,
        )
        information = {"name": supplier.name}
        if supplier.internal_notes.strip():
            information["internal_information"] = supplier.internal_notes.strip()
        if batched:
            supplier_information[supplier.id] = information
            extra = {}
            if not relevant:
                sheet = project.analysis.criterion_evidence.get(supplier.id)
                extra["criterion_evidence"] = [
                    {"fact": e.fact, "evidence": evidence(e.evidence, allowed)}
                    for e in (sheet.entries if sheet else [])
                    if e.criterion_id == criterion.id
                ]
                if not extra["criterion_evidence"]:
                    gaps.append("Für dieses Kriterium liegt kein geprüfter Belegblatt-Eintrag vor.")
        else:
            extra = {
                **information,
                "documents": offer_projection(offered_documents),
                "unavailable_document_ids": sorted(offer_ids - available_ids),
            }
        suppliers.append(
            {
                "supplier_id": supplier.id,
                **extra,
                **({"fixed_points": fixed.points} if fixed else {}),
                "evidence_available": any(
                    section.text.strip() for d in offered_documents for section in d.sections
                ),
                "data_gaps": list(dict.fromkeys(gaps)),
                "results": results,
            }
        )
    if not batched:
        _include_context(project, relevant, documents, sources)
    return {
        **(
            {"supplier_information": supplier_information, "rubric": criterion.rubric}
            if batched
            else {}
        ),
        "processing_notices": [
            {
                "phase": issue.phase,
                "requirement_id": issue.requirement_id,
                "supplier_id": issue.supplier_id,
                "reason": issue.reason,
            }
            for issue in open_issues(project, include_warnings=True)
            if issue.phase != "scoring"
            and (issue.phase != "criterion_evidence" or (batched and not relevant))
            and (
                issue.phase != "comparison"
                or issue.requirement_id is None
                or issue.requirement_id in identifiers
            )
        ],
        "criterion": {
            "id": criterion.id,
            "title": criterion.title,
            "explanation": criterion.explanation,
            **({} if batched else {"rubric": criterion.rubric}),
        },
        "requirements": reqs,
        "suppliers": suppliers,
        "source_fragments": [sources[key] for key in sorted(sources)],
    }


def _distinct_conditions(result):
    conditions = result.condition_results
    if len(conditions) == 1:
        whole = conditions[0]
        fields = {"status", "rationale", "clarification", "evidence"}
        if (
            whole.complete
            and whole.condition_id == result.requirement_id + ":whole"
            and whole.model_dump(include=fields) == result.model_dump(include=fields)
        ):
            return []
    return conditions


def _include_context(project, relevant, documents, sources):
    context_ids = set(project.analysis.global_reference_fragment_ids)
    context_ids.update(
        i for r in relevant for i in project.analysis.requirement_context_ids.get(r.id, [])
    )
    selected = []
    for document in documents.values():
        plan = project.analysis.document_plans.get(document.id)
        for fragment in source_units(document, plan.spans if plan else {}).values():
            if (document.id, fragment.section_id) in sources or fragment.id in context_ids:
                selected.append(fragment)
    for fragment in expand_context(project, selected):
        document = documents[fragment.document_id]
        section = next(s for s in document.sections if s.id == fragment.section_id)
        sources[(document.id, section.id)] = {
            **fragment.model_dump(),
            "text": section.text,
            "revision": document.revision,
            "sha256": document.sha256,
            "reader_metadata": section.reader_metadata,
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
    fixed = {
        s["supplier_id"]: s["fixed_points"]
        for s in payload["suppliers"]
        if s.get("fixed_points") is not None
    }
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
        if expected[score.supplier_id] and score.points is None:
            raise invalid_field(
                "Jeder Lieferant mit lesbarem Angebot erhält eine Punktzahl.",
                "scores",
                index,
                "points",
                rule="score_every_offer",
                model_reason="This supplier has a readable original offer. Return whole points 0-10: equivalent or undifferentiated solutions receive equal points, an undescribed property earns no advantage. Do not return null.",
            )
    # The row as it will be stored: user-fixed values replace the model's values.
    numeric = [
        fixed.get(s.supplier_id, s.points)
        for s in response.scores
        if fixed.get(s.supplier_id, s.points) is not None
    ]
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


def _warn_missing_ten(scores):
    numeric = [score.points for score in scores if score.points is not None]
    warning = "Keine 10 in diesem Kriterium: die beste Lösung muss 10 Punkte erhalten."
    if numeric and not math.isclose(max(numeric), 10, abs_tol=1e-8):
        for score in scores:
            if warning not in score.warnings:
                score.warnings.append(warning)
    else:
        for score in scores:
            if warning in score.warnings:
                score.warnings.remove(warning)


async def _propose_scores(project, client, store, runner) -> bool:
    """Run cached jobs only for active criteria with an explicit scoring rubric."""
    matrix = project.matrix
    project.analysis.review_required = []
    candidates = [c for c in matrix.criteria if c.active and c.rubric.strip()]
    if not candidates:
        return True

    async def score_criterion(criterion):
        runner.check_pause()
        current_scores = [s for s in matrix.scores if s.criterion_id == criterion.id]
        fixed = {s.supplier_id for s in current_scores if fixed_by_user(s)}
        if project.suppliers and fixed == {s.id for s in project.suppliers}:
            _warn_missing_ten(current_scores)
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
            failure.response_failure_reason = "invalid_scoring_input"
            raise failure from error
        if not project.suppliers:
            reason = "Es sind noch keine Lieferanten vorhanden."
            note_issue(
                project,
                "scoring",
                "dependency:" + criterion.id,
                blocked=True,
                criterion_id=criterion.id,
                reason=reason,
            )
            _review_required(project, store, criterion, reason)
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
            if key in known and fixed_by_user(known[key]):
                continue
            # Only the model's own material notes reach the matrix. Routine data
            # gaps informed the assessment; repeating them per cell floods the output.
            # An open cell keeps the concrete reason why it could not be scored.
            gaps = (
                next(
                    s["data_gaps"]
                    for s in payload["suppliers"]
                    if s["supplier_id"] == proposal.supplier_id
                )
                if proposal.points is None
                else []
            )
            known[key] = ScoreReview(
                supplier_id=proposal.supplier_id,
                criterion_id=criterion.id,
                points=proposal.points,
                rationale=proposal.rationale,
                confirmed=False,
                warnings=list(dict.fromkeys(w.strip() for w in [*proposal.warnings, *gaps]))[
                    :MAX_SCORE_WARNINGS
                ],
            )
        matrix.scores = list(known.values())
        current_scores = [score for score in matrix.scores if score.criterion_id == criterion.id]
        _warn_missing_ten(current_scores)
        if any(known[s.supplier_id, criterion.id].points is None for s in response.scores):
            reason = "Für einzelne Lieferanten liegt kein lesbares Angebot vor."
            note_issue(
                project,
                "scoring",
                "dependency:" + criterion.id,
                blocked=True,
                criterion_id=criterion.id,
                reason=reason,
            )
            project.analysis.review_required.append(
                f"Kriterium {criterion.position} ({criterion.title}): {reason}"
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
    from .scoring_defaults import (
        BEST_TEN_SCORING_RUBRIC,
        fill_missing_rubrics,
        upgrade_default_rubrics,
    )
    from .work_pool import PauseRequested

    matrix = project.matrix
    if matrix is None:
        project.analysis.review_required = []
        return True
    if _pause(project, store):
        return False
    criteria = [criterion.model_copy(deep=True) for criterion in matrix.criteria]
    # Moving the existing best-ten rules into the instruction is an editorial change.
    keep_reviews = {c.id for c in criteria if c.rubric == BEST_TEN_SCORING_RUBRIC}
    changed = set(upgrade_default_rubrics(criteria)) | set(fill_missing_rubrics(criteria))
    if changed:
        reason = "Standardregeln für die Punktevergabe aktualisiert"
        if hasattr(store, "archive"):
            store.archive(project, reason)
        matrix.criteria = criteria
        matrix.revision += 1
        matrix.history.append({"revision": matrix.revision, "reason": reason})
        invalidated = changed - keep_reviews
        for score in matrix.scores:
            if score.criterion_id in invalidated:
                score.confirmed = score.manual = False
        project.revision += 1
        project.history.append(
            {"revision": project.revision, "reason": reason, "created_at": now()}
        )
        store.save(project)
    runner = StructuredTaskRunner(project, client, store)
    inputs = [
        runner.model,
        runner.options,
        runner.budget.settings,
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
        project.run.analysis_mode,
        SCORING_PAYLOAD_VERSION,
    ]
    try:
        if project.run.analysis_mode == "catalogue_batched":
            from .criterion_evidence import ensure_criterion_evidence

            await ensure_criterion_evidence(project, runner)
            inputs.append(
                {k: v.model_dump() for k, v in project.analysis.criterion_evidence.items()}
            )
        inputs.append(
            [
                i.model_dump()
                for i in open_issues(project, include_warnings=True)
                if i.phase != "scoring"
            ]
        )
        completed = await run_stage(
            project,
            runner,
            "scoring",
            inputs,
            lambda: _propose_scores(project, client, store, runner),
            lambda: [[s.model_dump() for s in matrix.scores], project.analysis.review_required],
        )
        if completed and project.analysis.scores_outdated:
            # The points now reflect the current notes and documents.
            project.analysis.scores_outdated = []
            runner.save()
        return completed
    except PauseRequested:
        runner.assert_current()
        project.run.status = "paused"
        runner.save()
        return False
