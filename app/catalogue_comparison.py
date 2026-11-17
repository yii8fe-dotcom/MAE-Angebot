"""Catalogue-only requirement packets, full supplier sources, packet-wise durable judgments."""

import json
from collections import Counter
from contextlib import contextmanager
from itertools import batched

from pydantic import ValidationError

from .budgeting import BudgetExceededError
from .comparison_sessions import SupplierConversation
from .diagnostics import record
from .document_structure import source_units
from .evidence_models import (
    ComparisonBatchResponse,
    ComparisonPacket,
    ComparisonPlan,
    ComparisonReceipt,
    ComparisonRow,
    ConditionResult,
    ConditionSpec,
)
from .models import Evidence, Result
from .processing_issues import issue_key, note_issue, open_issues, resolve_issue
from .prompt_registry import (
    COMPARE_BATCH,
    COMPARE_BATCH_RETRY,
    SYSTEM,
    prompt_version,
)
from .response_validation import json_content, validation_feedback
from .retrieval import fingerprint, model_source_fields, review_source_fingerprint
from .structured_tasks import ProviderTaskError, TaskValidationError
from .validation_feedback import invalid_field


def requirement_payload(requirement):
    # Deliberately exclude reference evidence, source blocks, rubric and weights.
    return requirement.model_dump(
        include={
            "id",
            "title",
            "text",
            "conditions",
            "priority",
            "comparison_uncertainty",
        }
    )


def offer_projection(documents):
    projection = []
    for document in documents:
        descriptions = {
            (s.parent_id, s.text) for s in document.sections if s.kind == "visual_description"
        }
        transcriptions = {}
        sections = []
        for section in document.sections:
            data = section.model_dump(
                exclude={"reader_metadata", "reading_attempts", "id", "label", "text"},
                exclude_defaults=True,
            )
            if document.images:
                transcriptions[section.id] = section.text
            for block in data.get("blocks", []):
                if block.get("type") == "visual_reading" and block.get("description"):
                    description = (section.id, block["description"])
                    if description in descriptions:
                        del block["description"]
                    descriptions.add(description)
            if "inline_offset" in section.reader_metadata:
                data["inline_offset"] = section.reader_metadata["inline_offset"]
            sections.append(
                {
                    "id": section.id,
                    "label": section.label,
                    "text": section.text,
                    **model_source_fields(data),
                }
            )
        images = []
        for image in document.images:
            extra = {}
            if image.transcription and image.transcription != transcriptions.get(image.section_id):
                extra["transcription"] = image.transcription
            if image.description and (image.section_id, image.description) not in descriptions:
                extra["description"] = image.description
            if extra or image.status != "completed":
                images.append(
                    {**image.model_dump(include={"id", "section_id", "status", "reason"}), **extra}
                )
        details = model_source_fields(
            {
                "format_definitions": document.structure_metadata,
                "images": images,
                "unprocessed_objects": document.unprocessed_objects,
                "import_warnings": document.warnings,
            }
        )
        if (
            not document.read_complete
            or document.unprocessed_objects
            or any(image.status != "completed" for image in document.images)
        ):
            details.update(
                read_complete=False,
                content_warning="The document package is incomplete. Assess available evidence and explicitly identify any limitations; do not infer missing content.",
            )
        projection.append(
            {"document_id": document.id, "name": document.name, "sections": sections, **details}
        )
    return projection


def plan_packets(project):
    if not project.requirements:
        return None
    titles = (
        {c.id: c.title for c in project.matrix.criteria}
        if project.matrix
        else {r.id: r.title for r in project.catalog_requirements}
    )
    groups = {key: [] for key in titles}
    unmapped = []
    for requirement in {r.id: r for r in project.requirements}.values():
        if requirement.criterion_ids:
            groups.setdefault(requirement.criterion_ids[0], []).append(requirement.id)
        else:
            unmapped.append(requirement.id)
    packets = [
        ComparisonPacket(
            id="packet-" + fingerprint(ids)[:24],
            topic=titles.get(key, key) if key else "Ohne Zuordnung",
            requirement_ids=list(ids),
        )
        for key, group in [*groups.items(), (None, unmapped)]
        for ids in batched(group, project.run.comparison_batch_size)
    ]
    return ComparisonPlan(
        fingerprint=fingerprint([p.model_dump() for p in packets]), packets=packets
    )


