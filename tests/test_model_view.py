"""Model inputs carry original text and meaningful layout, not raw OOXML formatting."""

import io
import json
import zipfile

from app.catalogue_comparison import offer_projection
from app.document_structure import SourceBundle, source_units, structure_payload
from app.documents import read_document
from app.evidence_models import SourceFragment
from app.model_view import compact_fragment

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
RPR = (
    '<w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial"/><w:color w:val="1F1F1F"/>'
    '<w:sz w:val="22"/><w:lang w:val="de-DE"/></w:rPr>'
)
STYLES = f"""<w:styles xmlns:w="{W}">
<w:style w:type="paragraph" w:styleId="Normal"><w:name w:val="Normal"/>{RPR}</w:style>
<w:style w:type="paragraph" w:styleId="berschrift1"><w:name w:val="heading 1"/>
<w:basedOn w:val="Normal"/><w:pPr><w:numPr><w:numId w:val="1"/></w:numPr>
<w:outlineLvl w:val="0"/></w:pPr></w:style>
<w:style w:type="paragraph" w:styleId="berschrift2"><w:name w:val="heading 2"/>
<w:basedOn w:val="berschrift1"/><w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="1"/>
</w:numPr><w:outlineLvl w:val="1"/></w:pPr></w:style>
<w:style w:type="paragraph" w:styleId="Aufzaehlung"><w:name w:val="Aufzählung"/></w:style>
</w:styles>"""
NUMBERING = f"""<w:numbering xmlns:w="{W}">
<w:abstractNum w:abstractNumId="0">
<w:lvl w:ilvl="0"><w:start w:val="3"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1"/></w:lvl>
<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2"/></w:lvl>
</w:abstractNum>
<w:abstractNum w:abstractNumId="1">
<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%1)"/></w:lvl>
</w:abstractNum>
<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>
<w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>
</w:numbering>"""


def p(text, style=None, num=None):
    props = f'<w:pStyle w:val="{style}"/>' if style else ""
    if num:
        props += f'<w:numPr><w:ilvl w:val="0"/><w:numId w:val="{num}"/></w:numPr>'
    props = f"<w:pPr>{props}</w:pPr>" if props else ""
    return f'<w:p>{props}<w:r>{RPR}<w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def cell(text):
    return f'<w:tc><w:tcPr><w:tcW w:w="3000" w:type="dxa"/></w:tcPr>{p(text)}</w:tc>'


def table(rows):
    body = "".join("<w:tr>" + "".join(cell(c) for c in row) + "</w:tr>" for row in rows)
    grid = "".join('<w:gridCol w:w="3000"/>' for _ in rows[0])
    return f"<w:tbl><w:tblGrid>{grid}</w:tblGrid>{body}</w:tbl>"


def word(body):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(
            "word/document.xml", f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'
        )
        archive.writestr("word/styles.xml", STYLES)
        archive.writestr("word/numbering.xml", NUMBERING)
    return stream.getvalue()


def lastenheft():
    return read_document(
        "Lastenheft.docx",
        word(
            p("Fördertechnik", "berschrift1")
            + p("Der Auftragnehmer liefert:")
            + p("Rollenbahn", "Aufzaehlung", num=2)
            + p("Steuerung", "Aufzaehlung", num=2)
            + p("Technische Daten", "berschrift2")
            + table([["Merkmal", "Sollwert", "Einheit"], ["Länge", "1200", "mm"]])
            + p("Sicherheit", "berschrift1")
        ),
        "reference",
    )


def elements_by_text(document):
    payload = structure_payload(document, source_units(document))
    return payload, {e["text"]: e for e in payload["elements"] if e["text"]}


def test_structure_elements_carry_heading_levels_and_visible_list_numbers():
    _, elements = elements_by_text(lastenheft())
    assert elements["Fördertechnik"]["layout"]["heading_level"] == 1
    # Word renders "3" and "3.1"; the run text alone contains no number at all.
    assert elements["Fördertechnik"]["layout"]["list"]["label"] == "3"
    assert elements["Technische Daten"]["layout"]["heading_level"] == 2
    assert elements["Technische Daten"]["layout"]["list"]["label"] == "3.1"
    assert elements["Sicherheit"]["layout"]["list"]["label"] == "4"
    assert elements["Rollenbahn"]["layout"]["list"]["label"] == "a)"
    assert elements["Steuerung"]["layout"]["list"]["label"] == "b)"
    assert elements["Steuerung"]["layout"]["style"] == "Aufzählung"
    assert "layout" not in elements["Der Auftragnehmer liefert:"]


def test_table_cells_name_their_column_and_row_headers_and_table():
    payload, elements = elements_by_text(lastenheft())
    value = elements["1200"]
    assert value["kind"] == "table_cell"
    assert value["layout"]["table_cell"] == {
        "row": 2,
        "column": 2,
        "first_row_text": "Sollwert",
        "first_column_text": "Länge",
    }
    table = next(e for e in payload["elements"] if e.get("layout", {}).get("table"))
    assert table["layout"]["table"] == {"rows": 2, "columns": 3}
    assert value["parent_element"] == table["id"]


