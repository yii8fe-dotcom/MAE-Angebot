"""Every quoted source must exist in the specification or the supplier's own offer.

Checks a judgment from any origin: a person's review, a chat change or a demo result.
"""

from app.domain.models import Assessment, Project


def normalized(text: str) -> str:
    return " ".join(text.split())


def verified_evidence(evidence_list, project: Project, supplier_id: str):
    """Every quote must stand in the specification or this supplier's offer.

    Returns the quotes from the offer. Raises ValueError for any other quote.
    """
    supplier = next(s for s in project.suppliers if s.id == supplier_id)
    allowed = {
        d.id: d
        for d in project.documents
        if d.active
        and (d.kind == "reference" or d.id in (supplier.document_ids or [supplier.document_id]))
    }
    offer_evidence = []
    for evidence in evidence_list:
        doc = allowed.get(evidence.document_id)
        section = (
            next((s for s in doc.sections if s.id == evidence.section_id), None) if doc else None
        )
        if not section or normalized(evidence.quote) not in normalized(section.text):
            raise ValueError(
                "Die Modellantwort enthält eine nicht verifizierbare Quellenstelle. Die Bewertung wurde nicht übernommen."
            )
        if doc.id in (supplier.document_ids or [supplier.document_id]):
            offer_evidence.append(evidence)
    return offer_evidence


def validate_assessment(assessment: Assessment, project: Project, supplier_id: str) -> Assessment:
    offer_evidence = verified_evidence(assessment.evidence, project, supplier_id)
    if assessment.status != "not_evidenced" and not offer_evidence:
        raise ValueError(
            "Für diese Bewertung fehlt ein verifizierbarer Beleg aus dem Lieferantenangebot."
        )
    if assessment.status == "contradictory" and len({e.quote for e in offer_evidence}) < 2:
        raise ValueError(
            "Eine widersprüchliche Bewertung benötigt mindestens zwei unterschiedliche Angebotsbelege."
        )
    return assessment
