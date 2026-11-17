"""Catalogue-only requirement packets, full supplier sources, row-wise durable judgments."""

import json
from collections import Counter

from pydantic import ValidationError

from .budgeting import BudgetExceededError
from .comparison_sessions import SupplierConversation
from .diagnostics import record
from .document_structure import source_units
from .evidence_models import (
    ComparisonBatchResponse,
    ComparisonPacket,
    ComparisonPlan,
    ComparisonPlanningResponse,
    ComparisonReceipt,
    ComparisonRow,
    ConditionResult,
    ConditionSpec,
)
from .model_view import (
    SECTION_ID_NOTE,
    alias_resolver,
    layout_hints,
    offer_section,
    resolve_citations,
    section_aliases,
)
from .models import Evidence, Result
from .processing_issues import issue_key, note_issue, open_issues, resolve_issue
from .prompt_registry import (
    COMPARE_BATCH,
    COMPARE_BATCH_LEGACY,
    COMPARE_BATCH_RETRY,
    COMPARISON_PLANNING,
    prompt_version,
)
from .response_validation import json_content, validation_feedback
from .retrieval import fingerprint, review_source_fingerprint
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
            "criterion_ids",
            "comparison_uncertainty",
        }
    )


def _images(document, aliases, keep=None):
    """Reading state per embedded image, without repeating its content.

    A completed reading already travels as sections: the transcription is the image
    section's text and the description its visual_description section. Only what is
    not in a section is listed: status, the reason an image stays unread, reading
    uncertainties and blank images.
    """
    return [
        {
            "section_id": aliases.get(i.section_id, i.section_id),
            "status": i.status,
            **({"reason": i.reason} if i.reason else {}),
            **({"uncertainties": i.uncertainties} if i.uncertainties else {}),
            **({"is_blank": True} if i.is_blank else {}),
        }
        for i in document.images
        if keep is None or i.section_id in keep
    ]


def offer_projection(documents):
    """Original order and text with short section aliases plus meaningful layout."""
    projected = []
    for d in documents:
        layout, aliases = layout_hints(d), section_aliases(d)
        projected.append(
            {
                "document_id": d.id,
                "name": d.name,
                "sha256": d.sha256,
                "revision": d.revision,
                "section_ids": SECTION_ID_NOTE,
                "sections": [
                    entry
                    for s in d.sections
                    if (entry := offer_section(s, aliases[s.id], layout.get(s.id)))
                ],
                "images": _images(d, aliases),
                "unprocessed_objects": d.unprocessed_objects,
                **(
                    {
                        "read_complete": False,
                        "content_warning": "The document package is incomplete. Assess available evidence and explicitly identify any limitations; do not infer missing content.",
                        "import_warnings": d.warnings,
                    }
                    if not d.read_complete
                    or d.unprocessed_objects
                    or any(i.status != "completed" for i in d.images)
                    else {}
                ),
            }
        )
    return projected


EXCERPT_NEIGHBOURS = 2
EXCERPT_NOTE = (
    "Offer excerpts: the sections cited by the completed requirement comparison for this "
    "criterion, up to two neighbouring sections each and the nearest preceding heading. The "
    "requirement comparison itself reviewed the complete offer documents."
)


def offer_excerpt_projection(documents, cited, neighbours=EXCERPT_NEIGHBOURS):
    """Cited offer sections with local context, in original order; text is unchanged."""
    projected = []
    for d in documents:
        layout = layout_hints(d)
        ids = [s.id for s in d.sections]
        position = {identifier: index for index, identifier in enumerate(ids)}
        keep = set()
        for document_id, section_id in cited:
            if document_id != d.id or section_id not in position:
                continue
            index = position[section_id]
            keep.update(range(max(0, index - neighbours), min(len(ids), index + neighbours + 1)))
            heading = next(
                (
                    j
                    for j in range(index - 1, -1, -1)
                    if layout.get(ids[j], {}).get("heading_level")
                ),
                None,
            )
            if heading is not None:
                keep.add(heading)
        if not keep:
            continue
        kept_ids = {ids[i] for i in keep}
        aliases = section_aliases(d)
        projected.append(
            {
                "document_id": d.id,
                "name": d.name,
                "sha256": d.sha256,
                "revision": d.revision,
                "excerpt": True,
                "omitted_sections": len(ids) - len(keep),
                "section_ids": SECTION_ID_NOTE,
                "sections": [
                    entry
                    for i in sorted(keep)
                    if (entry := offer_section(d.sections[i], aliases[ids[i]], layout.get(ids[i])))
                ],
                "images": _images(d, aliases, kept_ids),
            }
        )
    return projected


