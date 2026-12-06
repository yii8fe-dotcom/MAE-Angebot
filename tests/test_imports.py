import io

import pytest
from openpyxl import Workbook

from app.adapters.outbound.documents.documents import read_catalog, read_document


def workbook(rows):
    book = Workbook()
    for row in rows:
        book.active.append(row)
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def test_excel_source_and_zero_numeric_id(catalog_bytes):
    doc, requirements = read_catalog("Katalog.xlsx", catalog_bytes)
    assert len(requirements) == 12
    assert len(doc.sections) == 12
    assert requirements[0].source == "Anforderungen!Zeile 2"
    assert doc.sha256 and doc.read_complete
    _, reqs = read_catalog("K.xlsx", workbook([["ID", "Anforderung"], [0, "Taktzeit 30 s"]]))
    assert reqs[0].id == "0"


@pytest.mark.parametrize(
    "rows, message",
    [
        ([["ID", "Anforderung"], ["A", "Eine Anforderung"], ["a", "Noch eine"]], "Doppelte"),
        ([["ID", "Anforderung"], ["A", "=1+1"]], "Formel"),
        ([["ID", "Anforderung"], ["A", None]], "keinen Anforderungstext"),
    ],
)
def test_invalid_rows_are_not_silently_skipped(rows, message):
    with pytest.raises(ValueError, match=message):
        read_catalog("Katalog.xlsx", workbook(rows))


def test_multiple_sheets_rejected():
    book = Workbook()
    for sheet in [book.active, book.create_sheet("Weiter")]:
        sheet.append(["Anforderung"])
        sheet.append(["Taktzeit 30 Sekunden"])
    data = io.BytesIO()
    book.save(data)
    with pytest.raises(ValueError, match="genau ein"):
        read_catalog("Katalog.xlsx", data.getvalue())


def test_scan_import_does_not_require_text_or_invoke_ai(scan_pdf, tmp_path):
    doc = read_document("Scan.pdf", scan_pdf, "offer", root=tmp_path)
    assert doc.reader == "copilot_vision"
    assert doc.page_count == 2
    assert doc.sections == []
    assert not doc.read_complete
    assert (tmp_path / "assets" / doc.id / "source.pdf").read_bytes() == scan_pdf
    local = read_document("Scan.pdf", scan_pdf, "reference", "pdf_extractor", tmp_path)
    assert local.reader == "pdf_extractor"


def test_upload_pdf_modes_and_original(client, scan_pdf, catalog_bytes):
    response = client.post(
        "/api/projects/import",
        data={"name": "Scantest"},
        files=[
            ("catalog", ("Katalog.xlsx", catalog_bytes)),
            ("reference", ("Referenz.pdf", scan_pdf, "application/pdf")),
            ("offers", ("Angebot.txt", "Die Taktzeit beträgt 28 Sekunden.".encode())),
        ],
    )
    assert response.status_code == 200, response.text
    project = response.json()
    doc = project["documents"][1]
    assert doc["reader"] == "copilot_vision" and not doc["read_complete"]
    base = f"/api/projects/{project['id']}/documents/{doc['id']}"
    assert client.get(base + "/original").content == scan_pdf
    image = client.get(base + "/pages/2")
    assert image.status_code == 200 and image.content.startswith(b"\x89PNG")
    assert client.get(base + "/pages/3").status_code == 400
    prompt = client.get(
        f"/api/projects/{project['id']}/prompt",
        params={"requirement_id": "REQ-001", "supplier_id": "supplier-0"},
    )
    assert prompt.status_code == 400 and "vollständig" in prompt.json()["detail"]
    start = client.post(f"/api/projects/{project['id']}/start", json={"mode": "demo"})
    assert start.status_code == 400


def test_duplicate_offers_rejected(client, catalog_bytes):
    files = [
        ("catalog", ("K.xlsx", catalog_bytes)),
        ("reference", ("R.md", b"Reference")),
        ("offers", ("A.txt", b"same offer")),
        ("offers", ("B.txt", b"same offer")),
    ]
    assert (
        client.post("/api/projects/import", data={"name": "Test"}, files=files).status_code == 400
    )
