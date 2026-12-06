"""Regressions for reading documents in and writing results out (offline test doubles)."""

import asyncio
import io
import json
import zipfile

import pypdfium2 as pdfium
import pytest
from openpyxl import Workbook

from app.adapters.inbound.api.projects import preserve_original
from app.adapters.outbound.documents.document_files import clean_name
from app.adapters.outbound.documents.documents import read_catalog, read_document
from app.adapters.outbound.documents.extractor_adapter import canonical_sections
from app.adapters.outbound.documents.pdf_assets import asset_dir
from app.adapters.outbound.persistence.store import ProjectStore
from app.adapters.outbound.reporting.evaluation_export import evaluation_workbook
from app.application.analysis.retrieval import document_fragments, validate_citations
from app.application.analysis.tasks.structured_tasks import ProviderTaskError
from app.application.ingestion.preprocessing import prepare_documents
from app.application.ingestion.vision_reader import PageReading, WordImageReading
from app.application.ports import document_reader
from app.domain.evidence_models import SourceCitation
from app.domain.models import Project, Run
from app.domain.processing_issues import issue_key
from tests.adapters.outbound.documents.test_document_formats import import_files, word_file
from tests.adapters.outbound.documents.test_extractor import canonical
from tests.adapters.outbound.reporting.test_evaluation_export import evaluated_project, read
from tests.application.analysis.pipeline.test_semantic_documents import image_word

M = "http://schemas.openxmlformats.org/officeDocument/2006/math"
A4, A0 = (595, 842), (2384, 3370)


def pdf_bytes(*sizes):
    pdf = pdfium.PdfDocument.new()
    for width, height in sizes:
        pdf.new_page(width, height)
    output = io.BytesIO()
    pdf.save(output)
    return output.getvalue()


def project_with(*documents):
    return Project(
        name="Offline",
        is_demo=False,
        documents=list(documents),
        requirements=[],
        suppliers=[],
        run=Run(model="m", context_tokens=32000, job_input_tokens=16000, output_tokens=4096),
    )


def fake_pages(monkeypatch, fail=()):
    calls = []

    async def visual(client, image, model, system, prompt, schema, validate, **options):
        page = options["page_number"]
        calls.append(page)
        if page in fail:
            raise ProviderTaskError(
                "Zeitlimit",
                recoverable_for_item=True,
                provider_failure_reason="request_timeout",
                retry_exhaustion="application_attempt_limit",
            )
        return PageReading(markdown=f"Seite {page}", warnings=[], is_blank=False), {"attempts": []}

    monkeypatch.setattr("app.application.ingestion.vision_reader.validated_visual", visual)
    return calls


# 1 — large-format pages


def test_oversize_pdf_page_is_rejected_at_upload_before_any_page_is_read(tmp_path):
    with pytest.raises(ValueError, match="PDF-Seite 2 überschreitet"):
        read_document("Angebot.pdf", pdf_bytes(A4, A0, A4), "offer", "copilot_vision", tmp_path)
    assert not (tmp_path / "assets").exists()


def test_oversize_stored_page_is_an_open_point_and_later_pages_are_read(tmp_path, monkeypatch):
    document = read_document("Alt.pdf", pdf_bytes(A4, A4, A4), "offer", "copilot_vision", tmp_path)
    # An upload accepted before the upload check existed.
    (asset_dir(document, tmp_path) / "source.pdf").write_bytes(pdf_bytes(A4, A0, A4))
    project = project_with(document)
    calls = fake_pages(monkeypatch)
    assert asyncio.run(prepare_documents(project, object(), ProjectStore(tmp_path)))
    assert sorted(calls) == [1, 3] and [s.id for s in document.sections] == ["p1", "p3"]
    assert not document.read_complete
    issue = project.analysis.processing_issues[issue_key("document_reading", f"{document.id}:p2")]
    assert "Bildlimit" in issue.reason and issue.status == "failed"


def test_unrenderable_page_is_an_open_point_not_a_failed_run(tmp_path, monkeypatch):
    document = read_document("Defekt.pdf", pdf_bytes(A4, A4), "offer", "copilot_vision", tmp_path)

    def broken(*_args, **_kwargs):
        raise pdfium.PdfiumError("render failed")

    monkeypatch.setattr(pdfium.PdfPage, "render", broken)
    project = project_with(document)
    calls = fake_pages(monkeypatch)
    assert asyncio.run(prepare_documents(project, object(), ProjectStore(tmp_path)))
    assert calls == [] and not document.read_complete
    reasons = [i.reason for i in project.analysis.processing_issues.values()]
    assert len(reasons) == 2 and all("Seitenbild" in reason for reason in reasons)


# 7 — resume order and warnings