def test_model_inputs_omit_raw_formatting_but_keep_citation_identity():
    document = lastenheft()
    units = source_units(document)
    raw = json.dumps(
        [
            structure_payload(document, units),
            SourceBundle(id="b", topic="t", role="content", primary=list(units.values())).payload(),
            offer_projection([document]),
        ],
        ensure_ascii=False,
    )
    for marker in ("rFonts", "tcW", "gridCol", "style_ids", "reader_metadata", "source_path"):
        assert marker not in raw
    from app.model_view import alias_resolver

    sections = offer_projection([document])[0]["sections"]
    # Short aliases reach the model and resolve to exactly the source sections.
    resolver = alias_resolver([document])
    shown = [s for s in document.sections if s.text.strip() or s.kind in ("table", "image")]
    assert [resolver[(document.id, s["id"])] for s in sections] == [s.id for s in shown]
    assert [s["text"] for s in sections] == [s.text for s in shown]
    assert all(len(s["id"]) <= 5 and "label" not in s for s in sections)
    payload = structure_payload(document, units)
    assert all(e["section_id"] in {s.id for s in document.sections} for e in payload["elements"])


def test_compact_fragment_remains_a_valid_source_fragment():
    fragment = next(iter(source_units(lastenheft()).values()))
    assert "blocks" in fragment.provenance
    compact = compact_fragment(fragment)
    assert "blocks" not in compact["provenance"]
    restored = SourceFragment.model_validate(compact)
    assert restored.model_dump(exclude={"provenance"}) == fragment.model_dump(
        exclude={"provenance"}
    )


def test_structure_payload_stays_proportional_to_the_original_text():
    rows = [["Merkmal", "Sollwert", "Einheit", "Bemerkung"]]
    rows += [[f"Parameter {i}", str(i * 25), "mm", "Toleranz ±0,1"] for i in range(1, 13)]
    body = ""
    for chapter in range(8):
        body += p(f"Anlagenteil {chapter}", "berschrift1")
        body += "".join(
            p(f"Baugruppe {chapter}.{i} ist für Dauerbetrieb auszulegen.", "Aufzaehlung", num=2)
            for i in range(8)
        )
        body += table(rows)
    document = read_document("Gross.docx", word(body), "reference")
    text = sum(len(s.text.encode()) for s in document.sections)

    def size(value):
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())

    # With raw formatting both inputs were over 100x this text. Very short table cells
    # keep a per-element overhead, so the bound is generous but far below that.
    assert size(structure_payload(document, source_units(document))) < 25 * text
    assert size(offer_projection([document])) < 25 * text


def test_offer_view_is_compact_but_keeps_table_and_heading_context():
    """Offers travel with every comparison call; a 50-page offer must stay well in budget."""
    from pathlib import Path

    root = (
        Path(__file__).resolve().parents[1]
        / "evaluation/cases/grossprojekt-montagezentrum/documents"
    )
    path = root / "Angebot_Atlas_Anlagenbau.docx"
    document = read_document(path.name, path.read_bytes(), "offer")
    projection = offer_projection([document])
    size = len(json.dumps(projection, ensure_ascii=False, separators=(",", ":")))
    text = sum(len(s.text) for s in document.sections)
    assert size < 3.5 * text
    sections = projection[0]["sections"]
    # Body cells name their column header and row label, so a value stays attributable.
    body = [
        s
        for s in sections
        if "cell" in s and not s["cell"].startswith("r1c") and not s["cell"].endswith("c1")
    ]
    assert body and all("column_header" in s and "row_label" in s for s in body)
    # Headings keep their level so numbered chapters (e.g. 9.2.8) stay recognisable.
    assert any("heading" in s for s in sections)
    assert not any(s["text"] == "" and "kind" not in s for s in sections)


def test_read_image_content_reaches_the_model_once():
    """A completed reading travels as sections; images[] only adds its reading state."""
    from app.models import Document, DocumentImage, Section

    transcription = "Taktzeit 82 s | Verfügbarkeit 98,5 %"
    description = "Blockschaltbild: Zuführung, Fügestation und Prüfstation in Reihe."
    document = Document(
        id="offer",
        name="Angebot.docx",
        kind="offer",
        sha256="x",
        size=1,
        sections=[
            Section(id="p1", label="Absatz", text="Leistungsübersicht"),
            Section(id="img", label="Bild 1", text=transcription, kind="image"),
            Section(
                id="img-description",
                label="Bild 1 · KI-Beschreibung",
                text=description,
                kind="visual_description",
                parent_id="img",
            ),
            Section(id="raw", label="Bild 2", text="", kind="image"),
        ],
        images=[
            DocumentImage(
                id="img",
                section_id="img",
                source_part="word/document.xml",
                asset_part="word/media/image1.png",
                sha256="a" * 64,
                status="completed",
                transcription=transcription,
                description=description,
                uncertainties=["Fußnote unleserlich"],
            ),
            DocumentImage(
                id="raw",
                section_id="raw",
                source_part="word/document.xml",
                status="unsupported",
                reason="Bildformat ohne vorhandenen Renderer nicht darstellbar.",
            ),
        ],
    )
    projection = offer_projection([document])
    raw = json.dumps(projection, ensure_ascii=False)
    assert raw.count(transcription) == 1 and raw.count(description) == 1
    kinds = {s["id"]: s.get("kind") for s in projection[0]["sections"]}
    assert kinds == {"e1": "text", "e2": "image", "e3": "visual_description", "e4": "image"}
    # Reading state that no section carries stays visible to the model.
    assert projection[0]["images"] == [
        {"section_id": "e2", "status": "completed", "uncertainties": ["Fußnote unleserlich"]},
        {
            "section_id": "e4",
            "status": "unsupported",
            "reason": "Bildformat ohne vorhandenen Renderer nicht darstellbar.",
        },
    ]
