"""Project mutations preserve their previous revision and invalidate only dependent work."""

from .models import now
from .retrieval import fingerprint


def editable(project):
    if project.run.status == "running":
        raise ValueError(
            "Bitte die laufende Analyse zuerst pausieren, bevor Sie Quellen oder Konfiguration ändern."
        )


def record_change(store, previous, updated, reason):
    # Route-level checks precede awaits and can race with another mutation. Compare
    # against the current object while holding the same reentrant lock as persistence.
    with store.lock:
        current = store.get(previous.id)
        if updated.id != previous.id or current.revision != previous.revision:
            raise ValueError("Der Vergleich wurde zwischenzeitlich geändert. Bitte neu laden.")
        editable(current)
        updated.revision = current.revision + 1
        updated.history.append(
            {"revision": updated.revision, "reason": reason, "created_at": now()}
        )
        if updated.matrix and current.matrix and updated.matrix.revision <= current.matrix.revision:
            updated.matrix.revision = current.matrix.revision + 1
            updated.matrix.history.append({"revision": updated.matrix.revision, "reason": reason})
        store.commit(current, updated, reason)
    return updated


def criteria_signature(matrix):
    return fingerprint(
        {
            "profile": matrix.profile_id,
            "criteria": [
                {
                    key: getattr(c, key)
                    for key in ("id", "title", "explanation", "active", "must", "group_id")
                }
                for c in matrix.criteria
            ],
            "mandatory": [m.model_dump(exclude={"source"}) for m in matrix.mandatory],
            "manual_requirements": [r.model_dump() for r in matrix.manual_requirements],
        }
    )


def invalidate(project, supplier_ids=None):
    """Keep completed evidence jobs; their content fingerprints decide safe reuse."""
    if supplier_ids is None:
        project.results = []
        project.analysis.reference_complete = False
    else:
        project.results = [r for r in project.results if r.supplier_id not in supplier_ids]
    project.analysis.offers_complete = False
    # Previous revision retains its failures. A changed source/catalog has new
    # processing units; stale issue keys must not block its independent successor.
    affected_documents = {
        identifier
        for supplier in project.suppliers
        if supplier_ids and supplier.id in supplier_ids
        for identifier in [supplier.document_id, *supplier.document_ids]
    }
    retired_documents = {document.id for document in project.documents if not document.active}
    for issue in project.analysis.processing_issues.values():
        if (
            supplier_ids is None
            or issue.supplier_id in supplier_ids
            or issue.document_id in affected_documents | retired_documents
            or issue.phase in {"claim_routing", "scoring"}
        ):
            issue.status = "resolved"
    project.run.status = "idle"
    project.run.error = None
    if project.matrix:
        # Relative rubric scores depend on the complete comparison cohort.
        for score in project.matrix.scores:
            score.confirmed = score.manual = False
        for review in project.matrix.mandatory_reviews:
            if supplier_ids is None or review.supplier_id in supplier_ids:
                review.confirmed = False


def supplier_document_ids(supplier):
    return set(supplier.document_ids or [supplier.document_id])
