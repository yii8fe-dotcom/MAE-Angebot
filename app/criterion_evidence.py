"""Offer facts for active criteria without a requirement comparison of their own."""

import json

from .budgeting import BudgetExceededError
from .comparison_sessions import SupplierConversation
from .document_structure import source_units
from .evidence_models import (
    CriterionEvidenceEntry,
    CriterionEvidenceResponse,
    CriterionEvidenceSheet,
)
from .processing_issues import note_issue, resolve_issue
from .prompt_registry import CRITERION_EVIDENCE
from .response_validation import json_content
from .retrieval import fingerprint, validate_citations
from .structured_tasks import ProviderTaskError

NO_STATEMENT = "Keine Aussage im Angebot"


def unmapped_criteria(project):
    if project.matrix is None:
        return []
    mapped = {i for r in project.requirements for i in r.criterion_ids}
    return [
        c.model_dump(include={"id", "title", "explanation"})
        for c in project.matrix.criteria
        if c.active and not c.requirement_ids and c.id not in mapped
    ]


def _validated_entries(job, criteria, fragments):
    if job.context_lost:
        return [], "Beim Belegblatt-Auftrag ging der vollständige Angebotskontext verloren."
    try:
        value = json.loads(json_content(job.response_text))
    except ValueError:
        value = None
    if (
        not isinstance(value, dict)
        or set(value) != {"entries"}
        or not isinstance(value["entries"], list)
    ):
        return [], "Das Belegblatt enthält keine lesbare Ergebnisliste."
    expected = {c["id"] for c in criteria}
    accepted = []
    for raw in value["entries"]:
        try:
            entry = CriterionEvidenceEntry.model_validate(raw)
            if entry.criterion_id not in expected:
                continue
            if entry.fact == NO_STATEMENT:
                if entry.evidence or job.provider_output_incomplete:
                    continue
            elif not entry.evidence:
                continue
            validate_citations(entry.evidence, fragments)
        except ValueError:
            continue
        accepted.append(entry)
    # A cited fact supersedes a simultaneous assertion that the offer is silent.
    supported = {e.criterion_id for e in accepted if e.evidence}
    entries = [e for e in accepted if e.evidence or e.criterion_id not in supported]
    if (
        job.provider_output_incomplete
        or len(entries) != len(value["entries"])
        or {e.criterion_id for e in entries} != expected
    ):
        return (
            entries,
            "Im Belegblatt fehlen gültige Einträge oder einzelne Angaben wurden verworfen.",
        )
    return entries, ""


async def _read_sheet(session, criteria, fragments):
    if not any(f.text.strip() for f in fragments):
        return None, [], "Für das Belegblatt liegt kein lesbares Angebot vor."
    try:
        job = await session.request_task(
            "criterion_evidence",
            CRITERION_EVIDENCE,
            {"criteria": criteria},
            CriterionEvidenceResponse,
            {
                "entries": [
                    {"criterion_id": c["id"], "fact": NO_STATEMENT, "evidence": []}
                    for c in criteria
                ]
            },
        )
    except BudgetExceededError:
        return (
            None,
            [],
            "Das vollständige Angebot und der Belegblatt-Auftrag passen nicht ins Budget.",
        )
    except ProviderTaskError:
        return None, [], "Der Belegblatt-Auftrag für diesen Lieferanten ist fehlgeschlagen."
    entries, warning = _validated_entries(job, criteria, fragments)
    return job, entries, warning


async def collect_criterion_evidence(
    project, runner, supplier, documents, conversation=None, fragments=None
):
    from .catalogue_comparison import offer_projection

    criteria = unmapped_criteria(project)
    sheets = project.analysis.criterion_evidence
    kind = "criterion_evidence"
    if not criteria:
        sheets.pop(supplier.id, None)
        resolve_issue(project, kind, supplier.id)
        return
    if conversation:
        projection = conversation.documents
    else:
        projection = offer_projection(documents)
        missing = (set(supplier.document_ids) | {supplier.document_id}) - {d.id for d in documents}
        if missing and projection:
            projection[0]["missing_document_ids"] = sorted(missing)
    identity = fingerprint(
        [
            supplier.id,
            [[d.id, d.sha256, d.revision] for d in documents],
            projection,
            criteria,
            runner.signature(kind, CRITERION_EVIDENCE, CriterionEvidenceResponse),
        ]
    )
    prior = sheets.get(supplier.id)
    if (
        prior
        and prior.input_fingerprint == identity
        and (prior.entries or (not conversation and prior.failed_run_id == runner.run_id))
    ):
        return
    runner.check_pause()
    if fragments is None:
        fragments = [f for d in documents for f in source_units(d).values()]
    session = conversation or SupplierConversation(runner, supplier.id, projection, identity)
    try:
        job, entries, warning = await _read_sheet(session, criteria, fragments)
        runner.assert_current()
        sheets[supplier.id] = CriterionEvidenceSheet(
            input_fingerprint=identity,
            entries=entries,
            failed_run_id=None if entries else runner.run_id,
        )
        if warning:
            issue_id = note_issue(
                project, kind, supplier.id, warning=True, supplier_id=supplier.id, reason=warning
            )
            if job:
                project.analysis.processing_issues[issue_id].job_id = job.id
        else:
            resolve_issue(project, kind, supplier.id)
        if job:
            job.result = {"entries": [e.model_dump() for e in entries]}
            job.status = "completed" if entries else "failed"
            job.error = warning or None
            runner.publish_job(job)
            if entries:
                runner.used_jobs.append(job.id)
        else:
            runner.save()
    finally:
        if not conversation:
            await session.close()


async def ensure_criterion_evidence(project, runner):
    """Also cover saved comparison stages from older projects and an empty catalogue."""
    from .evidence_pipeline import supplier_documents

    if not unmapped_criteria(project) and not project.analysis.criterion_evidence:
        return

    async def ensure(supplier):
        try:
            documents = supplier_documents(project, supplier)
        except ValueError:
            documents = []
        await collect_criterion_evidence(project, runner, supplier, documents)

    await runner.map(project.suppliers, ensure)
