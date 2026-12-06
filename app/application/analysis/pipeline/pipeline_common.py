"""Helpers shared by the pipeline stages; they import no stage themselves.

Stages used to import these back from evidence_pipeline inside their functions,
which tied every stage into one import cycle with the coordinator.
"""

from app.application.analysis.retrieval import unique_citations, validate_citations
from app.domain.evidence_models import CoverageRecord
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.validation_feedback import invalid_field


def is_active(document):
    return getattr(document, "active", True)


def supplier_documents(project, supplier):
    identifiers = set(getattr(supplier, "document_ids", []))
    if supplier.document_id:
        identifiers.add(supplier.document_id)
    documents = [d for d in project.documents if is_active(d) and d.id in identifiers]
    if not documents or any(d.kind != "offer" for d in documents):
        raise ValueError("Das aktive Lieferantenpaket fehlt oder enthält kein Angebotsdokument.")
    return documents


def check_pause(project, store):
    if project.run.pause_requested:
        project.run.status = "paused"
        store.save(project)
        return True
    return False


def requirement_facts(requirement):
    # Only factual requirements, never weights, rubric scores or ranking state.
    return {
        key: getattr(requirement, key, "")
        for key in ("id", "title", "text", "conditions", "priority", "source")
    }


def record_coverage(project, store, fragment, phase, job_id, requirement_id=None, supplier_id=None):
    key = fingerprint([phase, fragment.id, requirement_id, supplier_id, job_id])
    if key in project.analysis.coverage and project.analysis.coverage[key].complete:
        return
    project.analysis.coverage[key] = CoverageRecord(
        document_id=fragment.document_id,
        section_id=fragment.section_id,
        fragment_id=fragment.id,
        start=fragment.start,
        end=fragment.end,
        phase=phase,
        job_id=job_id,
        requirement_id=requirement_id,
        supplier_id=supplier_id,
        complete=True,
    )


def validate_packet(result, fragments):
    validate_citations(result.evidence, fragments)
    offered = unique_citations(
        [
            e
            for e in result.evidence
            if any(f.document_id == e.document_id and f.kind == "offer" for f in fragments)
        ]
    )
    if result.status != "not_evidenced" and not offered:
        raise invalid_field(
            "Für dieses Urteil fehlt ein Angebotsbeleg aus dem Quellenpaket.",
            "evidence",
            rule="offer_evidence_required",
            model_reason="This judgment requires original offer evidence from the supplied source package.",
        )
    if result.status == "contradictory" and len(offered) < 2:
        raise invalid_field(
            "Widersprüchliche Bewertung benötigt zwei unterschiedliche Angebotsbelege.",
            "evidence",
            rule="distinct_contradictory_offer_evidence",
            model_reason="A contradictory judgment requires two distinct original offer citations.",
        )
