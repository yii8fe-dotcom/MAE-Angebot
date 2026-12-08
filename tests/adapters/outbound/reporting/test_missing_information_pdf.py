import pypdfium2 as pdfium

from app.adapters.outbound.reporting.missing_information_pdf import render_missing_information_pdf
from app.application.workflow.demo import create_demo
from app.domain.evidence_models import (
    ConditionResult,
    ConditionSpec,
    ProcessingIssue,
    SourceCitation,
)
from app.domain.models import Evidence, Result


def pdf_text(content):
    with pdfium.PdfDocument(content) as document:
        return "\n".join(page.get_textpage().get_text_range() for page in document)


def result_for(project, supplier, requirement, status, rationale, clarification, quote):
    return Result(
        requirement_id=requirement.id,
        supplier_id=supplier.id,
        status=status,
        rationale=rationale,
        clarification=clarification,
        evidence=[
            Evidence(
                document_id=supplier.document_id,
                section_id="s2",
                quote=quote,
            )
        ],
        mode="copilot",
        model="offline-test",
    )


def test_pdf_contains_supplier_findings_conditions_citations_and_optional_deviations():
    project = create_demo()
    supplier, other_supplier = project.suppliers[:2]
    requirement, deviation_requirement = project.requirements[:2]
    project.run.status = "completed"
    finding = result_for(
        project,
        supplier,
        requirement,
        "partial",
        "Die Zusage ist nicht eindeutig.",
        "Bitte die verbindliche Ausführung bestätigen.",
        "Nordwerk-Beleg",
    )
    finding.condition_results = [
        ConditionResult(
            condition_id="condition-1",
            complete=True,
            status="contradictory",
            rationale="Zwei Werte widersprechen sich.",
            clarification="Welcher Wert gilt?",
            evidence=[
                SourceCitation(
                    document_id=supplier.document_id,
                    section_id="s3",
                    quote="Nordwerk-Bedingungsbeleg",
                )
            ],
        )
    ]
    project.analysis.condition_plans[requirement.id] = [
        ConditionSpec(id="condition-1", text="Verbindlicher Grenzwert", start=0, end=20)
    ]
    offer = next(document for document in project.documents if document.id == supplier.document_id)
    offer_section = next(section for section in offer.sections if section.id == "s2")
    finding.evidence.append(
        Evidence(
            document_id=other_supplier.document_id,
            section_id="s2",
            quote="Fremde Belegquelle",
        )
    )
    deviation = result_for(
        project,
        supplier,
        deviation_requirement,
        "not_fulfilled",
        "Bekannte Abweichung im Angebot.",
        "Bitte eine passende Variante anbieten.",
        "Nordwerk-Abweichungsbeleg",
    )
    not_evidenced = result_for(
        project,
        supplier,
        project.requirements[2],
        "not_evidenced",
        "Das Angebot enthält keine eindeutige Zusage.",
        "Bitte die technische Angabe ergänzen.",
        "Nordwerk-Nichtbelegt-Beleg",
    )
    cross_supplier = result_for(
        project,
        other_supplier,
        requirement,
        "not_evidenced",
        "Fremde Bewertung.",
        "Fremde Klärung.",
        "FREMDE-LIEFERANTENQUELLE",
    )
    project.results = [finding, deviation, not_evidenced, cross_supplier]

    default_text = pdf_text(render_missing_information_pdf(project, supplier))
    assert "Taktzeit der Anlage" in default_text
    assert "Teilweise" not in default_text
    assert f"Fundstelle der Anforderung: {requirement.source}" in default_text
    assert "Anforderungen in der gespeicherten Auswertung: 3 von 12" in default_text
    assert "Berichtsstand:" in default_text
    assert f"Projektrevision {project.revision}" in default_text
    assert "Bekannte Abweichungen: nicht einbezogen (Standard)" in default_text
    assert "Bitte die verbindliche Ausführung bestätigen." not in default_text
    assert "Welcher Wert gilt?" in default_text
    assert "Nordwerk-Beleg" not in default_text
    assert offer.name in default_text
    assert offer_section.label in default_text
    assert "Verbindlicher Grenzwert" in default_text
    assert "Widersprüchlich" in default_text
    assert "Nordwerk-Bedingungsbeleg" in default_text
    assert "Nicht belegt" in default_text
    assert "Nordwerk-Nichtbelegt-Beleg" in default_text
    assert "FREMDE-LIEFERANTENQUELLE" not in default_text
    assert "Fremde Belegquelle" not in default_text
    assert "Fremde Bewertung." not in default_text
    assert "Bekannte Abweichung im Angebot." not in default_text

    deviations_text = pdf_text(
        render_missing_information_pdf(project, supplier, include_deviations=True)
    )
    assert "Bekannte Abweichungen" in deviations_text
    assert "Bekannte Abweichungen: einbezogen" in deviations_text
    assert "Bekannte Abweichung im Angebot." in deviations_text
    assert "Nordwerk-Abweichungsbeleg" in deviations_text
    assert "FREMDE-LIEFERANTENQUELLE" not in deviations_text
    assert "Fremde Belegquelle" not in deviations_text


