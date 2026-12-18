"""Complete decision and evidence worksheets; narrative overflow is preserved in parts."""

import json

from app.domain.decision import calculate_decision
from app.domain.model_policy import role_choice
from app.domain.models import LABELS
from app.domain.requirement_order import display_order, results_in_display_order
from app.domain.scoring_defaults import DEFAULT_RUBRIC_VERSION, DEFAULT_SCORING_RUBRIC


def rubric_label(criterion):
    """The unchanged application rule is named once; its wording is in the versions sheet."""
    if (
        criterion.rubric == DEFAULT_SCORING_RUBRIC
        and criterion.rubric_default_version == DEFAULT_RUBRIC_VERSION
    ):
        return f"Standardregel {DEFAULT_RUBRIC_VERSION}"
    return criterion.rubric


def repeats_result(result, condition):
    """A single whole-requirement condition that only restates its result."""
    return (
        len(result.condition_results) == 1
        and condition.condition_id.endswith(":whole")
        and condition.status == result.status
        and condition.rationale == result.rationale
        and condition.clarification == result.clarification
        and [e.model_dump() for e in condition.evidence]
        == [e.model_dump() for e in result.evidence]
    )


ELIGIBILITY_LABELS = {
    "eligible": "Zugelassen",
    "flagged": "Zugelassen · Muss-Hinweis",
    "excluded": "Ausgeschlossen",
    "unclear": "Ungeklärt",
}


