import io
import math
import re
import zipfile
from datetime import UTC, datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.domain.models import LABELS
from app.domain.requirement_order import display_order, results_in_display_order

_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0e-\x1f]")


def safe_cell(value, *, guard=True):
    """Literal text for one cell.

    A visible cell beginning with an Excel formula character keeps the leading
    apostrophe (formula-injection guard). Langtexte pieces are continuation fragments
    and use guard=False: they must reassemble to the exact original, and
    literal_text_cells() stores any leading "=" as text, never as a formula.
    Excel cannot store C0 control characters; vertical tab and form feed become line
    breaks, any other one a visible replacement character instead of a failed export.
    """
    text = str(value if value is not None else "")
    text = _CONTROL_CHARACTERS.sub("�", text.replace("\x0b", "\n").replace("\x0c", "\n"))
    if len(text.encode("utf-16-le")) > 65_520:
        raise ValueError(
            "Ein Exportfeld überschreitet die Excel-Zellgrenze. Bitte das vollständige Projekt als JSON herunterladen; es wurde nichts gekürzt."
        )
    if guard and text.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@"):
        return "'" + text
    return text


def literal_text_cells(book):
    """These exports contain no formulas: text beginning with "=" stays a text cell."""
    for sheet in book:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"


def style_sheet(sheet, widths):
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.fill = PatternFill("solid", fgColor="122238")
        cell.font = Font(color="FFFFFF", bold=True, size=11)
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[1].height = 32
    for row in sheet.iter_rows(min_row=2):
        lines = max(
            (
                sum(
                    max(1, math.ceil(len(line) / max(8, widths[min(i, len(widths) - 1)] * 0.9)))
                    for line in str(cell.value or "").splitlines()
                )
                for i, cell in enumerate(row)
            ),
            default=1,
        )
        sheet.row_dimensions[row[0].row].height = min(409, max(55, 15 * lines + 8))
        for cell in row:
            cell.font = Font(size=11, color="243447")
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if cell.row % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="F1F5F9")
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A3
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.print_title_rows = "1:1"