def test_pdf_reports_no_gaps_and_supplier_scoped_warning_limitations():
    project = create_demo()
    supplier, other_supplier = project.suppliers[:2]
    project.run.status = "completed_with_warnings"
    project.analysis.processing_issues = {
        "matching": ProcessingIssue(
            id="matching",
            phase="comparing",
            unit_key="requirement-1",
            status="warning",
            supplier_id=supplier.id,
            reason="Anhang konnte nicht vollständig gelesen werden.",
        ),
        "other": ProcessingIssue(
            id="other",
            phase="comparing",
            unit_key="requirement-2",
            status="failed",
            supplier_id=other_supplier.id,
            reason="Fremder Lieferantenfehler.",
        ),
        "resolved": ProcessingIssue(
            id="resolved",
            phase="comparing",
            unit_key="requirement-3",
            status="resolved",
            supplier_id=supplier.id,
            reason="Bereits behoben.",
        ),
    }

    text = pdf_text(render_missing_information_pdf(project, supplier))
    assert "Im gewählten Berichtsumfang wurden keine fehlenden oder unklaren Informationen" in text
    assert "Analyse wurde mit offenen Punkten abgeschlossen" in text
    assert "Anhang konnte nicht vollständig gelesen werden." in text
    assert "Fremder Lieferantenfehler." not in text
    assert "Bereits behoben." not in text
    assert "Offene Verarbeitungsprobleme können die Abdeckung einschränken" in text
    assert "Status: Warnung" in text
    assert "Phase: comparing" in text
    assert "Ziel: requirement-1" in text

    with_deviations = pdf_text(render_missing_information_pdf(project, supplier, True))
    assert "Bekannte Abweichungen: einbezogen" in with_deviations
    assert "Keine bekannten Abweichungen identifiziert." in with_deviations


def test_pdf_preserves_turkish_characters_and_deduplicates_repeated_single_condition():
    project = create_demo()
    supplier = project.suppliers[0]
    supplier.name = "Çağrı Şirketi İğdır"
    requirement = project.requirements[0]
    finding = result_for(
        project,
        supplier,
        requirement,
        "partial",
        "Die Zusage ist nicht eindeutig.",
        "Bitte die Ausführung bestätigen.",
        "Nordwerk-Beleg",
    )
    finding.condition_results = [
        ConditionResult(
            condition_id=f"{requirement.id}:c1",
            complete=True,
            status="partial",
            rationale=finding.rationale,
            clarification=finding.clarification,
            evidence=[
                SourceCitation(
                    document_id=supplier.document_id,
                    section_id="s2",
                    quote="Nordwerk-Beleg",
                )
            ],
        )
    ]
    project.results = [finding]

    text = pdf_text(render_missing_information_pdf(project, supplier))

    assert "Çağrı Şirketi İğdır" in text
    assert text.count("Die Zusage ist nicht eindeutig.") == 1


