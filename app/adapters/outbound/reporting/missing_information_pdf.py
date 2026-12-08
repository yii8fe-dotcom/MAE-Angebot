from datetime import datetime
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

import reportlab
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from app.domain.evidence_models import ConditionResult
from app.domain.models import LABELS, Project, Result, Supplier

MISSING_STATUSES = {"partial", "not_evidenced", "contradictory"}
ISSUE_STATUS_LABELS = {
    "failed": "Fehlgeschlagen",
    "blocked": "Blockiert",
    "warning": "Warnung",
}
FONT_NAMES = {
    "normal": "MAE-Vera",
    "bold": "MAE-Vera-Bold",
    "italic": "MAE-Vera-Italic",
    "bold_italic": "MAE-Vera-BoldItalic",
}
FONT_DIRECTORY = Path(reportlab.__file__).resolve().parent / "fonts"
for _style, _filename in (
    ("normal", "Vera.ttf"),
    ("bold", "VeraBd.ttf"),
    ("italic", "VeraIt.ttf"),
    ("bold_italic", "VeraBI.ttf"),
):
    pdfmetrics.registerFont(TTFont(FONT_NAMES[_style], str(FONT_DIRECTORY / _filename)))
pdfmetrics.registerFontFamily(
    FONT_NAMES["normal"],
    normal=FONT_NAMES["normal"],
    bold=FONT_NAMES["bold"],
    italic=FONT_NAMES["italic"],
    boldItalic=FONT_NAMES["bold_italic"],
)


def _is_repeated_result(result: Result, condition: ConditionResult) -> bool:
    return (
        len(result.condition_results) == 1
        and condition.status == result.status
        and condition.rationale == result.rationale
        and condition.clarification == result.clarification
        and [item.model_dump() for item in condition.evidence]
        == [item.model_dump() for item in result.evidence]
    )


def _paragraph_text(value: str) -> str:
    return escape(value).replace("\n", "<br/>") or "—"


def _requirement_context(requirement) -> str:
    context = requirement.text
    if requirement.source:
        context += f"\nFundstelle der Anforderung: {requirement.source}"
    return context


def _citations(project: Project, supplier: Supplier, evidence) -> list[str]:
    supplier_document_ids = set(supplier.document_ids) | {supplier.document_id}
    documents = {document.id: document for document in project.documents}
    citations = []
    for item in evidence:
        if item.document_id not in supplier_document_ids:
            continue
        document = documents.get(item.document_id)
        document_name = (
            document.name if document else f"Dokument {item.document_id} (nicht verfügbar)"
        )
        section = (
            next((section for section in document.sections if section.id == item.section_id), None)
            if document
            else None
        )
        section_label = (
            section.label if section else f"Abschnitt {item.section_id} (nicht verfügbar)"
        )
        location = f"{document_name}, {section_label}"
        if section and section.page_number is not None:
            location += f", S. {section.page_number}"
        citations.append(f"{location}: „{item.quote}“")
    return citations


def _assessment_blocks(
    story,
    styles,
    project: Project,
    supplier: Supplier,
    result: Result,
    condition: ConditionResult | None,
    title: str,
    status: str,
    context_title: str | None = None,
    context_text: str = "",
):
    story.append(Paragraph(_paragraph_text(context_title or title), styles["FindingHeading"]))
    if context_text:
        story.append(Paragraph(_paragraph_text(context_text), styles["BodyText"]))
    if context_title:
        story.append(Paragraph("Bedingung: " + _paragraph_text(title), styles["BodyText"]))
    story.append(Paragraph(f"Status: {_paragraph_text(status)}", styles["BodyText"]))
    rationale = condition.rationale if condition else result.rationale
    story.append(Paragraph(_paragraph_text(rationale), styles["BodyText"]))
    clarification = condition.clarification if condition else result.clarification
    if clarification:
        story.append(Paragraph("Klärung: " + _paragraph_text(clarification), styles["BodyText"]))
    evidence = condition.evidence if condition else result.evidence
    for citation in _citations(project, supplier, evidence):
        story.append(Paragraph("Quelle: " + _paragraph_text(citation), styles["Citation"]))
    story.append(Spacer(1, 3 * mm))