def test_resumed_vision_page_keeps_document_order_without_generic_notice(tmp_path, monkeypatch):
    document = read_document(
        "Angebot.pdf", pdf_bytes(A4, A4, A4, A4), "offer", "copilot_vision", tmp_path
    )
    project, store = project_with(document), ProjectStore(tmp_path)
    fake_pages(monkeypatch, fail={2})
    asyncio.run(prepare_documents(project, object(), store))
    assert [s.id for s in document.sections] == ["p1", "p3", "p4"]
    fake_pages(monkeypatch)
    asyncio.run(prepare_documents(project, object(), store))
    assert [s.id for s in document.sections] == ["p1", "p2", "p3", "p4"]
    assert [f.section_id for f in document_fragments(document, 8_000_000)] == [
        "p1",
        "p2",
        "p3",
        "p4",
    ]
    assert document.read_complete and document.warnings == []


# 2 — extractor results are not re-extracted on every start


def stored_extractor(monkeypatch, payload_for):
    calls = []

    async def extract(document, root):
        calls.append(document.id)
        payload = payload_for(document, len(calls))
        (asset_dir(document, root) / "extractor-canonical.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
        sections, warnings = canonical_sections(payload, document)
        return sections, warnings, "navidc"

    monkeypatch.setattr(document_reader(), "extract_document", extract)
    return calls


def test_stored_extractor_result_with_review_page_is_reused_on_resume(
    scan_pdf, tmp_path, monkeypatch
):
    document = read_document("A.pdf", scan_pdf, "offer", "pdf_extractor", tmp_path)

    def payload_for(doc, run):
        payload = canonical(doc)
        payload["pages"][0]["blocks"] = [{"type": "paragraph", "text": f"Lauf {run}"}]
        payload["pages"][1].update(state="PARTIAL_REQUIRES_REVIEW", warnings=["Tabelle unklar"])
        return payload

    calls = stored_extractor(monkeypatch, payload_for)
    project, store = project_with(document), ProjectStore(tmp_path)
    for _ in range(3):
        assert asyncio.run(prepare_documents(project, object(), store))
    assert len(calls) == 1 and document.sections[0].text == "Lauf 1"
    assert not document.read_complete
    assert len(document.warnings) == len(set(document.warnings)) == 3
    assert not project.analysis.processing_issues


def test_missing_extractor_pages_are_extracted_again_and_warnings_replaced(
    scan_pdf, tmp_path, monkeypatch
):
    document = read_document("A.pdf", scan_pdf, "offer", "pdf_extractor", tmp_path)

    def payload_for(doc, run):
        payload = canonical(doc)
        payload["pages"].pop()
        return payload

    calls = stored_extractor(monkeypatch, payload_for)
    document.warnings.append("Eigener Hinweis")
    project, store = project_with(document), ProjectStore(tmp_path)
    asyncio.run(prepare_documents(project, object(), store))
    first = list(document.warnings)
    asyncio.run(prepare_documents(project, object(), store))
    assert len(calls) == 2 and document.warnings == first
    assert "Eigener Hinweis" in first and any("Nicht erfasste PDF-Seiten: 2" in w for w in first)


# 3 + 4 — catalog import


def catalog_xlsx(build):
    book = Workbook()
    build(book.active)
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def test_merged_catalog_cells_apply_to_every_row_of_the_block():
    def build(sheet):
        sheet.append(["ID", "Kategorie", "Anforderung", "Priorität"])
        sheet.append(["R1", "Sicherheit", "Not-Halt an jeder Station", "Kann"])
        sheet.append(["R2", None, "Schutzzaun 2 m hoch", None])
        sheet.append(["R3", None, "Lichtgitter am Einlegeplatz", None])
        sheet.append([None, None, None, None])  # empty row inside the merged block
        sheet.append(["R4", "Leistung", "Taktzeit 30 s", "Muss"])
        sheet.merge_cells("B2:B5")
        sheet.merge_cells("D2:D5")

    document, requirements = read_catalog("Katalog.xlsx", catalog_xlsx(build))
    assert [(r.id, r.category, r.priority) for r in requirements] == [
        ("R1", "Sicherheit", "Kann"),
        ("R2", "Sicherheit", "Kann"),
        ("R3", "Sicherheit", "Kann"),
        ("R4", "Leistung", "Muss"),
    ]
    assert any("B2:B5" in warning for warning in document.warnings)


def test_catalog_control_characters_and_excel_escapes_are_normalised():
    csv_data = "ID;Anforderung\nR1;Zeile eins\x0bZeile zwei\nR2;Seite\x0cumbruch\x01Ende\n"
    _, requirements = read_catalog("Katalog.csv", csv_data.encode("utf-8"))
    assert [r.text for r in requirements] == ["Zeile eins\nZeile zwei", "Seite\numbruch Ende"]

    def build(sheet):
        sheet.append(["ID", "Anforderung"])
        sheet.append(["R1", "PLATZHALTER"])

    data = catalog_xlsx(build)
    source, output = zipfile.ZipFile(io.BytesIO(data)), io.BytesIO()
    with zipfile.ZipFile(output, "w") as target:
        for name in source.namelist():
            target.writestr(name, source.read(name).replace(b"PLATZHALTER", b"A_x000B_B_x000D_C"))
    _, requirements = read_catalog("Katalog.xlsx", output.getvalue())
    assert requirements[0].text == "A\nB\rC"


def test_evaluation_export_cleans_control_characters_instead_of_failing():
    project = evaluated_project()
    project.matrix.scores[0].rationale = "Zeile\x0bzwei\x01Ende"
    sheet = read(evaluation_workbook(project))["06_Evaluation"]
    assert sheet["F8"].value.startswith("Zeile\nzwei Ende")


# 5 — long file names


def test_long_file_name_keeps_type_suffix():
    name = clean_name("Angebot_" + "X" * 190 + ".docx")
    assert len(name) == 180 and name.endswith(".docx")
    assert clean_name("Y" * 200) == "Y" * 180
    assert clean_name("ordner\\Angebot.pdf") == "Angebot.pdf"


def test_word_images_are_read_even_for_a_previously_shortened_name(tmp_path, monkeypatch):
    data = image_word()
    document = read_document("Bild.docx", data, "offer")
    preserve_original(tmp_path, document, data)
    document.name = "Angebot_" + "X" * 172  # stored by the old 180-character cut
    calls = []

    async def read_image(*_args, **_options):
        calls.append(1)
        return WordImageReading(
            complete=True, transcription="24 V", description="", uncertainties=[], is_blank=False
        ), {}

    monkeypatch.setattr("app.application.ingestion.preprocessing.read_word_image", read_image)
    project = project_with(document)
    asyncio.run(prepare_documents(project, object(), ProjectStore(tmp_path)))
    assert calls == [1] and document.images[0].status == "completed"
    assert document.warnings == []


def test_saved_vision_document_only_projects_page_and_import_notices():
    from app.application.analysis.pipeline.offer_parts import offer_projection
    from app.domain.models import Document

    warnings = ["Seite 2: Einheit in Zeile 3 unleserlich.", "Import mit Ersatzschrift."]
    document = Document.model_validate(
        {
            "id": "scan",
            "name": "Scan.pdf",
            "kind": "offer",
            "size": 100,
            "sha256": "test",
            "reader": "copilot_vision",
            "sections": [],
            "warnings": warnings,
        }
    )
    assert document.warnings == offer_projection([document])[0]["import_warnings"] == warnings


# 6 — Word content that was dropped or flattened


def form_field(ff_data, instruction):
    return (
        f'<w:r><w:fldChar w:fldCharType="begin"><w:ffData>{ff_data}</w:ffData></w:fldChar></w:r>'
        f'<w:r><w:instrText xml:space="preserve"> {instruction} </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )


def t(text):
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def math(content):
    return f'<m:oMath xmlns:m="{M}">{content}</m:oMath>'


def mr(text):
    return f"<m:r><m:t>{text}</m:t></m:r>"


def test_word_form_fields_symbols_and_formulas_keep_their_visible_content():
    checked = form_field(
        '<w:checkBox><w:default w:val="0"/><w:checked/></w:checkBox>', "FORMCHECKBOX"
    )
    unchecked = form_field('<w:checkBox><w:default w:val="0"/></w:checkBox>', "FORMCHECKBOX")
    by_default = form_field('<w:checkBox><w:default w:val="1"/></w:checkBox>', "FORMCHECKBOX")
    dropdown = form_field(
        '<w:ddList><w:result w:val="1"/><w:listEntry w:val="Ja"/>'
        '<w:listEntry w:val="Nein"/></w:ddList>',
        "FORMDROPDOWN",
    )
    text_field = (
        '<w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:textInput/></w:ffData></w:fldChar></w:r>'
        "<w:r><w:instrText> FORMTEXT </w:instrText></w:r>"
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        + t("Freitext")
        + '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )
    fraction = math(f"<m:f><m:num>{mr('1')}</m:num><m:den>{mr('2')}</m:den></m:f>")
    power = math(f"<m:sSup><m:e>{mr('d')}</m:e><m:sup>{mr('2')}</m:sup></m:sSup>")
    root = math(f"<m:rad><m:deg>{mr('3')}</m:deg><m:e>{mr('8')}</m:e></m:rad>")
    bracket = math(
        '<m:d><m:dPr><m:begChr m:val="["/><m:endChr m:val="]"/></m:dPr>'
        f"<m:e>{mr('a')}</m:e><m:e>{mr('b')}</m:e></m:d>"
    )
    total = math(
        '<m:nary><m:naryPr><m:chr m:val="∑"/></m:naryPr>'
        f"<m:sub>{mr('i=1')}</m:sub><m:sup>{mr('n')}</m:sup><m:e>{mr('x')}</m:e></m:nary>"
    )
    body = (
        f"<w:p>{t('Erfüllt ')}{checked}{t(' Nicht erfüllt ')}{unchecked}{t(' Vorgabe ')}{by_default}</w:p>"
        f"<w:p>{t('Option: ')}{dropdown}{t(' / ')}{text_field}</w:p>"
        f'<w:p>{t("Toleranz ")}<w:r><w:sym w:font="Symbol" w:char="F0B1"/></w:r>{t(" 0,1 mm ")}'
        f'<w:r><w:sym w:font="Wingdings" w:char="F0FE"/></w:r></w:p>'
        f"<w:p>{t('Maximum feed rate: ')}{fraction}{t(' m/s')}</w:p>"
        f"<w:p>{power}{t(' ')}{root}{t(' ')}{bracket}{t(' ')}{total}</w:p>"
    )
    document = read_document("Checkliste.docx", word_file(body), "offer")
    assert [s.text for s in document.sections] == [
        "Erfüllt ☒ Nicht erfüllt ☐ Vorgabe ☒",
        "Option: Nein / Freitext",
        "Toleranz ± 0,1 mm ☑",
        "Maximum feed rate: (1)/(2) m/s",
        "d^(2) (3)√(8) [a|b] ∑_(i=1)^(n)(x)",
    ]
    assert document.read_complete and not document.unprocessed_objects


def test_unhandled_formula_or_symbol_is_an_unprocessed_object_not_flattened_text():
    accent = math(f"<m:acc><m:e>{mr('v')}</m:e></m:acc>")
    body = (
        f"<w:p>{t('Geschwindigkeit ')}{accent}</w:p>"
        f'<w:p><w:r><w:sym w:font="Webdings" w:char="F021"/></w:r></w:p>'
    )
    document = read_document("Formel.docx", word_file(body), "offer")
    assert document.sections[0].text == "Geschwindigkeit v"
    reasons = [u["reason"] for u in document.unprocessed_objects]
    assert any("Formelstruktur" in r and "acc" in r for r in reasons)
    assert any("Symbolzeichen" in r for r in reasons)
    assert not document.read_complete


# 8 — readable extractor text


def test_extractor_text_is_readable_and_verbatim_quotes_validate(scan_pdf, tmp_path):
    document = read_document("A.pdf", scan_pdf, "offer", "pdf_extractor", tmp_path)
    payload = canonical(document)
    blocks = [
        {"type": "paragraph", "text": 'Schutzart "IP54" für alle\nSchaltschränke'},
        {
            "type": "table",
            "cells": [
                {"text": "28 s", "row": 1, "col": 1},
                {"text": "Taktzeit", "row": 1, "col": 0},
                {"text": "Merkmal", "row": 0, "col": 0},
                {"text": "Wert", "row": 0, "col": 1},
            ],
        },
    ]
    payload["pages"][0]["blocks"] = blocks
    sections, _ = canonical_sections(payload, document)
    assert sections[0].blocks == blocks
    assert sections[0].text == (
        'Schutzart "IP54" für alle\nSchaltschränke\n\n'
        "| Merkmal | Wert |\n| --- | --- |\n| Taktzeit | 28 s |"
    )
    document.sections = sections
    fragments = document_fragments(document, 8_000_000)
    for quote in ('Schutzart "IP54"', "für alle Schaltschränke", "Taktzeit | 28 s"):
        validate_citations(
            [SourceCitation(document_id=document.id, section_id="p1", quote=quote)], fragments
        )


# 9 — duplicate uploads


def test_identical_upload_is_rejected_and_leaves_no_asset_folder(
    client, catalog_bytes, scan_pdf, tmp_path
):
    project, _ = import_files(client, catalog_bytes)
    url = f"/api/projects/{project['id']}/documents"
    first = client.post(
        url, data={"kind": "offer", "name": "Lieferant A"}, files={"file": ("A.pdf", scan_pdf)}
    )
    assert first.status_code == 200, first.text
    second = client.post(
        url, data={"kind": "offer", "name": "Lieferant B"}, files={"file": ("B.pdf", scan_pdf)}
    )
    assert second.status_code == 400 and "bereits" in second.json()["detail"]
    renamed = client.post(
        url,
        data={"kind": "offer"},
        files={"file": ("Umbenannt.md", "Angebot md: Taktzeit 28 Sekunden.".encode("utf-8-sig"))},
    )
    assert renamed.status_code == 400
    pdf_folders = [p for p in (tmp_path / "assets").iterdir() if (p / "source.pdf").exists()]
    assert len(pdf_folders) == 1
    current = client.get(f"/api/projects/{project['id']}").json()
    assert [s["name"] for s in current["suppliers"]].count("Lieferant B") == 0