def _comparison_inputs(project, runner):
    instruction = fingerprint(
        [
            SYSTEM,
            COMPARE_BATCH,
            COMPARE_BATCH_RETRY,
            ComparisonBatchResponse.model_json_schema(),
            runner.model,
            runner.options,
        ]
    )
    # Bind the captured content independently of the compact prompt and reader telemetry.
    section_exclusions = {
        "reading_attempts": True,
        "reader_metadata": {
            "model",
            "reasoning_effort",
            "context_tier",
            "reading_fingerprint",
            "prompt_version",
            "prompt_sha256",
            "output_schema_sha256",
            "importer_version",
        },
    }
    versions = {
        d.id: fingerprint(
            [
                d.sha256,
                d.revision,
                d.read_complete,
                d.structure_metadata,
                d.unprocessed_objects,
                d.warnings,
                [s.model_dump(exclude=section_exclusions) for s in d.sections],
                [i.model_dump(exclude={"metadata", "fingerprint"}) for i in d.images],
            ]
        )
        for d in project.documents
        if d.active and d.kind == "offer"
    }
    suppliers = {
        s.id: fingerprint(
            [
                instruction,
                s.id,
                [(i, versions.get(i)) for i in sorted({s.document_id, *s.document_ids})],
            ]
        )
        for s in project.suppliers
    }
    return suppliers, {r.id: requirement_payload(r) for r in project.requirements}


class _ProviderOutage(Exception):
    """Internal stop signal after consecutive recoverable provider failures."""

    def __init__(self, error):
        super().__init__(str(error))
        self.error = error


def pair_key(supplier_id, requirement_id):
    return fingerprint([supplier_id, requirement_id])


def human_review(result):
    return bool(result.reviewed_at and result.reviewer.strip())


def current_human_review(project, result):
    """A human finding stays bound to unchanged factual sources, not to model or plan."""
    if not human_review(result) or not result.review_source_fingerprint:
        return False
    from .prompts import validate_assessment

    try:
        if result.review_source_fingerprint != review_source_fingerprint(
            project, result.requirement_id, result.supplier_id
        ):
            return False
        # Section IDs can change without a new file version (e.g. a newer Word
        # importer). The review's quotes must still exist in the current originals.
        validate_assessment(result, project, result.supplier_id)
    except (ValueError, StopIteration):
        return False
    return True


def output_receipt(result):
    return fingerprint(
        result.model_dump(
            include={"status", "rationale", "evidence", "clarification", "condition_results"}
        )
    )


def _field_error(identifier, field, rule, reason):
    return {"requirement_id": identifier, "field": list(field), "rule": rule, "reason": reason}


def validate_rows(job, expected, fragments):
    from .evidence_pipeline import _validate_packet

    errors, accepted = {}, {}
    if job.context_lost:
        job.response_failure_reason = "output_incomplete"
        return {}, {
            i: [
                _field_error(
                    i,
                    [],
                    "context_lost",
                    "The supplier context was compacted or truncated. Re-evaluate using the complete original package.",
                )
            ]
            for i in expected
        }
    try:
        value = json.loads(json_content(job.response_text))
        if (
            not isinstance(value, dict)
            or set(value) != {"results"}
            or not isinstance(value["results"], list)
        ):
            raise ValueError("Expected an object with only a results array.")
    except (ValueError, TypeError):
        job.response_failure_reason = "json_invalid"
        return {}, {
            i: [
                _field_error(
                    i,
                    ["results"],
                    "json_shape",
                    "Return a valid JSON object containing a results array, using the supplied schema.",
                )
            ]
            for i in expected
        }
    counts = Counter(
        r.get("requirement_id")
        for r in value["results"]
        if isinstance(r, dict) and isinstance(r.get("requirement_id"), str)
    )
    unexpected = [i for i in counts if i not in expected]
    if unexpected:
        # Unknown rows never become supplier judgments. They are an audit warning;
        # valid requested rows do not need to be generated again just to remove them.
        job.validation_feedback.append(
            _field_error(None, ["results"], "unknown_id", "Unrequested result IDs were discarded.")
        )
    for index, raw in enumerate(value["results"]):
        identifier = raw.get("requirement_id") if isinstance(raw, dict) else None
        if not isinstance(identifier, str) or identifier not in expected:
            continue
        if counts[identifier] > 1:
            errors[identifier] = [
                _field_error(
                    identifier,
                    ["results", index, "requirement_id"],
                    "duplicate_id",
                    "Return exactly one result for this ID.",
                )
            ]
            continue
        try:
            row = ComparisonRow.model_validate(raw)
            if not row.complete:
                raise invalid_field(
                    "Evaluate the whole requirement before setting complete=true.",
                    "complete",
                    rule="complete_required",
                )
            if row.status is None:
                if not row.requirement_issue.strip():
                    raise invalid_field(
                        "Explain the missing target meaning in requirement_issue, or use a comparison status.",
                        "requirement_issue",
                    )
                if row.evidence:
                    # Even an unclear requirement cannot carry fabricated citations.
                    from .retrieval import validate_citations

                    validate_citations(row.evidence, fragments)
            else:
                _validate_packet(row, fragments)
            accepted[identifier] = row
        except (ValidationError, ValueError) as error:
            if isinstance(error, ValidationError):
                job.response_failure_reason = "schema_invalid"
            details = (
                validation_feedback(error)
                if isinstance(error, ValidationError)
                else getattr(error, "validation_feedback", [])
            )
            errors[identifier] = [dict(d, requirement_id=identifier) for d in details] or [
                _field_error(
                    identifier,
                    ["results", index],
                    "row_schema",
                    "Match the supplied result schema and original offer citations.",
                )
            ]
    for identifier in expected - accepted.keys() - errors.keys():
        errors[identifier] = [
            _field_error(
                identifier,
                ["results"],
                "missing_id",
                "Return one complete result for this requested ID.",
            )
        ]
    return accepted, errors