def render_missing_information_pdf(
    project: Project, supplier: Supplier, include_deviations: bool = False
) -> bytes:
    """Render supplier-only follow-up findings from the saved project snapshot."""
    output = BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=A4,
        rightMargin=20 * mm,
        leftMargin=20 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=f"Fehlende Informationen – {supplier.name}",
        author="MAE Agent",
    )
    styles = getSampleStyleSheet()
    styles["BodyText"].fontName = FONT_NAMES["normal"]
    styles["Heading2"].fontName = FONT_NAMES["bold"]
    styles["Heading3"].fontName = FONT_NAMES["bold"]
    styles.add(
        ParagraphStyle(
            name="ReportTitle",
            parent=styles["Title"],
            fontName=FONT_NAMES["bold"],
            alignment=TA_CENTER,
            textColor=colors.HexColor("#173f35"),
            spaceAfter=5 * mm,
        )
    )
    styles.add(
        ParagraphStyle(
            name="SectionHeading",
            parent=styles["Heading2"],
            fontName=FONT_NAMES["bold"],
            textColor=colors.HexColor("#173f35"),
            spaceBefore=5 * mm,
            spaceAfter=2 * mm,
        )
    )
    styles.add(
        ParagraphStyle(
            name="FindingHeading",
            parent=styles["Heading3"],
            fontName=FONT_NAMES["bold"],
            spaceBefore=2 * mm,
            spaceAfter=1 * mm,
        )
    )
    styles.add(
        ParagraphStyle(
            name="Citation",
            parent=styles["BodyText"],
            fontName=FONT_NAMES["normal"],
            leftIndent=5 * mm,
            fontSize=8,
            leading=10,
            textColor=colors.HexColor("#42524d"),
        )
    )

    story = [
        Paragraph("Fehlende Informationen", styles["ReportTitle"]),
        Paragraph(_paragraph_text(supplier.name), styles["Heading2"]),
        Paragraph(_paragraph_text(project.name), styles["BodyText"]),
        Paragraph(
            f"Berichtsstand: {datetime.now().astimezone().strftime('%d.%m.%Y %H:%M')} "
            f"· Projektrevision {project.revision}",
            styles["BodyText"],
        ),
        Paragraph(
            "Bekannte Abweichungen: einbezogen"
            if include_deviations
            else "Bekannte Abweichungen: nicht einbezogen (Standard)",
            styles["BodyText"],
        ),
    ]
    if project.run.status == "completed_with_warnings":
        story.extend(
            [
                Spacer(1, 3 * mm),
                Paragraph(
                    "Hinweis: Die Analyse wurde mit offenen Punkten abgeschlossen. "
                    "Die Ergebnisse können unvollständig sein.",
                    styles["BodyText"],
                ),
            ]
        )

    requirements = {requirement.id: requirement for requirement in project.requirements}
    condition_plans = project.analysis.condition_plans
    supplier_results = sorted(
        (result for result in project.results if result.supplier_id == supplier.id),
        key=lambda result: next(
            (
                index
                for index, requirement in enumerate(project.requirements)
                if requirement.id == result.requirement_id
            ),
            len(project.requirements),
        ),
    )
    assessed_requirement_ids = {result.requirement_id for result in supplier_results}
    story.append(
        Paragraph(
            f"Anforderungen in der gespeicherten Auswertung: "
            f"{len(assessed_requirement_ids)} von {len(project.requirements)}",
            styles["BodyText"],
        )
    )
    unresolved = [
        issue
        for issue in project.analysis.processing_issues.values()
        if issue.supplier_id == supplier.id and issue.status != "resolved"
    ]
    missing_count = 0
    story.append(Paragraph("Fehlende oder unklare Informationen", styles["SectionHeading"]))
    for result in supplier_results:
        requirement = requirements.get(result.requirement_id)
        requirement_title = requirement.title if requirement else result.requirement_id
        requirement_context = _requirement_context(requirement) if requirement else ""
        conditions = [
            condition
            for condition in result.condition_results
            if not _is_repeated_result(result, condition)
        ]
        if result.status in MISSING_STATUSES and not conditions:
            _assessment_blocks(
                story,
                styles,
                project,
                supplier,
                result,
                None,
                requirement_title,
                LABELS[result.status],
                context_text=requirement_context,
            )
            missing_count += 1
        for condition in conditions:
            if condition.status not in MISSING_STATUSES or (
                condition.status == "not_fulfilled" and not include_deviations
            ):
                continue
            definitions = {item.id: item for item in condition_plans.get(result.requirement_id, [])}
            definition = definitions.get(condition.condition_id)
            title = definition.text if definition else condition.condition_id
            _assessment_blocks(
                story,
                styles,
                project,
                supplier,
                result,
                condition,
                title,
                LABELS[condition.status],
                context_title=requirement_title,
                context_text=requirement_context,
            )
            missing_count += 1

    if not missing_count:
        if unresolved:
            message = (
                "Im gewählten Berichtsumfang wurden keine fehlenden oder unklaren Informationen "
                "identifiziert. Offene Verarbeitungsprobleme können die Abdeckung einschränken."
            )
        else:
            message = (
                "Im gewählten Berichtsumfang wurden keine fehlenden oder unklaren Informationen "
                "identifiziert."
            )
        story.append(Paragraph(message, styles["BodyText"]))

    if include_deviations:
        deviations = [
            (result, None)
            for result in supplier_results
            if result.status == "not_fulfilled"
            and not any(
                not _is_repeated_result(result, condition) for condition in result.condition_results
            )
        ]
        deviations.extend(
            (result, condition)
            for result in supplier_results
            for condition in result.condition_results
            if condition.status == "not_fulfilled" and not _is_repeated_result(result, condition)
        )
        if deviations:
            story.append(Paragraph("Bekannte Abweichungen", styles["SectionHeading"]))
            for result, condition in deviations:
                requirement = requirements.get(result.requirement_id)
                requirement_title = requirement.title if requirement else result.requirement_id
                requirement_context = _requirement_context(requirement) if requirement else ""
                if condition:
                    definitions = {
                        item.id: item for item in condition_plans.get(result.requirement_id, [])
                    }
                    definition = definitions.get(condition.condition_id)
                    title = definition.text if definition else condition.condition_id
                else:
                    title = requirement_title
                _assessment_blocks(
                    story,
                    styles,
                    project,
                    supplier,
                    result,
                    condition,
                    title,
                    LABELS["not_fulfilled"],
                    context_title=requirement_title if condition else None,
                    context_text=requirement_context,
                )
        else:
            story.append(
                Paragraph("Keine bekannten Abweichungen identifiziert.", styles["BodyText"])
            )

    if unresolved:
        story.append(Paragraph("Offene Verarbeitungsprobleme", styles["SectionHeading"]))
        for issue in unresolved:
            issue_status = ISSUE_STATUS_LABELS.get(issue.status, issue.status)
            target_parts = []
            if issue.requirement_id:
                requirement = requirements.get(issue.requirement_id)
                target_parts.append(requirement.title if requirement else issue.requirement_id)
            if issue.document_id:
                document = next(
                    (item for item in project.documents if item.id == issue.document_id), None
                )
                target_parts.append(document.name if document else issue.document_id)
            if not target_parts:
                target_parts.append(issue.unit_key)
            details = f"Status: {issue_status} · Phase: {issue.phase}"
            if target_parts:
                details += " · Ziel: " + ", ".join(target_parts)
            story.append(Paragraph(_paragraph_text(details), styles["BodyText"]))
            story.append(Paragraph(_paragraph_text(issue.reason), styles["BodyText"]))

    document.build(story)
    return output.getvalue()