def append_matrix_sheets(book, project, write, style):
    matrix = project.matrix
    if not matrix:
        return
    ordered_results = results_in_display_order(project)
    summary = calculate_decision(
        matrix,
        project.suppliers,
        project.results,
        project.requirements,
        processing_issues=tuple(project.analysis.processing_issues.values()),
        scores_outdated=project.analysis.scores_outdated,
    )
    scenario = next(s for s in matrix.scenarios if s.id == summary.scenario_id)
    decision = book.create_sheet("Entscheidung")
    decision.append(
        [
            "Lieferant",
            "Zulässigkeit",
            "Punkte (max. 1000)",
            "Malus (Anteil)",
            "Technischer Rang",
            "Vollständig bewertet",
            "Hinweise",
            "Bewerteter Gewichtsanteil",
            "Punkte auf gemeinsamer Vergleichsbasis",
            "Gemeinsamer Gewichtsanteil",
            "Vorläufig",
        ]
    )
    for row in summary.rows:
        write(
            decision,
            [
                row.name,
                ELIGIBILITY_LABELS.get(row.eligibility, row.eligibility),
                row.score,
                row.malus,
                row.rank,
                row.ready,
                "\n".join(row.warnings),
                row.scoring_coverage,
                row.ranking_score,
                summary.comparison_coverage if row.ranking_score is not None else None,
                row.provisional,
            ],
        )
    write(
        decision,
        [
            "Vergleich",
            "Vollständig bewertet" if summary.complete else "Vorläufig – Bewertung unvollständig",
            None,
            None,
            None,
            None,
            "\n".join(summary.warnings),
            None,
            None,
            summary.comparison_coverage,
            summary.provisional,
        ],
    )
    style(decision, [28, 22, 22, 18, 22, 24, 90, 26, 36, 26, 16])
    criteria = book.create_sheet("Kriterien und Beiträge")
    criteria.append(
        [
            "Profil",
            "Gruppe",
            "Kriterium-ID",
            "Titel",
            "Erklärung",
            "Beispiel (keine Evidenz)",
            "Bewertungsregel",
            "Lieferant",
            "Hauptgewicht",
            "Untergewicht",
            "Effektives Gewicht",
            "Einzelbefunde",
            "Punkte",
            "Gewichteter Beitrag",
            "Punkte bestätigt",
            "Punktebegründung",
            "Excel-Quellen",
        ]
    )
    scores = {(s.supplier_id, s.criterion_id): s for s in matrix.scores}
    for criterion in matrix.criteria:
        for index, row in enumerate(summary.rows):
            first = index == 0
            contribution = next(
                (c for c in row.contributions if c.criterion_id == criterion.id), None
            )
            requirement_ids = {
                r.id for r in project.requirements if criterion.id in r.criterion_ids
            } | set(criterion.requirement_ids)
            statuses = [
                f"{r.requirement_id}: {LABELS[r.status]}"
                for r in ordered_results
                if r.supplier_id == row.supplier_id and r.requirement_id in requirement_ids
            ]
            review = scores.get((row.supplier_id, criterion.id))
            write(
                criteria,
                [
                    matrix.profile_id,
                    criterion.group_id,
                    criterion.id,
                    criterion.title,
                    criterion.explanation if first else "",
                    criterion.example if first else "",
                    rubric_label(criterion) if first else "",
                    row.name,
                    scenario.main.get(criterion.group_id),
                    scenario.sub.get(criterion.id),
                    contribution.weight if contribution else None,
                    "\n".join(statuses) or "Noch nicht geprüft",
                    contribution.points if contribution else None,
                    contribution.contribution if contribution else None,
                    review.confirmed if review else False,
                    review.explanation if review else "",
                    "\n".join(f"{s.sheet}!{s.cell}" for s in criterion.source) if first else "",
                ],
            )
    style(criteria, [22, 18, 25, 38, 75, 60, 70, 26, 18, 18, 20, 65, 12, 22, 22, 70, 55])
    weights = book.create_sheet("Gewichtungsszenarien")
    weights.append(
        [
            "Szenario-ID",
            "Name",
            "Aktiv",
            "Modus",
            "Gruppe",
            "Hauptgewicht",
            "Kriterium-ID",
            "Untergewicht",
            "Regeln",
        ]
    )
    for weight in matrix.scenarios:
        for criterion in matrix.criteria:
            write(
                weights,
                [
                    weight.id,
                    weight.name,
                    weight.id == matrix.active_scenario_id,
                    weight.mode,
                    criterion.group_id,
                    weight.main.get(criterion.group_id),
                    criterion.id,
                    weight.sub.get(criterion.id),
                    json.dumps(weight.rules.model_dump(), ensure_ascii=False),
                ],
            )
    style(weights, [35, 30, 12, 15, 18, 20, 28, 20, 80])
    gates = book.create_sheet("Muss-Prüfungen")
    gates.append(["Lieferant", "Muss-ID", "Titel", "Status", "Bestätigt", "Begründung"])
    titles = {m.id: m.title for m in matrix.mandatory} | {c.id: c.title for c in matrix.criteria}
    suppliers = {s.id: s.name for s in project.suppliers}
    for review in matrix.mandatory_reviews:
        write(
            gates,
            [
                suppliers.get(review.supplier_id, review.supplier_id),
                review.mandatory_id,
                titles.get(review.mandatory_id, ""),
                review.status,
                review.confirmed,
                review.rationale,
            ],
        )
    style(gates, [28, 28, 65, 22, 16, 90])
    if matrix.manual_requirements:
        manual = book.create_sheet("Manuelle Anforderungen")
        manual.append(["ID", "Titel", "Anforderung", "Priorität", "Kriterienzuordnung", "Ursprung"])
        inherited = set()
        if matrix.standard_snapshot:
            extra = matrix.standard_snapshot.additions.get(matrix.profile_id)
            inherited = {r.id for r in extra.requirements} if extra else set()
        for requirement in matrix.manual_requirements:
            write(
                manual,
                [
                    requirement.id,
                    requirement.title,
                    requirement.text,
                    requirement.priority,
                    "; ".join(requirement.criterion_ids),
                    f"Standardversion {matrix.standard_snapshot.revision}"
                    if requirement.id in inherited
                    else "Projekteigene Anforderung",
                ],
            )
        style(manual, [30, 40, 100, 16, 45, 30])
    provenance = book.create_sheet("Vorlagenquellen")
    provenance.append(
        [
            "Datei",
            "SHA-256",
            "Blatt",
            "Zelle",
            "Originalwert",
            "Formel (nicht ausgeführt)",
            "Gespeicherter Cachewert",
        ]
    )
    for source in matrix.template.provenance:
        write(
            provenance,
            [
                matrix.template.filename,
                matrix.template.sha256,
                source.sheet,
                source.cell,
                source.value,
                source.formula,
                source.cached_value,
            ],
        )
    if matrix.standard_snapshot:
        write(
            provenance,
            [
                matrix.template.filename,
                matrix.template.sha256,
                "Standardversion",
                "",
                matrix.standard_snapshot.revision,
                "",
                "",
            ],
        )
    style(provenance, [50, 70, 32, 18, 70, 95, 70])


