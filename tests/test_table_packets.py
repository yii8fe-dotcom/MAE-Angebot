"""Large Word tables stay sendable under the packet cap (Diagnose 2026-11-18, v0.1.6)."""

import io
import json
import zipfile
from types import SimpleNamespace

from app.adapters.outbound.documents.documents import read_document
from app.application.analysis.pipeline.document_structure import (
    _windows,
    source_units,
    structure_payload,
)
from app.application.analysis.prompts.prompt_registry import STRUCTURE, SYSTEM
from app.application.analysis.retrieval import fragment_payloads
from app.application.analysis.tasks.structured_tasks import TaskBudget, make_prompt
from app.domain.evidence_models import DocumentStructureResponse
from app.infrastructure.budgeting import MAX_CALL_INPUT_BYTES

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def word_table(rows, cols=4, words=6):
    cell = "<w:tc><w:p><w:r><w:t>{}</w:t></w:r></w:p></w:tc>"
    body = ["<w:p><w:r><w:t>Lastenheft</w:t></w:r></w:p>", "<w:tbl>"]
    for r in range(rows):
        body.append(
            "<w:tr>"
            + "".join(cell.format(f"R{r} C{c} " + "Anforderung " * words) for c in range(cols))
            + "</w:tr>"
        )
    body.append("</w:tbl>")
    document = (
        f'<?xml version="1.0" encoding="UTF-8"?><w:document {W}><w:body>'
        + "".join(body)
        + "</w:body></w:document>"
    )
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
    main = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/'
            'package/2006/content-types"><Default Extension="rels" ContentType="application/'
            'vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" '
            f'ContentType="application/xml"/><Override PartName="/word/document.xml" '
            f'ContentType="{main}"/></Types>',
        )
        archive.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.'
            'openxmlformats.org/package/2006/relationships"><Relationship Id="r1" '
            f'Type="{rel}" Target="word/document.xml"/></Relationships>',
        )
        archive.writestr("word/document.xml", document)
    return buffer.getvalue()


def test_a_400_row_table_is_windowed_within_the_cap():
    document = read_document("lastenheft.docx", word_table(400), "reference")
    units = source_units(document)
    budget = TaskBudget(1_000_000, 872_000, 128_000)
    windows = _windows(document, units, SimpleNamespace(budget=budget))
    assert sum(len(w) for w in windows) == len(units) and len(windows) > 1
    table_id = next(i for i, f in units.items() if f.provenance.get("kind") == "table")
    for window in windows:
        prompt = make_prompt(
            "document_structuring",
            STRUCTURE,
            structure_payload(document, window),
            DocumentStructureResponse,
            budget,
        )
        assert len((SYSTEM + prompt).encode()) <= MAX_CALL_INPUT_BYTES
        if table_id in window:
            elements = json.loads(prompt)["source_data"]["elements"]
            [table] = [e for e in elements if e["provenance"].get("kind") == "table"]
            block = table["provenance"]["blocks"][0]
            present = {f.section_id for f in window.values()}
            # Only rows with cells in this window; the others are counted, not sent.
            assert all(
                set(cell["element_ids"]) & present for row in block["rows"] for cell in row["cells"]
            )
            assert block["rows_in_other_packets"] == 400 - len(block["rows"])


def test_packets_that_hold_the_whole_table_keep_every_row():
    document = read_document("klein.docx", word_table(5), "reference")
    payloads = fragment_payloads(source_units(document).values())
    [table] = [p for p in payloads if p["provenance"].get("kind") == "table"]
    block = table["provenance"]["blocks"][0]
    assert len(block["rows"]) == 5 and "rows_in_other_packets" not in block