def _apply_row(project, runner, supplier, requirement, row, job, identity):
    key = pair_key(supplier.id, requirement.id)
    assessment = row.model_dump(include={"status", "rationale", "evidence", "clarification"})
    uncertainty = "\n".join(
        dict.fromkeys(
            text.strip()
            for text in (requirement.comparison_uncertainty, row.requirement_issue)
            if text.strip()
        )
    )
    # An incompletely read supplier package is recorded once per supplier as a
    # processing note instead of being repeated in every single result.
    assessment["clarification"] = "\n".join(
        text
        for text in (
            row.clarification,
            "Ungeklärter Referenzkontext: " + uncertainty if uncertainty else "",
        )
        if text
    )
    # No supplier noncompliance is inferred from an unevaluable target. Keep the
    # model's explanation and original response while storing an explicit open result.
    if row.status is None:
        assessment["status"] = "not_evidenced"
    condition_id = requirement.id + ":whole"
    result = Result(
        **{k: v for k, v in assessment.items() if k != "evidence"},
        evidence=[Evidence(**e.model_dump()) for e in row.evidence],
        requirement_id=requirement.id,
        supplier_id=supplier.id,
        mode=project.run.mode or "copilot",
        model=runner.model,
        prompt_version=prompt_version("comparison_batch"),
        input_fingerprint=identity,
        condition_results=[ConditionResult(condition_id=condition_id, complete=True, **assessment)],
    )
    result.output_fingerprint = output_receipt(result)
    project.results.append(result)
    project.analysis.comparison_receipts[key] = ComparisonReceipt(
        input_fingerprint=identity,
        output_fingerprint=result.output_fingerprint,
        job_id=job.id,
    )
    project.analysis.condition_plans[requirement.id] = [
        ConditionSpec(
            id=condition_id,
            text=requirement.text,
            start=0,
            end=len(requirement.text),
        )
    ]
    if uncertainty:
        issue_id = note_issue(
            project,
            "comparison",
            key,
            warning=True,
            requirement_id=requirement.id,
            supplier_id=supplier.id,
            reason="Die Bewertung enthält ungeklärten Referenzkontext; der Vergleich wurde fortgesetzt.",
        )
        issue = project.analysis.processing_issues[issue_id]
        issue.validation_feedback = [
            _field_error(requirement.id, ["requirement_issue"], "unclear_requirement", uncertainty)
        ]
        issue.job_id = job.id
    else:
        resolve_issue(project, "comparison", key)


@contextmanager
def _packet_update(project, supplier_id, identifiers):
    # Only this synchronous publication can change these rows before the checkpoint.
    length = len(project.results)
    analysis = project.analysis
    previous = []
    for identifier in identifiers:
        key = pair_key(supplier_id, identifier)
        for mapping, entry in (
            (analysis.comparison_receipts, key),
            (analysis.condition_plans, identifier),
            (analysis.processing_issues, issue_key("comparison", key)),
        ):
            value = mapping.get(entry)
            if value is not None and mapping is analysis.processing_issues:
                value = value.model_copy()  # resolve_issue updates the status in place.
            previous.append((mapping, entry, value))
    try:
        yield
    except BaseException:
        del project.results[length:]
        for mapping, entry, value in previous:
            if value is None:
                mapping.pop(entry, None)
            else:
                mapping[entry] = value
        raise