def append_evidence_sheets(book, project, write, style):
    evidence = book.create_sheet("Einzelne Quellenbelege")
    evidence.append(
        [
            "Anforderung",
            "Lieferant",
            "Dokument-ID",
            "Dokument",
            "Revision",
            "Abschnitt",
            "Wörtlicher Beleg",
            "Prüfende Person",
            "Geprüft am",
        ]
    )
    docs = {d.id: d for d in project.documents}
    for result in results_in_display_order(project):
        for item in result.evidence:
            document = docs.get(item.document_id)
            write(
                evidence,
                [
                    result.requirement_id,
                    result.supplier_id,
                    item.document_id,
                    document.name if document else "",
                    document.revision if document else "",
                    item.section_id,
                    item.quote,
                    result.reviewer,
                    result.reviewed_at,
                ],
            )
    style(evidence, [28, 28, 28, 45, 12, 28, 100, 28, 28])
    reference = book.create_sheet("Referenzanforderungen")
    reference.append(
        [
            "ID",
            "Titel",
            "Anforderung",
            "Bedingungen",
            "Priorität",
            "Kriterienzuordnungen",
            "Originalquelle",
            "Referenzbelege",
        ]
    )
    for requirement in display_order(project):
        write(
            reference,
            [
                requirement.id,
                requirement.title,
                requirement.text,
                requirement.conditions,
                requirement.priority,
                ", ".join(requirement.criterion_ids),
                requirement.source,
                json.dumps([e.model_dump() for e in requirement.evidence], ensure_ascii=False),
            ],
        )
    style(reference, [28, 40, 100, 75, 15, 55, 65, 100])
    coverage = book.create_sheet("Bearbeitungsabdeckung")
    coverage.append(
        [
            "Dokument",
            "Abschnitt",
            "Fragment",
            "Von (Zeichen)",
            "Bis (exklusiv)",
            "Phase",
            "Anforderung",
            "Lieferant",
            "Vollständig verarbeitet",
            "Auftrag",
        ]
    )
    for record in project.analysis.coverage.values():
        write(
            coverage,
            [
                record.document_id,
                record.section_id,
                record.fragment_id,
                record.start,
                record.end,
                record.phase,
                record.requirement_id,
                record.supplier_id,
                record.complete,
                record.job_id,
            ],
        )
    style(coverage, [28, 22, 36, 18, 18, 18, 28, 28, 24, 80])
    versions = book.create_sheet("Versionen und offene Punkte")
    versions.append(["Art", "Kennung", "Wert / Hinweis"])
    write(versions, ["Projektversion", project.id, project.revision])
    write(versions, ["Analysepipeline", project.analysis.version, project.analysis.fingerprint])
    if project.run.analysis_mode == "catalogue_batched":
        from app.domain.project_view import comparison_progress

        write(
            versions,
            [
                "Vergleichskonfiguration",
                project.run.comparison_policy,
                json.dumps(
                    {
                        "batch_size": project.run.comparison_batch_size,
                        "session_requirement_limit": project.run.comparison_session_limit,
                    }
                ),
            ],
        )
        write(
            versions,
            [
                "Vergleichsfortschritt",
                "Aufrufe dieser Ausführung; Bewertungen insgesamt",
                json.dumps(comparison_progress(project), ensure_ascii=False),
            ],
        )
        plan = project.analysis.comparison_plan
        if plan:
            for packet in plan.packets:
                write(
                    versions,
                    [
                        "Vergleichspaket",
                        packet.id,
                        json.dumps(packet.model_dump(), ensure_ascii=False),
                    ],
                )
        for session in project.analysis.comparison_sessions.values():
            write(
                versions,
                [
                    "Lieferanten-Session",
                    session.id,
                    json.dumps(session.model_dump(), ensure_ascii=False),
                ],
            )
        for job in project.analysis.jobs.values():
            if job.session_id:
                write(
                    versions,
                    [
                        "Session-Aufruf",
                        job.id,
                        json.dumps(
                            job.model_dump(
                                include={
                                    "session_id",
                                    "session_call_index",
                                    "history_fingerprint",
                                    "requirement_ids",
                                    "is_correction",
                                    "reported_model",
                                    "reported_reasoning_effort",
                                    "cache_read_tokens",
                                    "cache_write_tokens",
                                    "input_tokens",
                                    "output_tokens",
                                    "reasoning_tokens",
                                    "context_lost",
                                }
                            ),
                            ensure_ascii=False,
                        ),
                    ],
                )
    write(versions, ["Modell", project.run.model, project.run.reader_model])
    write(
        versions,
        [
            "Effort (Prüfung / Bilder)",
            project.run.reasoning_effort or "Modellstandard",
            project.run.reader_reasoning_effort or "Modellstandard",
        ],
    )
    write(
        versions,
        [
            "Kontextstufe (Prüfung / Bilder)",
            project.run.context_tier,
            project.run.reader_context_tier,
        ],
    )
    write(versions, ["Modellbudget", project.run.context_tokens, project.run.limits_source])
    for label, requested, effective in (
        (
            "Eingabetoken angefordert / wirksam",
            project.run.requested_input_tokens,
            project.run.job_input_tokens,
        ),
        (
            "Antworttoken angefordert / wirksam",
            project.run.requested_output_tokens
            if project.run.requested_output_tokens is not None
            else "Providermaximum",
            project.run.output_tokens,
        ),
        ("Kontextreserve", "Token", project.run.context_reserve_tokens),
        (
            "Providerlimit Eingabe / Ausgabe",
            project.run.provider_input_tokens,
            project.run.provider_output_tokens,
        ),
    ):
        write(versions, [label, requested, effective])
    for document in project.documents:
        write(versions, ["Dokumenterfassung", document.id, document.importer_version])
        for image in document.images:
            write(
                versions,
                ["Word-Bildherkunft", image.id, json.dumps(image.model_dump(), ensure_ascii=False)],
            )
        for obj in document.unprocessed_objects:
            write(
                versions, ["Unerfasstes Objekt", document.id, json.dumps(obj, ensure_ascii=False)]
            )
        plan = project.analysis.document_plans.get(document.id)
        if plan:
            write(versions, ["Dokumentstruktur", document.id, plan.fingerprint])
            write(
                versions,
                [
                    "Strukturquellen",
                    document.id,
                    json.dumps(
                        {
                            "element_fingerprint": plan.element_fingerprint,
                            "spans": plan.spans,
                            "jobs": plan.jobs,
                            "global_context_ids": plan.global_context_ids,
                            "uncertainties": plan.uncertainties,
                        },
                        ensure_ascii=False,
                    ),
                ],
            )
            for group in plan.groups:
                write(
                    versions,
                    [
                        "Themenblock",
                        document.id,
                        json.dumps(group.model_dump(), ensure_ascii=False),
                    ],
                )
    for event in project.history:
        write(versions, ["Änderung", event.get("revision"), json.dumps(event, ensure_ascii=False)])
    # Warnings, open points and unassigned IDs are listed once, in the "Warnungen" sheet.
    if project.matrix:
        for warning in project.matrix.template.warnings:
            write(versions, ["Vorlagenhinweis", project.matrix.template.id, warning])
    style(versions, [32, 75, 110])
    gaps = book.create_sheet("Verarbeitungslücken")
    gaps.append(
        [
            "ID",
            "Phase",
            "Arbeitseinheit",
            "Status",
            "Dokument",
            "Anforderung",
            "Lieferant",
            "Kriterium",
            "Grund",
            "Versuche",
            "Auftrag",
            "Abhängigkeiten",
            "Prüfhinweise",
        ]
    )
    for issue in project.analysis.processing_issues.values():
        write(
            gaps,
            [
                issue.id,
                issue.phase,
                issue.unit_key,
                issue.status,
                issue.document_id,
                issue.requirement_id,
                issue.supplier_id,
                issue.criterion_id,
                issue.reason,
                issue.attempts,
                issue.job_id,
                ", ".join(issue.dependencies),
                json.dumps(issue.validation_feedback, ensure_ascii=False),
            ],
        )
    style(gaps, [30, 24, 45, 18, 25, 30, 28, 25, 85, 12, 50, 50, 80])
    budgets = book.create_sheet("Auftragsbudgets")
    budgets.append(
        [
            "Auftrag",
            "Typ",
            "Modell",
            "Reasoning",
            "Kontextstufe",
            "Status",
            "Versuche",
            "Eingabegrenze",
            "Antwortgrenze",
            "Eingabeschätzung",
            "Ausgabeschätzung",
            "Gemessene Eingabe",
            "Gemessene Antwort",
            "Laufzeit Sekunden",
        ]
    )
    for job in project.analysis.jobs.values():
        write(
            budgets,
            [
                job.id,
                job.kind,
                job.model,
                job.reasoning_effort,
                job.context_tier,
                job.status,
                job.attempts,
                job.effective_input_limit,
                job.effective_output_limit,
                job.input_tokens_bound,
                job.output_tokens_bound,
                job.input_tokens,
                job.response_tokens,
                job.runtime_seconds,
            ],
        )
    style(budgets, [50, 26, 24, 15, 20, 16, 12, 18, 18, 20, 20, 20, 20, 22])


