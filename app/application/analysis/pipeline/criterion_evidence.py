"""Offer facts for active criteria without a requirement comparison of their own."""

import json

from app.application.analysis.pipeline.document_structure import source_units
from app.application.analysis.pipeline.offer_parts import PartBudget, offer_projection, plan_offer
from app.application.analysis.pipeline.pipeline_common import supplier_documents
from app.application.analysis.processing_issues import note_issue, resolve_issue
from app.application.analysis.prompts.prompt_registry import CRITERION_EVIDENCE, PART_EVIDENCE
from app.application.analysis.retrieval import validate_citations
from app.application.analysis.tasks.comparison_sessions import (
    OfferBudgetExceeded,
    SupplierConversation,
)
from app.application.analysis.tasks.structured_tasks import ProviderTaskError
from app.domain.evidence_models import (
    CriterionEvidenceEntry,
    CriterionEvidenceResponse,
    CriterionEvidenceSheet,
)
from app.infrastructure.budgeting import BudgetExceededError
from app.infrastructure.diagnostics.diagnostics import record
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.response_validation import json_content, response_shape

NO_STATEMENT = "Keine Aussage im Angebot"
PART_SILENT = "Keine Aussage in diesem Teil"


def unmapped_criteria(project):
    if project.matrix is None:
        return []
    mapped = {i for r in project.requirements for i in r.criterion_ids}
    return [
        c.model_dump(include={"id", "title", "explanation"})
        for c in project.matrix.criteria
        if c.active and not c.requirement_ids and c.id not in mapped
    ]


def _validated_entries(job, criteria, fragments, silent):
    if job.context_lost:
        return [], "Beim Belegblatt-Auftrag ging der vollständige Angebotskontext verloren."
    try:
        value = json.loads(json_content(job.response_text))
    except ValueError:
        value = None
    # Extra top-level fields (e.g. "complete") carry no evidence and are ignored.
    if not isinstance(value, dict) or not isinstance(value.get("entries"), list):
        record("validation.response_shape", kind=job.kind, **response_shape(job.response_text))
        return [], "Das Belegblatt enthält keine lesbare Ergebnisliste."
    expected = {c["id"] for c in criteria}
    accepted = []
    for raw in value["entries"]:
        try:
            entry = CriterionEvidenceEntry.model_validate(raw)
            if entry.criterion_id not in expected:
                continue
            if entry.fact in (PART_SILENT, NO_STATEMENT):
                if entry.fact != silent or entry.evidence or job.provider_output_incomplete:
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
    missing = expected - {e.criterion_id for e in entries}
    if missing:
        return entries, "Im Belegblatt fehlen gültige Einträge für: " + ", ".join(sorted(missing))
    return entries, ""


def sheet_task(criteria, part):
    silent = PART_SILENT if part else NO_STATEMENT
    return (
        "criterion_part_evidence" if part else "criterion_evidence",
        PART_EVIDENCE if part else CRITERION_EVIDENCE,
        {"criteria": criteria},
        CriterionEvidenceResponse,
        {"entries": [{"criterion_id": c["id"], "fact": silent, "evidence": []} for c in criteria]},
    )


async def _read_sheet(session, criteria, fragments):
    if not any(f.text.strip() for f in fragments):
        return None, [], "Für das Belegblatt liegt kein lesbares Angebot vor."
    try:
        job = await session.request_task(*sheet_task(criteria, session.part))
    except OfferBudgetExceeded:
        raise
    except BudgetExceededError:
        return (
            None,
            [],
            "Das vollständige Angebot und der Belegblatt-Auftrag passen nicht ins Budget.",
        )
    except ProviderTaskError:
        return None, [], "Der Belegblatt-Auftrag für diesen Lieferanten ist fehlgeschlagen."
    entries, warning = _validated_entries(
        job, criteria, fragments, PART_SILENT if session.part else NO_STATEMENT
    )
    return job, entries, warning


def sheet_identity(runner, supplier, documents, projection, criteria):
    return fingerprint(
        [
            supplier.id,
            [[d.id, d.sha256, d.revision] for d in documents],
            projection,
            criteria,
            runner.signature("criterion_evidence", CRITERION_EVIDENCE, CriterionEvidenceResponse),
        ]
    )


