"""Project mutations preserve their previous revision and invalidate only dependent work."""

from app.domain.models import Requirement, now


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


def _criteria(matrix):
    return {
        c.id: c.model_dump(
            include={"title", "explanation", "example", "active", "must", "group_id"}
        )
        for c in matrix.criteria
    }


def _targets(matrix):
    return {
        **{r.id: (r.title, r.text, r.priority) for r in matrix.manual_requirements},
        **{"mandatory:" + m.id: m.title for m in matrix.mandatory if m.active},
    }


def update_matrix_dependencies(project, previous):
    """Invalidate materialized judgments only when their own matrix target changes."""
    from app.application.analysis.pipeline.catalogue_comparison import pair_key
    from app.application.analysis.pipeline.evidence_pipeline import MANUAL_SOURCE

    matrix = project.matrix
    criteria_changed = matrix.profile_id != previous.profile_id or _criteria(matrix) != _criteria(
        previous
    )
    old, new = _targets(previous), _targets(matrix)
    changed = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
    old_links = {r.id: r.criterion_ids for r in previous.manual_requirements}
    links = {r.id: r.criterion_ids for r in matrix.manual_requirements}
    affected_scores = {
        criterion
        for key in old_links.keys() | links.keys()
        if key in changed or old_links.get(key) != links.get(key)
        for criterion in [*old_links.get(key, []), *links.get(key, [])]
    }
    project.requirements = [r for r in project.requirements if r.id not in changed]
    for r in project.requirements:
        if r.id in links:
            r.criterion_ids = links[r.id].copy()
        elif criteria_changed:
            r.criterion_ids = []
    project.requirements.extend(
        Requirement(**r.model_dump(), source=MANUAL_SOURCE, original_source=MANUAL_SOURCE)
        for r in matrix.manual_requirements
        if r.id in changed
    )
    for c in matrix.criteria:
        c.requirement_ids = [r.id for r in project.requirements if c.id in r.criterion_ids]
    if not (changed or criteria_changed or old_links != links):
        return False
    analysis = project.analysis
    if criteria_changed:
        analysis.mappings.clear()
        analysis.unassigned_requirement_ids.clear()
        for requirement in analysis.requirements:
            requirement.criterion_ids = []
    if changed:
        project.results = [r for r in project.results if r.requirement_id not in changed]
        for key in changed:
            analysis.condition_plans.pop(key, None)
            for supplier in project.suppliers:
                analysis.comparison_receipts.pop(pair_key(supplier.id, key), None)
        analysis.offers_complete = False
    matrix.scores = [
        s for s in matrix.scores if not criteria_changed and s.criterion_id not in affected_scores
    ]
    for review in matrix.mandatory_reviews:
        if (
            criteria_changed
            or "mandatory:" + review.mandatory_id in changed
            or review.mandatory_id in affected_scores
        ):
            review.confirmed = False
    for issue in analysis.processing_issues.values():
        if (
            issue.requirement_id in changed
            or issue.phase == "criterion_mapping"
            and criteria_changed
            or issue.phase == "scoring"
            and (criteria_changed or issue.criterion_id in affected_scores)
        ):
            issue.status = "resolved"
    project.run.status = "idle"
    project.run.error = None
    return True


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