def append_pipeline_audit(book, project, write, style):
    from app.adapters.outbound.reporting.report_contract import (
        REPORT_SHA256,
        REPORT_VERSION,
        TABLES,
    )

    def new(name):
        sheet = book.create_sheet(name)
        spec = next(s for s in TABLES if s[0] == name)
        sheet.append(list(spec[2]))
        return sheet

    if project.matrix:
        criteria = new("Kriterienstamm")
        for c in project.matrix.criteria:
            write(
                criteria,
                [
                    c.id,
                    c.profile_id,
                    c.group_id,
                    c.title,
                    c.explanation,
                    rubric_label(c),
                    c.active,
                    c.must,
                ],
            )
        style(criteria, [28, 24, 20, 40, 80, 75, 12, 12])
    warnings = new("Warnungen")
    for field in ("warnings", "review_required", "unassigned_requirement_ids"):
        for value in dict.fromkeys(getattr(project.analysis, field)):
            write(warnings, [field, value])
    style(warnings, [35, 110])
    mappings = new("Kriterienzuordnungen")
    for record in project.analysis.mappings:
        job = project.analysis.jobs.get(record.job_id)
        write(
            mappings,
            [
                record.requirement_id,
                record.criterion_id,
                record.rationale,
                record.job_id,
                record.candidate_fingerprint,
                job.model if job else "",
                job.task_version if job else "",
            ],
        )
    style(mappings, [30, 30, 90, 80, 70, 30, 30])
    conditions = new("Teilbedingungen")
    for result in results_in_display_order(project):
        definitions = {
            c.id: c for c in project.analysis.condition_plans.get(result.requirement_id, [])
        }
        for condition in result.condition_results:
            if repeats_result(result, condition):
                continue
            spec = definitions.get(condition.condition_id)
            write(
                conditions,
                [
                    result.requirement_id,
                    result.supplier_id,
                    condition.condition_id,
                    spec.text if spec else "",
                    condition.status,
                    condition.rationale,
                    json.dumps([e.model_dump() for e in condition.evidence], ensure_ascii=False),
                    condition.clarification,
                ],
            )
    style(conditions, [30, 28, 38, 85, 22, 100, 100, 80])
    versions = book["Versionen und offene Punkte"]
    write(versions, ["Berichtsvertrag", REPORT_VERSION, REPORT_SHA256])
    write(versions, ["Standardregel", DEFAULT_RUBRIC_VERSION, DEFAULT_SCORING_RUBRIC])
    write(
        versions,
        [
            "Zuordnungsmodell",
            project.run.mapping_model or project.run.model,
            project.run.mapping_reasoning_effort
            if project.run.mapping_model
            else project.run.reasoning_effort,
        ],
    )
    scoring_model, scoring_options = role_choice(project.run, "scoring")
    write(
        versions,
        ["Modell für die Punktevergabe", scoring_model, scoring_options["reasoning_effort"]],
    )
    write(
        versions,
        [
            "Budgetstrategie",
            project.run.budget_strategy,
            "Tokenwerte sind Schätzungen, sofern kein Providerverbrauch vorliegt.",
        ],
    )
    for key, stage in project.analysis.stages.items():
        write(
            versions,
            [
                "Phase " + key,
                stage.fingerprint,
                json.dumps(stage.model_dump(exclude={"jobs"}), ensure_ascii=False),
            ],
        )
    style(versions, [32, 75, 110])