async def compare_catalogue(project, runner, inputs=None):
    from .evidence_pipeline import supplier_documents

    project.run.stage = "comparing"
    plan = project.analysis.comparison_plan
    if plan is None:
        # Without a catalogue no model comparison keeps its provenance. Human findings
        # are bound to their sources, not to a plan, and are never discarded here.
        project.results = [r for r in project.results if human_review(r)]
        project.analysis.comparison_receipts = {}
        project.analysis.offers_complete = False
        runner.save()
        return True
    requirements = {r.id: r for r in project.requirements}
    supplier_fingerprints, payloads = inputs or _comparison_inputs(project, runner)
    # A restarted process never pretends an old SDK context is still available.
    for session in project.analysis.comparison_sessions.values():
        if session.status == "active":
            session.status, session.close_reason = "interrupted", "restart"
    runner.save()
    # Shared by all supplier workers: an outage affects every concurrent session.
    outage = {"failures": 0, "limit": max(project.run.text_concurrency, 3)}

    async def supplier_worker(supplier):
        dependency = "supplier:" + supplier.id

        def block_supplier(reason, *, warning=False):
            for result in list(project.results):
                if result.supplier_id == supplier.id:
                    project.results.remove(result)
                    project.analysis.comparison_receipts.pop(
                        pair_key(supplier.id, result.requirement_id), None
                    )
            note_issue(
                project,
                "comparison",
                dependency,
                blocked=not warning,
                warning=warning,
                supplier_id=supplier.id,
                reason=reason,
            )
            runner.save()

        try:
            documents = supplier_documents(project, supplier)
        except ValueError:
            known_ids = set(supplier.document_ids) | {supplier.document_id}
            invalid_sources = any(
                d.active and d.id in known_ids and d.kind != "offer" for d in project.documents
            )
            block_supplier(
                "Das aktive Lieferantenpaket enthält fremde Quellen."
                if invalid_sources
                else "Das aktive Lieferantenpaket fehlt; die Lieferantenbewertung bleibt offen.",
                warning=not invalid_sources,
            )
            return
        source_ids = {d.id for d in documents}
        missing = (set(supplier.document_ids) | {supplier.document_id}) - source_ids
        if missing or any(
            not d.read_complete
            or d.unprocessed_objects
            or any(i.status != "completed" for i in d.images)
            for d in documents
        ):
            note_issue(
                project,
                "comparison",
                dependency,
                warning=True,
                supplier_id=supplier.id,
                reason="Das Lieferantenpaket ist unvollständig erfasst. Die Bewertung verwendet die verfügbaren Originalinhalte; fehlende Inhalte bleiben ungeklärt.",
            )
        else:
            resolve_issue(project, "comparison", dependency)
        identity = supplier_fingerprints[supplier.id]
        fragments = [f for d in documents for f in source_units(d, {}).values()]
        if not any(f.text.strip() for f in fragments):
            reviewed = set()
            for result in list(project.results):
                if result.supplier_id == supplier.id:
                    if result.requirement_id in requirements and current_human_review(
                        project, result
                    ):
                        reviewed.add(result.requirement_id)
                        resolve_issue(
                            project, "comparison", pair_key(supplier.id, result.requirement_id)
                        )
                        continue
                    project.results.remove(result)
                    project.analysis.comparison_receipts.pop(
                        pair_key(supplier.id, result.requirement_id), None
                    )
            for requirement in requirements.values():
                if requirement.id in reviewed:
                    continue
                note_issue(
                    project,
                    "comparison",
                    pair_key(supplier.id, requirement.id),
                    warning=True,
                    supplier_id=supplier.id,
                    requirement_id=requirement.id,
                    reason="Keine lesbaren Angebotsinhalte vorhanden; diese Bewertung bleibt ohne erfundene Belege offen.",
                )
            runner.save()
            return
        valid = set()
        reviewed = set()

        def row_identity(identifier):
            return fingerprint([identity, payloads[identifier]])

        for result in list(project.results):
            if result.supplier_id != supplier.id:
                continue
            identifier = result.requirement_id
            if identifier in requirements and current_human_review(project, result):
                # The review route verified its quotes against the offer and reference;
                # unchanged sources keep them valid independent of model, prompt or plan.
                valid.add(identifier)
                reviewed.add(identifier)
                continue
            if identifier in requirements and human_review(result):
                warning = (
                    f"Fachliche Prüfung {identifier} / {supplier.id} bezieht sich auf "
                    "geänderte Quellen und wird durch einen neuen Vergleich ersetzt; "
                    "bitte erneut fachlich prüfen."
                )
                if warning not in project.analysis.warnings:
                    project.analysis.warnings.append(warning)
            receipt = project.analysis.comparison_receipts.get(pair_key(supplier.id, identifier))
            if (
                identifier in requirements
                and not human_review(result)
                and receipt
                and receipt.input_fingerprint == row_identity(identifier)
                and receipt.output_fingerprint == output_receipt(result)
            ):
                from .evidence_pipeline import _validate_packet

                try:
                    _validate_packet(result, fragments)
                except ValueError:
                    project.results.remove(result)
                    project.analysis.comparison_receipts.pop(
                        pair_key(supplier.id, identifier), None
                    )
                else:
                    valid.add(identifier)
            else:
                project.results.remove(result)
                project.analysis.comparison_receipts.pop(pair_key(supplier.id, identifier), None)
        # Also needed when every row is reused: the evidence sheet may open the session.
        projection = offer_projection(documents)
        if missing and projection:
            projection[0]["missing_document_ids"] = sorted(missing)
        conversation = SupplierConversation(runner, supplier.id, projection, identity)

        def fail(identifier, reason, *, job=None, errors=()):
            key = pair_key(supplier.id, identifier)
            issue_id = note_issue(
                project,
                "comparison",
                key,
                supplier_id=supplier.id,
                requirement_id=identifier,
                reason=reason,
            )
            issue = project.analysis.processing_issues[issue_id]
            issue.validation_feedback = list(errors)
            if job:
                issue.job_id = job.id
                issue.attempts += job.attempts

        def fail_packet(identifiers, reason):
            with _packet_update(project, supplier.id, identifiers):
                for identifier in identifiers:
                    fail(identifier, reason)
                runner.save()

        async def packet(identifiers, correction=False, errors=()):
            runner.check_pause()
            items = [payloads[i] for i in identifiers]
            rejected = {}

            def accept_response(job):
                nonlocal rejected
                runner.assert_current()
                accepted, rejected = validate_rows(job, set(identifiers), fragments)
                job.validation_feedback.extend(e for entries in rejected.values() for e in entries)
                job.result = {"results": [row.model_dump() for row in accepted.values()]}
                job.status = "failed" if rejected else "completed"
                if rejected:
                    job.error = "Einzelne Ergebniszeilen benötigen Korrektur."
                    job.response_failure_reason = job.response_failure_reason or "source_validation"
                    job.provider_error_category = "validation"
                    error = TaskValidationError(job.error)
                    error.validation_feedback = job.validation_feedback
                    record("validation.error", error=error)
                    record("job.error", error=error)
                with _packet_update(project, supplier.id, identifiers):
                    for identifier, row in accepted.items():
                        _apply_row(
                            project,
                            runner,
                            supplier,
                            requirements[identifier],
                            row,
                            job,
                            row_identity(identifier),
                        )
                    for identifier, entries in rejected.items():
                        fail(
                            identifier,
                            "Keine gültige Bewertung nach dem Korrekturversuch."
                            if correction
                            else "Bewertung benötigt einen Korrekturversuch.",
                            job=job,
                            errors=entries,
                        )
                    runner.publish_job(job.model_copy())
                if not rejected:
                    runner.used_jobs.append(job.id)
                    record("job.completed")

            try:
                job = await conversation.request(
                    items, correction=correction, errors=errors, on_response=accept_response
                )
            except BudgetExceededError:
                if len(identifiers) > 1:
                    middle = len(identifiers) // 2
                    await packet(identifiers[:middle], correction, errors)
                    await packet(identifiers[middle:], correction, errors)
                else:
                    fail_packet(
                        identifiers,
                        "Das vollständige Angebot und diese Anforderung passen nicht ins wirksame Budget.",
                    )
                return
            except ProviderTaskError as error:
                if not error.recoverable_for_item:
                    raise
                fail_packet(
                    identifiers, "Vergleich nach begrenzten Provider-Wiederholungen nicht möglich."
                )
                # Item recovery must not turn a provider outage into hours of retries
                # over every remaining packet of every supplier.
                outage["failures"] += 1
                if outage["failures"] >= outage["limit"]:
                    raise _ProviderOutage(error)
                return
            outage["failures"] = 0
            pending = [i for i in identifiers if i in rejected]
            if job.provider_output_incomplete and not job.context_lost and len(pending) > 1:
                # A truncated answer is an output-size limit, not a content error. The
                # same packet would be truncated again; repeat the open rows in halves.
                await conversation.close("output_incomplete")
                middle = len(pending) // 2
                await packet(pending[:middle], correction, errors)
                await packet(pending[middle:], correction, errors)
                return
            if job.context_lost:
                await conversation.close("context_lost", interrupted=True)
            if rejected and not correction:
                await packet(
                    pending,
                    True,
                    [e for entries in rejected.values() for e in entries],
                )

        def not_started(groups):
            answered = {r.requirement_id for r in project.results if r.supplier_id == supplier.id}
            for group in groups:
                for identifier in group.requirement_ids:
                    key = pair_key(supplier.id, identifier)
                    issue = project.analysis.processing_issues.get(issue_key("comparison", key))
                    if identifier in valid or identifier in answered:
                        continue
                    if issue and issue.status != "resolved":
                        continue
                    note_issue(
                        project,
                        "comparison",
                        key,
                        supplier_id=supplier.id,
                        requirement_id=identifier,
                        reason="Vergleich wegen wiederholter Providerfehler nicht gestartet.",
                    )
            runner.save()

        try:
            for index, group in enumerate(plan.packets):
                runner.check_pause()
                identifiers = []
                for identifier in group.requirement_ids:
                    if identifier in valid:
                        issue = project.analysis.processing_issues.get(
                            issue_key("comparison", pair_key(supplier.id, identifier))
                        )
                        if identifier in reviewed or not issue or issue.status != "warning":
                            resolve_issue(project, "comparison", pair_key(supplier.id, identifier))
                    else:
                        identifiers.append(identifier)
                if identifiers:
                    project.run.current_supplier = supplier.id
                    project.run.current_requirement = identifiers[0]
                    try:
                        await packet(identifiers)
                    except _ProviderOutage as stop:
                        not_started(plan.packets[index:])
                        raise ProviderTaskError(
                            "Der Vergleich wurde nach wiederholten Providerfehlern angehalten. "
                            + str(stop.error),
                            provider_failure_reason=stop.error.provider_failure_reason,
                            retry_exhaustion=stop.error.retry_exhaustion,
                        ) from None
            from .criterion_evidence import collect_criterion_evidence

            await collect_criterion_evidence(
                project, runner, supplier, documents, conversation, fragments
            )
        except BaseException:
            await conversation.close("interrupted", interrupted=True)
            raise
        else:
            await conversation.close()

    await runner.collect(
        project.suppliers,
        supplier_worker,
        phase="comparison",
        key=lambda s: "worker:" + s.id,
        target=lambda s: {"supplier_id": s.id},
    )
    project.analysis.offers_complete = not open_issues(project, "comparison")
    runner.save()
    return True