def workbook_bytes(book):
    literal_text_cells(book)
    book.properties.created = datetime(2000, 1, 1, tzinfo=UTC)
    book.properties.modified = datetime(2000, 1, 1, tzinfo=UTC)
    output = io.BytesIO()
    book.save(output)
    stable = io.BytesIO()
    # XLSX is a ZIP: normalize timestamps/order as well as workbook properties.
    with (
        zipfile.ZipFile(io.BytesIO(output.getvalue())) as source,
        zipfile.ZipFile(stable, "w", zipfile.ZIP_DEFLATED) as target,
    ):
        for name in sorted(source.namelist()):
            data = source.read(name)
            if name == "docProps/core.xml":
                import re

                data = re.sub(
                    rb"(<dcterms:modified[^>]*>).*?(</dcterms:modified>)",
                    rb"\g<1>2000-01-01T00:00:00Z\2",
                    data,
                )
            entry = zipfile.ZipInfo(name, (2000, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            target.writestr(entry, data)
    return stable.getvalue()


def catalog_workbook(project):
    book = Workbook()
    sheet = book.active
    sheet.title = "Anforderungen"
    sheet.append(["ID", "Titel", "Anforderung", "Kategorie", "Priorität"])
    for req in display_order(project):
        sheet.append(
            [safe_cell(v) for v in [req.id, req.title, req.text, req.category, req.priority]]
        )
    style_sheet(sheet, [17, 32, 85, 20, 14])
    return workbook_bytes(book)


def export_workbook(project):
    book = Workbook()

    def cell(value):
        text = str(value if value is not None else "")
        if len(text) <= 1600 and len(text.encode("utf-16-le")) <= 65_520:
            return safe_cell(value)
        if "Langtexte" not in book.sheetnames:
            overflow = book.create_sheet("Langtexte")
            overflow.append(["Text-ID", "Teil", "Vollständiger Text in Reihenfolge"])
        overflow = book["Langtexte"]
        identifier = f"TEXT-{overflow.max_row}"
        for index, start in enumerate(range(0, len(text), 1000), 1):
            overflow.append([identifier, index, safe_cell(text[start : start + 1000], guard=False)])
        return f"Vollständiger Text: Langtexte / {identifier}"

    def write(target, values):
        target.append(
            [
                value if isinstance(value, (int, float, bool)) or value is None else cell(value)
                for value in values
            ]
        )

    sheet = book.active
    sheet.title = "Vergleichsmatrix"
    mode = (
        "DEMO – FIKTIVE BEISPIELBEWERTUNGEN"
        if project.is_demo and project.run.mode != "copilot"
        else "GitHub Copilot (KI-Analyse)"
        if project.run.mode == "copilot"
        else "NOCH NICHT BEWERTET"
    )
    sheet.append(
        [
            "Anforderungs-ID",
            "Anforderung",
            "Priorität",
            *[cell(s.name) for s in project.suppliers],
            "Bewertungsmodus",
        ]
    )
    lookup = {(r.requirement_id, r.supplier_id): r for r in project.results}
    for req in display_order(project):
        values = [req.id, req.text, req.priority]
        for supplier in project.suppliers:
            result = lookup.get((req.id, supplier.id))
            values.append(LABELS[result.status] if result else "Ausstehend")
        sheet.append([cell(v) for v in [*values, mode]])
    style_sheet(sheet, [20, 85, 15, *[24 for _ in project.suppliers], 48])
    detail = book.create_sheet("Bewertungen und Belege")
    detail.append(
        [
            "Anforderungs-ID",
            "Lieferant",
            "Bewertung",
            "Begründung",
            "Quellen und wörtliche Belege",
            "Klärungsbedarf",
            "Modus",
            "Modell",
            "Prompt-Version",
            "Zeitpunkt",
        ]
    )
    docs = {d.id: d for d in project.documents}
    for result in results_in_display_order(project):
        supplier = next(s for s in project.suppliers if s.id == result.supplier_id)
        evidence = []
        for item in result.evidence:
            doc = docs[item.document_id]
            section = next(s for s in doc.sections if s.id == item.section_id)
            evidence.append(f"{doc.name} · {section.label}\n{item.quote}")
        detail.append(
            [
                cell(v)
                for v in [
                    result.requirement_id,
                    supplier.name,
                    LABELS[result.status],
                    result.rationale,
                    "\n\n".join(evidence),
                    result.clarification,
                    mode,
                    result.model,
                    result.prompt_version,
                    result.created_at,
                ]
            ]
        )
    style_sheet(detail, [20, 25, 22, 80, 100, 75, 48, 28, 18, 30])
    sources = book.create_sheet("Quellen und Lauf")
    sources.append(
        ["Name", "Art", "SHA-256", "Hinweis", "Erfassung", "Lesemodell", "Vollständig erfasst"]
    )
    for doc in project.documents:
        sources.append(
            [
                cell(v)
                for v in [
                    doc.name,
                    doc.kind,
                    doc.sha256,
                    " ".join(doc.warnings),
                    doc.reader,
                    doc.reader_model,
                    doc.read_complete,
                ]
            ]
        )
    sources.append(["Projekt", cell(project.name), project.id, mode])
    sources.append(
        [
            "Analysezustand",
            project.run.status,
            f"{len(project.results)}/{len(project.requirements) * len(project.suppliers)}",
            "Prüfgrundlage: gespeicherte Quellenpakete und Bearbeitungsabdeckung. Textübereinstimmung belegt keine fachliche Vollständigkeit.",
        ]
    )
    style_sheet(sources, [45, 25, 70, 100, 26, 28, 24])
    from app.adapters.outbound.reporting.matrix_export import (
        append_evidence_sheets,
        append_matrix_sheets,
    )

    append_matrix_sheets(book, project, write, style_sheet)
    append_evidence_sheets(book, project, write, style_sheet)
    from app.adapters.outbound.reporting.matrix_export import append_pipeline_audit
    from app.adapters.outbound.reporting.report_contract import apply_contract

    append_pipeline_audit(book, project, write, style_sheet)
    if "Langtexte" in book.sheetnames:
        style_sheet(book["Langtexte"], [25, 12, 120])
    literal_text_cells(book)
    apply_contract(book, matrix=project.matrix is not None)
    return workbook_bytes(book)


def sample_zip(project):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("Anforderungskatalog.xlsx", catalog_workbook(project))
        for doc in project.documents:
            if doc.kind != "catalog":
                archive.writestr(doc.name, "\n\n".join(s.text for s in doc.sections))
        archive.writestr(
            "LIESMICH.txt",
            "Fiktive Beispieldaten für MAE Agent.\nKeine echten Lieferantenangebote.\nImport: XLSX als Katalog, Referenzlastenheft.md als Referenz, vier Angebot_*.md als Angebote.\nDie Demo-Bewertungen sind nur über die integrierte Funktion 'Beispiel laden' verfügbar. Eigene Uploads benötigen GitHub Copilot.",
        )
    return output.getvalue()