def validate_plan(response, requirements, batch_size):
    actual = [i for p in response.packets for i in p.requirement_ids]
    expected = [r.id for r in requirements]
    if len(actual) != len(set(actual)) or set(actual) != set(expected):
        raise invalid_field(
            "Assign every supplied requirement ID exactly once.", "packets", rule="exact_partition"
        )
    if any(len(p.requirement_ids) > batch_size for p in response.packets):
        raise invalid_field(
            f"A packet may contain at most {batch_size} requirements.",
            "packets",
            rule="packet_size",
        )


async def plan_packets(project, runner):
    project.run.stage = "comparison_planning"
    project.run.current_requirement = project.run.current_supplier = None
    runner.save()
    payload = {
        "requirements": [requirement_payload(r) for r in project.requirements],
        "criteria": [
            {"id": c.id, "title": c.title, "explanation": c.explanation}
            for c in project.matrix.criteria
            if c.active
        ]
        if project.matrix
        else [],
        "batch_size": project.run.comparison_batch_size,
    }
    identity = fingerprint(
        [
            runner.signature(
                "comparison_planning", COMPARISON_PLANNING, ComparisonPlanningResponse
            ),
            payload,
        ]
    )
    project.analysis.comparison_plan = None
    if not project.requirements:
        note_issue(
            project,
            "comparison_planning",
            "catalogue",
            warning=True,
            reason="Es liegt kein vergleichbarer Anforderungskatalog vor.",
        )
        runner.save()
        return True

    async def plan(_):
        return await runner.run(
            "comparison_planning",
            COMPARISON_PLANNING,
            payload,
            ComparisonPlanningResponse,
            lambda value: validate_plan(
                value, project.requirements, project.run.comparison_batch_size
            ),
        )

    valid = await runner.collect(["catalogue"], plan, phase="comparison_planning", key=str)
    if valid:
        response, job_id = valid[0][1]
        project.analysis.comparison_plan = ComparisonPlan(
            fingerprint=identity,
            job_id=job_id,
            packets=[
                ComparisonPacket(
                    id="packet-" + fingerprint([index, p.model_dump()])[:24], **p.model_dump()
                )
                for index, p in enumerate(response.packets)
            ],
        )
    runner.save()
    return True


def pair_key(supplier_id, requirement_id):
    return fingerprint([supplier_id, requirement_id])


def output_receipt(result):
    return fingerprint(
        result.model_dump(
            include={"status", "rationale", "evidence", "clarification", "condition_results"}
        )
    )


def _field_error(identifier, field, rule, reason):
    return {"requirement_id": identifier, "field": list(field), "rule": rule, "reason": reason}


def validate_rows(job, expected, fragments, resolver=None):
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
            if resolver and isinstance(raw, dict) and isinstance(raw.get("evidence"), list):
                resolve_citations(raw["evidence"], resolver)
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