def test_pdf_preserves_citations_when_source_locations_are_unavailable():
    project = create_demo()
    supplier = project.suppliers[0]
    supplier.document_ids.append("missing-doc")
    requirement = project.requirements[0]
    finding = result_for(
        project,
        supplier,
        requirement,
        "partial",
        "Die Zusage ist nicht eindeutig.",
        "Bitte die Ausführung bestätigen.",
        "Zitat mit fehlendem Abschnitt",
    )
    finding.evidence[0].section_id = "missing-section"
    finding.evidence.append(
        Evidence(
            document_id="missing-doc",
            section_id="missing-section",
            quote="Zitat mit fehlendem Dokument",
        )
    )
    project.results = [finding]

    text = pdf_text(render_missing_information_pdf(project, supplier))
    normalized_text = " ".join(text.split())

    assert "Dokument missing-doc (nicht verfügbar)" in normalized_text
    assert "Abschnitt missing-section (nicht verfügbar)" in normalized_text
    assert "Zitat mit fehlendem Abschnitt" in normalized_text
    assert "Zitat mit fehlendem Dokument" in normalized_text


def test_condition_deviations_do_not_leak_or_duplicate_aggregate_findings():
    project = create_demo()
    supplier = project.suppliers[0]
    requirement = project.requirements[0]
    finding = result_for(
        project,
        supplier,
        requirement,
        "contradictory",
        "Die Gesamteinschätzung enthält eine explizite Abweichung.",
        "Gesamtklärung der Anforderung.",
        "Aggregierter Abweichungsbeleg",
    )
    finding.condition_results = [
        ConditionResult(
            condition_id=f"{requirement.id}:c1",
            complete=True,
            status="not_fulfilled",
            rationale="Die Mindestleistung wird unterschritten.",
            clarification="Bitte Leistung verbindlich zusagen.",
            evidence=[
                SourceCitation(
                    document_id=supplier.document_id,
                    section_id="s2",
                    quote="Bedingungs-Abweichungsbeleg",
                )
            ],
        ),
        ConditionResult(
            condition_id=f"{requirement.id}:c2",
            complete=True,
            status="contradictory",
            rationale="Ein weiterer Bedingungswert ist widersprüchlich.",
            clarification="Welcher Bedingungswert gilt?",
            evidence=[
                SourceCitation(
                    document_id=supplier.document_id,
                    section_id="s3",
                    quote="Widersprüchlicher Bedingungsbeleg",
                )
            ],
        ),
    ]
    project.analysis.condition_plans[requirement.id] = [
        ConditionSpec(id=f"{requirement.id}:c1", text="Mindestleistung", start=0, end=15),
        ConditionSpec(id=f"{requirement.id}:c2", text="Bedingungswert", start=16, end=30),
    ]
    project.results = [finding]

    default_text = pdf_text(render_missing_information_pdf(project, supplier))
    assert "Die Gesamteinschätzung enthält eine explizite Abweichung." not in default_text
    assert "Die Mindestleistung wird unterschritten." not in default_text
    assert "Aggregierter Abweichungsbeleg" not in default_text
    assert "Bedingungs-Abweichungsbeleg" not in default_text
    assert "Ein weiterer Bedingungswert ist widersprüchlich." in default_text

    deviations_text = pdf_text(render_missing_information_pdf(project, supplier, True))
    assert "Die Gesamteinschätzung enthält eine explizite Abweichung." not in deviations_text
    assert "Die Mindestleistung wird unterschritten." in deviations_text
    assert deviations_text.count("Die Mindestleistung wird unterschritten.") == 1
    assert "Bedingungs-Abweichungsbeleg" in deviations_text
    assert "Aggregierter Abweichungsbeleg" not in deviations_text