async def save_sheet(runner, session, criteria, fragments, sheets, key, identity):
    prior = sheets.get(key)
    if (
        prior
        and prior.input_fingerprint == identity
        and (prior.failed_run_id == runner.run_id or (prior.entries and not prior.failed_run_id))
    ):
        return prior
    runner.check_pause()
    job, entries, warning = await _read_sheet(session, criteria, fragments)
    runner.assert_current()
    sheet = CriterionEvidenceSheet(
        input_fingerprint=identity,
        entries=entries,
        warning=warning,
        failed_run_id=runner.run_id if not entries or (session.part and warning) else None,
    )
    sheets[key] = sheet
    if job:
        job.result = {"entries": [e.model_dump() for e in entries]}
        job.status = "completed" if entries else "failed"
        job.error = warning or None
        runner.publish_job(job)
        if entries:
            runner.used_jobs.append(job.id)
    else:
        runner.save()
    return sheet


def sheet_notice(project, supplier, warning, job_id=None):
    if warning:
        key = note_issue(
            project,
            "criterion_evidence",
            supplier.id,
            warning=True,
            supplier_id=supplier.id,
            reason=warning,
        )
        project.analysis.processing_issues[key].job_id = job_id
    else:
        resolve_issue(project, "criterion_evidence", supplier.id)


def failed_sheet_plan(runner, supplier, identity, reason, job_id):
    warning = "Belegblatt ohne gültigen Angebotsteilplan: " + reason
    runner.project.analysis.criterion_evidence[supplier.id] = CriterionEvidenceSheet(
        input_fingerprint=identity, entries=[], warning=warning, failed_run_id=runner.run_id
    )
    sheet_notice(runner.project, supplier, warning, job_id)


def sheet_receipts(sheets):
    return {label: fingerprint(sheet.model_dump()) for label, sheet in sheets.items()}


def part_sheet_identity(runner, part, criteria):
    return fingerprint(
        [
            part.identity,
            criteria,
            runner.signature("criterion_part_evidence", PART_EVIDENCE, CriterionEvidenceResponse),
        ]
    )


async def read_part_sheet(runner, supplier, session, part, criteria):
    sheets = runner.project.analysis.criterion_part_evidence.setdefault(supplier.id, {})
    return await save_sheet(
        runner,
        session,
        criteria,
        part.fragments,
        sheets,
        part.label,
        part_sheet_identity(runner, part, criteria),
    )


def joined_identity(runner, identity):
    return fingerprint(
        [
            identity,
            runner.signature("criterion_part_evidence", PART_EVIDENCE, CriterionEvidenceResponse),
        ]
    )


def join_sheets(runner, supplier, parts, criteria, identity, plan_job_id):
    project = runner.project
    sheets = project.analysis.criterion_part_evidence[supplier.id]
    expected = {p.label: part_sheet_identity(runner, p, criteria) for p in parts}
    for label in sheets.keys() - expected.keys():
        del sheets[label]
    current = [
        sheets[k]
        for k, value in expected.items()
        if k in sheets and sheets[k].input_fingerprint == value
    ]
    entries = [e for s in current for e in s.entries if e.evidence]
    supported = {e.criterion_id for e in entries}
    for criterion in criteria:
        key = criterion["id"]
        if (
            key not in supported
            and len(current) == len(parts)
            and all(
                not s.warning
                and any(e.criterion_id == key and e.fact == PART_SILENT for e in s.entries)
                for s in current
            )
        ):
            entries.append(CriterionEvidenceEntry(criterion_id=key, fact=NO_STATEMENT, evidence=[]))
    warning = next((s.warning for s in current if s.warning), "")
    if len(current) < len(parts):
        warning = "Das Belegblatt ist für einzelne Angebotsteile noch offen."
    project.analysis.criterion_evidence[supplier.id] = CriterionEvidenceSheet(
        entries=entries,
        input_fingerprint=joined_identity(runner, identity),
        warning=warning,
        part_receipts=sheet_receipts(sheets),
        plan_job_id=plan_job_id,
        failed_run_id=runner.run_id if warning else None,
    )
    sheet_notice(project, supplier, warning)
    runner.save()