def _publish_row(project, runner, supplier, requirement, row, job, identity, source_warning=""):
    key = pair_key(supplier.id, requirement.id)
    assessment = row.model_dump(include={"status", "rationale", "evidence", "clarification"})
    uncertainty = "\n".join(
        dict.fromkeys(
            text.strip()
            for text in (requirement.comparison_uncertainty, row.requirement_issue)
            if text.strip()
        )
    )
    assessment["clarification"] = "\n".join(
        text
        for text in (
            row.clarification,
            "Ungeklärter Referenzkontext: " + uncertainty if uncertainty else "",
            source_warning,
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
    old_results = project.results
    old_receipt = project.analysis.comparison_receipts.get(key)
    old_conditions = project.analysis.condition_plans.get(requirement.id)
    issue_id = issue_key("comparison", key)
    old_issue = project.analysis.processing_issues.get(issue_id)
    old_issue = old_issue.model_copy(deep=True) if old_issue else None
    project.results = [
        r for r in old_results if (r.supplier_id, r.requirement_id) != (supplier.id, requirement.id)
    ] + [result]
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
        note_issue(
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
    try:
        runner.save()
    except BaseException:
        project.results = old_results
        if old_receipt is None:
            project.analysis.comparison_receipts.pop(key, None)
        else:
            project.analysis.comparison_receipts[key] = old_receipt
        if old_conditions is None:
            project.analysis.condition_plans.pop(requirement.id, None)
        else:
            project.analysis.condition_plans[requirement.id] = old_conditions
        if old_issue is not None:
            project.analysis.processing_issues[issue_id] = old_issue
        else:
            project.analysis.processing_issues.pop(issue_id, None)
        raise


async def compare_catalogue(project, runner):
    from .evidence_pipeline import supplier_documents

    project.run.stage = "comparing"
    plan = project.analysis.comparison_plan
    if plan is None:
        # An unsuccessful new plan cannot lend old comparisons its provenance.
        project.results = []
        project.analysis.comparison_receipts = {}
        project.analysis.offers_complete = False
        runner.save()
        return True
    validate_plan(
        ComparisonPlanningResponse(complete=True, packets=plan.packets),
        project.requirements,
        project.run.comparison_batch_size,
    )
    project.analysis.planned_comparison_packets = len(plan.packets) * len(project.suppliers)
    requirements = {r.id: r for r in project.requirements}
    shared = [
        runner.signature("comparison_batch", COMPARE_BATCH, ComparisonBatchResponse),
        COMPARE_BATCH_RETRY,
        prompt_version("comparison_batch_correction"),
        project.run.comparison_policy,
        project.run.comparison_batch_size,
        project.run.comparison_session_limit,
        plan.model_dump(),
        [requirement_payload(r) for r in project.requirements],
        [
            [d.id, d.sha256, d.revision, d.importer_version]
            for d in project.documents
            if d.active and d.kind == "reference"
        ],
    ]
    # This policy change adds advisory handling; it does not invalidate an already
    # valid assessment of exactly the same requirement and original supplier text.
    # Reproduce only the immediately preceding prompt signature, preserving all
    # model, budget, schema, source, plan and output receipt checks below.
    legacy_signature = list(shared[0])
    legacy_signature[6:8] = ["comparison_batch:1", COMPARE_BATCH_LEGACY]
    legacy_shared = [legacy_signature, *shared[1:]]
    # A restarted process never pretends an old SDK context is still available.
    for session in project.analysis.comparison_sessions.values():
        if session.status == "active":
            session.status, session.close_reason = "interrupted", "restart"
    runner.save()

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
        source_warning = ""
        if missing or any(
            not d.read_complete
            or d.unprocessed_objects
            or any(i.status != "completed" for i in d.images)
            for d in documents
        ):
            source_warning = "Das Lieferantenpaket ist unvollständig erfasst. Die Bewertung verwendet die verfügbaren Originalinhalte; fehlende Inhalte bleiben ungeklärt."
            note_issue(
                project,
                "comparison",
                dependency,
                warning=True,
                supplier_id=supplier.id,
                reason=source_warning,
            )
        else:
            resolve_issue(project, "comparison", dependency)
        projection = offer_projection(documents)
        if missing and projection:
            projection[0]["missing_document_ids"] = sorted(missing)
        identity = fingerprint([shared, supplier.model_dump(), projection])
        legacy_identity = fingerprint([legacy_shared, supplier.model_dump(), projection])
        fragments = [f for d in documents for f in source_units(d, {}).values()]
        resolver = alias_resolver(documents)
        if not any(f.text.strip() for f in fragments):
            for result in list(project.results):
                if result.supplier_id == supplier.id:
                    project.results.remove(result)
                    project.analysis.comparison_receipts.pop(
                        pair_key(supplier.id, result.requirement_id), None
                    )
            for requirement in requirements.values():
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
        packet_ids = {i: p.id for p in plan.packets for i in p.requirement_ids}

        def row_identity(identifier):
            return fingerprint([identity, packet_ids[identifier], identifier])

        for result in list(project.results):
            if result.supplier_id != supplier.id:
                continue
            identifier = result.requirement_id
            receipt = project.analysis.comparison_receipts.get(pair_key(supplier.id, identifier))
            manual = bool(
                result.reviewed_at
                and result.reviewer.strip()
                and result.review_source_fingerprint
                == review_source_fingerprint(project, identifier, supplier.id)
            )
            if (
                identifier in requirements
                and receipt
                and receipt.input_fingerprint
                in {
                    row_identity(identifier),
                    fingerprint([legacy_identity, packet_ids[identifier], identifier]),
                }
                and (receipt.output_fingerprint == output_receipt(result) or manual)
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
        conversation = SupplierConversation(runner, supplier.id, projection, identity)

        def fail(identifier, reason, *, job=None, errors=(), blocked=False):
            key = pair_key(supplier.id, identifier)
            note_issue(
                project,
                "comparison",
                key,
                supplier_id=supplier.id,
                requirement_id=identifier,
                reason=reason,
                blocked=blocked,
            )
            issue = next(i for i in open_issues(project, "comparison") if i.unit_key == key)
            issue.validation_feedback = list(errors)
            if job:
                issue.job_id = job.id
                issue.attempts += job.attempts
            runner.save()

        async def packet(identifiers, correction=False, errors=()):
            runner.check_pause()
            items = [requirement_payload(requirements[i]) for i in identifiers]
            rejected = {}

            def accept_response(job):
                nonlocal rejected
                runner.assert_current()
                accepted, rejected = validate_rows(job, set(identifiers), fragments, resolver)
                for identifier, row in accepted.items():
                    _publish_row(
                        project,
                        runner,
                        supplier,
                        requirements[identifier],
                        row,
                        job,
                        row_identity(identifier),
                        source_warning,
                    )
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
                    for identifier, entries in rejected.items():
                        fail(
                            identifier,
                            "Keine gültige Bewertung nach dem Korrekturversuch."
                            if correction
                            else "Bewertung benötigt einen Korrekturversuch.",
                            job=job,
                            errors=entries,
                        )
                else:
                    runner.used_jobs.append(job.id)
                    record("job.completed")
                runner.publish_job(job.model_copy())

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
                    fail(
                        identifiers[0],
                        "Das vollständige Angebot und diese Anforderung passen nicht ins wirksame Budget.",
                    )
                return
            except ProviderTaskError as error:
                if not error.recoverable_for_item:
                    raise
                for identifier in identifiers:
                    fail(
                        identifier,
                        "Vergleich nach begrenzten Provider-Wiederholungen nicht möglich.",
                    )
                return
            if job.context_lost:
                await conversation.close("context_lost", interrupted=True)
            if rejected and not correction:
                await packet(
                    [i for i in identifiers if i in rejected],
                    True,
                    [e for entries in rejected.values() for e in entries],
                )

        try:
            for group in plan.packets:
                runner.check_pause()
                identifiers = []
                for identifier in group.requirement_ids:
                    if identifier in valid:
                        issue = project.analysis.processing_issues.get(
                            issue_key("comparison", pair_key(supplier.id, identifier))
                        )
                        if not issue or issue.status != "warning":
                            resolve_issue(project, "comparison", pair_key(supplier.id, identifier))
                    else:
                        identifiers.append(identifier)
                if identifiers:
                    project.run.current_supplier = supplier.id
                    project.run.current_requirement = identifiers[0]
                    await packet(identifiers)
                runner.save()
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
    if not await run_stage(
        project,
        runner,
        "comparison_planning",
        [
            runner.signature(
                "comparison_planning", COMPARISON_PLANNING, ComparisonPlanningResponse
            ),
            [requirement_payload(r) for r in project.requirements],
            project.run.comparison_batch_size,
            [c.model_dump() for c in project.matrix.criteria] if project.matrix else [],
        ],
        lambda: plan_packets(project, runner),
        lambda: (
            project.analysis.comparison_plan.model_dump()
            if project.analysis.comparison_plan
            else None
        ),
        dependencies("criterion_mapping"),
    ):
        return False
    return await run_stage(
        project,
        runner,
        "comparison",
        [
            runner.signature("comparison_batch", COMPARE_BATCH, ComparisonBatchResponse),
            COMPARE_BATCH_RETRY,
            project.run.comparison_policy,
            project.run.comparison_batch_size,
            project.run.comparison_session_limit,
            [requirement_payload(r) for r in project.requirements],
            [s.model_dump() for s in project.suppliers],
            [d.model_dump() for d in project.documents if d.active],
        ],
        lambda: compare_catalogue(project, runner),
        lambda: [
            [r.model_dump() for r in project.results],
            {k: r.model_dump() for k, r in project.analysis.comparison_receipts.items()},
        ],
        dependencies("comparison_planning", "criterion_mapping", "reference_extraction"),
    )