async def run_catalogue_comparison(project, runner, run_stage, dependencies):
    plan = plan_packets(project)
    project.analysis.planned_comparison_packets = (
        len(plan.packets) * len(project.suppliers) if plan else 0
    )

    async def publish_plan():
        runner.check_pause()
        project.run.stage = "comparison_planning"
        project.run.current_requirement = project.run.current_supplier = None
        project.analysis.comparison_plan = plan
        for issue in open_issues(project, "comparison_planning"):
            issue.status = "resolved"
        if plan is None:
            note_issue(
                project,
                "comparison_planning",
                "catalogue",
                warning=True,
                reason="Es liegt kein vergleichbarer Anforderungskatalog vor.",
            )
        return True

    if not await run_stage(
        project,
        runner,
        "comparison_planning",
        plan.fingerprint if plan else None,
        publish_plan,
        lambda: (
            project.analysis.comparison_plan.model_dump()
            if project.analysis.comparison_plan
            else None
        ),
        dependencies("criterion_mapping"),
    ):
        return False
    inputs = _comparison_inputs(project, runner)
    return await run_stage(
        project,
        runner,
        "comparison",
        [
            inputs,
            [current_human_review(project, r) for r in project.results if human_review(r)],
        ],
        lambda: compare_catalogue(project, runner, inputs),
        lambda: [
            [r.model_dump() for r in project.results],
            {k: r.model_dump() for k, r in project.analysis.comparison_receipts.items()},
        ],
        {
            "comparison_planning": fingerprint(
                project.analysis.stages["comparison_planning"].issue_ids
            )
        },
        completion_flag="offers_complete",
    )