async def collect_criterion_evidence(
    project, runner, supplier, documents, conversation=None, fragments=None
):
    criteria = unmapped_criteria(project)
    sheets = project.analysis.criterion_evidence
    if not criteria:
        sheets.pop(supplier.id, None)
        project.analysis.criterion_part_evidence.pop(supplier.id, None)
        resolve_issue(project, "criterion_evidence", supplier.id)
        return
    projection = conversation.documents if conversation else offer_projection(documents)
    if not conversation:
        missing = (set(supplier.document_ids) | {supplier.document_id}) - {d.id for d in documents}
        if missing and projection:
            projection[0]["missing_document_ids"] = sorted(missing)
    identity = sheet_identity(runner, supplier, documents, projection, criteria)
    prior = sheets.get(supplier.id)
    local_sheets = project.analysis.criterion_part_evidence.get(supplier.id, {})
    previous_identity = (
        joined_identity(runner, identity) if prior and prior.plan_job_id else identity
    )
    if (
        prior
        and prior.input_fingerprint == previous_identity
        and ((prior.entries and not prior.failed_run_id) or prior.failed_run_id == runner.run_id)
        and (not prior.plan_job_id or prior.part_receipts == sheet_receipts(local_sheets))
    ):
        if {entry.criterion_id for entry in prior.entries} == {c["id"] for c in criteria}:
            resolve_issue(project, "criterion_evidence", supplier.id)
        return
    sheets.pop(supplier.id, None)
    if fragments is None:
        fragments = [f for d in documents for f in source_units(d).values()]
    session = conversation or SupplierConversation(runner, supplier.id, projection, identity)
    partition = project.analysis.offer_partitions.get(supplier.id)
    reuse_partition = (
        not conversation
        and project.requirements
        and partition
        and partition.source_fingerprint == fingerprint(projection)
    )
    preferred = (
        partition.plan_job_id
        if reuse_partition
        else (prior.plan_job_id if prior and prior.input_fingerprint == previous_identity else None)
    )
    try:
        if not preferred:
            try:
                sheet = await save_sheet(
                    runner, session, criteria, fragments, sheets, supplier.id, identity
                )
            except OfferBudgetExceeded:
                pass
            else:
                job_id = (
                    session.receipt.job_ids[-1]
                    if session.receipt and session.receipt.job_ids
                    else None
                )
                sheet_notice(project, supplier, sheet.warning, job_id)
                runner.save()
                return
        task = sheet_task(criteria, True)
        try:
            budget = PartBudget(runner, supplier)
            budget.add(lambda trial: trial.task_prompt(*task, True))
            parts, job_id = await plan_offer(
                runner,
                supplier,
                documents,
                projection,
                budget,
                preferred=preferred,
            )
        except ValueError as error:
            if not (
                isinstance(error, BudgetExceededError)
                or getattr(error, "recoverable_for_item", False)
            ):
                raise
            runner.allow_retry_on_resume(error)
            job_id = getattr(error, "_response_job_id", None)
            job = project.analysis.jobs.get(job_id)
            reason = (
                job.validation_feedback[0]["reason"]
                if job and job.validation_feedback
                else str(error)
            )
            failed_sheet_plan(runner, supplier, identity, reason, job_id)
            runner.save()
            return
        for part in parts:
            local = SupplierConversation(
                runner, supplier.id, part.documents, part.identity, part=part.label
            )
            try:
                await read_part_sheet(runner, supplier, local, part, criteria)
            finally:
                await local.close()
        join_sheets(runner, supplier, parts, criteria, identity, job_id)
    finally:
        if not conversation:
            await session.close()


async def ensure_criterion_evidence(project, runner):
    """Also cover saved comparison stages from older projects and an empty catalogue."""
    if not unmapped_criteria(project) and not project.analysis.criterion_evidence:
        return

    async def ensure(supplier):
        try:
            documents = supplier_documents(project, supplier)
        except ValueError:
            documents = []
        await collect_criterion_evidence(project, runner, supplier, documents)

    await runner.map(project.suppliers, ensure)
