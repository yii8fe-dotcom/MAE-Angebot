import io
import zipfile

import pytest

from app.adapters.outbound.documents.documents import read_document

WORD_NAMESPACE = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def word_file(body, namespace=WORD_NAMESPACE):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.'
            'openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        )
        archive.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/'
            '2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>',
        )
        archive.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{namespace}"><w:body>{body}</w:body></w:document>',
        )
    return output.getvalue()


def document_bytes(extension, text):
    if extension == "docx":
        return word_file(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>")
    return text.encode("utf-8-sig")


@pytest.mark.parametrize(
    "namespace", [WORD_NAMESPACE, "http://purl.oclc.org/ooxml/wordprocessingml/main"]
)
def test_word_paragraphs_and_table_cells_keep_source_order(namespace):
    data = word_file(
        '<w:p><w:r><w:t xml:space="preserve">Die Taktzeit beträgt </w:t></w:r>'
        "<w:hyperlink><w:r><w:t>28 Sekunden.</w:t></w:r></w:hyperlink></w:p>"
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Temperatur</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>25 °C</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
        "<w:sdt><w:sdtContent><w:p><w:r><w:t>Inhalt</w:t><w:tab/><w:t>Wert</w:t>"
        "<w:br/><w:t>Nächste Zeile</w:t></w:r></w:p></w:sdtContent></w:sdt>"
        "<w:del><w:p><w:r><w:delText>Veralteter Wert</w:delText></w:r></w:p></w:del>",
        namespace,
    )
    doc = read_document("Angebot.DOCX", data, "offer", reader="pdf_extractor")
    assert doc.reader == "text" and doc.read_complete and doc.page_count == 0
    assert [s.text for s in doc.sections] == [
        "Die Taktzeit beträgt 28 Sekunden.",
        "",
        "Temperatur",
        "25 °C",
        "Inhalt\tWert\nNächste Zeile",
    ]
    assert len({s.id for s in doc.sections}) == len(doc.sections)
    assert all(s.id.startswith("w-") and s.source_path for s in doc.sections)
    assert doc.sections[1].blocks[0]["rows"][0]["cells"][1]["column"] == 1
    assert doc.sections[1].kind == "table"
    assert not doc.warnings
    assert doc.importer_version == "word-ooxml-v4"


@pytest.mark.parametrize("extension", ["md", "txt", "docx"])
@pytest.mark.parametrize("kind", ["reference", "offer"])
def test_supported_text_formats_are_ready_for_analysis(extension, kind):
    text = "Die Taktzeit beträgt höchstens 30 Sekunden."
    doc = read_document(f"Dokument.{extension}", document_bytes(extension, text), kind)
    assert doc.kind == kind
    assert doc.reader == "text" and doc.read_complete
    assert doc.sections[0].text == text


@pytest.mark.parametrize(
    "data, message",
    [
        (b"This is not a Word file", "DOCX"),
        (word_file("<w:p>"), "DOCX"),
        (word_file(""), "keinen auswertbaren Text"),
        (word_file("<w:p/>", "urn:invalid"), "gültiges Word-Dokument"),
        (word_file("<w:p><w:r><w:t>" + "x" * 5_000_001 + "</w:t></w:r></w:p>"), "zu viel Text"),
    ],
)
def test_invalid_or_empty_word_files_are_rejected(data, message):
    with pytest.raises(ValueError, match=message):
        read_document("Ungültig.docx", data, "reference")


def test_word_archive_limits_and_missing_document_are_rejected():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("unrelated.xml", "<document/>")
    with pytest.raises(ValueError, match="DOCX"):
        read_document("Fehlend.docx", output.getvalue(), "offer")
    with zipfile.ZipFile(output, "a") as archive:
        for index in range(2000):
            archive.writestr(f"extra/{index}", b"")
    with pytest.raises(ValueError, match="entpackte Word-Datei"):
        read_document("ZuGross.docx", output.getvalue(), "offer")


def test_legacy_word_has_conversion_hint():
    with pytest.raises(ValueError, match=r"\.docx speichern"):
        read_document("Alt.doc", b"legacy Word content", "reference")


def test_corrupt_word_compression_has_readable_error():
    data = bytearray(word_file("<w:p><w:r><w:t>Inhalt</w:t></w:r></w:p>"))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entry = archive.getinfo("word/document.xml")
        offset = entry.header_offset + 30 + len(entry.filename.encode()) + len(entry.extra)
    data[offset] = 7  # Reserved DEFLATE block type.
    with pytest.raises(ValueError, match="DOCX"):
        read_document("Defekt.docx", bytes(data), "offer")


def import_files(client, catalog_bytes, reference_extension="md"):
    reference = document_bytes(reference_extension, "Referenz: Taktzeit höchstens 30 Sekunden.")
    offers = [
        (f"Angebot.{ext}", document_bytes(ext, f"Angebot {ext}: Taktzeit 28 Sekunden."))
        for ext in ("md", "txt", "docx")
    ]
    response = client.post(
        "/api/projects/import",
        data={"name": "Gemischte Dokumentformate", "pdf_reader": "pdf_extractor"},
        files=[
            ("catalog", ("Katalog.xlsx", catalog_bytes)),
            ("reference", (f"Referenz.{reference_extension}", reference)),
            *[("offers", offer) for offer in offers],
        ],
    )
    assert response.status_code == 200, response.text
    return response.json(), [reference, *(data for _, data in offers)]


@pytest.mark.parametrize("extension", ["md", "txt", "docx"])
def test_import_mixed_formats_keeps_originals_and_extracted_text(client, catalog_bytes, extension):
    project, originals = import_files(client, catalog_bytes, extension)
    assert len(project["suppliers"]) == 3
    for document, original in zip(project["documents"][1:], originals, strict=True):
        assert document["reader"] == "text" and document["read_complete"]
        assert "Taktzeit" in document["sections"][0]["text"]
        response = client.get(f"/api/projects/{project['id']}/documents/{document['id']}/original")
        assert response.status_code == 200 and response.content == original
    assert client.get(f"/api/projects/{project['id']}").json() == project


@pytest.mark.parametrize("extension", ["md", "txt", "docx"])
@pytest.mark.parametrize("kind", ["reference", "offer"])
def test_append_supported_formats_keeps_role_and_original(client, catalog_bytes, extension, kind):
    project, _ = import_files(client, catalog_bytes)
    content = document_bytes(extension, "Nachtrag: Die Betriebstemperatur beträgt 25 °C.")
    response = client.post(
        f"/api/projects/{project['id']}/documents",
        data={"kind": kind, "supplier_id": "supplier-0" if kind == "offer" else ""},
        files={"file": (f"Nachtrag.{extension}", content)},
    )
    assert response.status_code == 200, response.text
    updated = response.json()
    document = updated["documents"][-1]
    assert document["kind"] == kind and document["read_complete"]
    assert "25 °C" in document["sections"][0]["text"]
    if kind == "offer":
        assert document["id"] in updated["suppliers"][0]["document_ids"]
    original = client.get(f"/api/projects/{project['id']}/documents/{document['id']}/original")
    assert original.status_code == 200 and original.content == content


def test_invalid_word_upload_does_not_change_project(client, catalog_bytes):
    project, _ = import_files(client, catalog_bytes)
    response = client.post(
        f"/api/projects/{project['id']}/documents",
        data={"kind": "reference"},
        files={"file": ("Defekt.docx", b"not a Word file")},
    )
    assert response.status_code == 400 and "DOCX" in response.json()["detail"]
    assert client.get(f"/api/projects/{project['id']}").json() == project
