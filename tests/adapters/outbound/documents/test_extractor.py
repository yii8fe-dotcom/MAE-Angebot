import asyncio
import hashlib

import httpx
import pytest

from app.adapters.outbound.documents.documents import read_document
from app.adapters.outbound.documents.extractor_adapter import (
    canonical_sections,
    extract_document,
    extractor_url,
)
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.ingestion.preprocessing import prepare_documents
from app.application.ports import document_reader
from app.domain.models import Document, Project, Run
from app.domain.pdf_extraction import canonical_read_complete


def canonical(doc):
    return {
        "schema_name": "CanonicalPdfDocument",
        "schema_version": 3,
        "source_sha256": doc.sha256,
        "source_page_count": doc.page_count,
        "provider": "navidc",
        "state": "COMPLETE",
        "pages": [
            {
                "number": n,
                "state": "COMPLETE",
                "extraction_completed": True,
                "blocks": [
                    {
                        "type": "table",
                        "cells": [{"text": "Taktzeit", "row": 0}, {"text": "28 s", "row": 0}],
                    }
                ],
                "warnings": [],
            }
            for n in range(1, doc.page_count + 1)
        ],
    }


def test_preserves_tables_marks_missing_pages_and_rejects_wrong_source():
    doc = Document(
        id="a" * 20,
        name="A.pdf",
        kind="offer",
        sha256=hashlib.sha256(b"a").hexdigest(),
        size=1,
        sections=[],
        page_count=2,
    )
    payload = canonical(doc)
    sections, _ = canonical_sections(payload, doc)
    # Complete JSON blocks stay authoritative; the text is their readable wording.
    assert sections[0].blocks == payload["pages"][0]["blocks"]
    assert sections[0].text == "| Taktzeit | 28 s |"
    assert canonical_read_complete(sections, doc.page_count)
    payload["pages"].pop()
    sections, warnings = canonical_sections(payload, doc)
    assert [section.page_number for section in sections] == [1]
    assert "Nicht erfasste PDF-Seiten: 2" in warnings[0]
    assert not canonical_read_complete(sections, doc.page_count)
    payload["source_sha256"] = "wrong"
    with pytest.raises(ValueError, match="überein"):
        canonical_sections(payload, doc)


@pytest.mark.parametrize("partial", [False, True])
def test_adapter_uses_existing_job_contract(scan_pdf, tmp_path, monkeypatch, partial):
    doc = read_document("A.pdf", scan_pdf, "offer", "pdf_extractor", tmp_path)
    payload = canonical(doc)
    if partial:
        payload["pages"][0]["state"] = "FAILED"
        payload["pages"][0]["extraction_completed"] = False
    seen = []

    def handle(req):
        seen.append(req)
        if req.url.path == "/extract/jobs":
            return httpx.Response(201, json={"attempt_id": "a" * 32})
        if req.url.path == "/extract":
            assert b'name="document_file"' in req.content
            assert req.headers["X-Extraction-Attempt-ID"] == "a" * 32
            return httpx.Response(200, text="<html>Done</html>")
        if "/extract/status/" in req.url.path:
            return httpx.Response(200, json={"committed_items": [{"run_id": "sample-run"}]})
        assert req.url.path == "/download/sample-run/document"
        return httpx.Response(200, json=payload)

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.adapters.outbound.documents.extractor_adapter.httpx.AsyncClient",
        lambda **kw: original_client(**kw, transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setenv("PDF_EXTRACTOR_URL", "http://127.0.0.1:8001")
    sections, _, provider = asyncio.run(extract_document(doc, tmp_path))
    assert len(sections) == 2 and provider == "navidc" and len(seen) == 4
    assert canonical_read_complete(sections, doc.page_count) is not partial
    assert (tmp_path / "assets" / doc.id / "extractor-canonical.json").is_file()


@pytest.mark.parametrize("page_numbers", [[2, 1], [1, 1], [0], [3], [True], ["1"]])
def test_rejects_invalid_page_ids_even_for_partial_payload(scan_pdf, tmp_path, page_numbers):
    doc = read_document("A.pdf", scan_pdf, "offer", "pdf_extractor", tmp_path)
    payload = canonical(doc)
    page = payload["pages"][0]
    payload["pages"] = [
        dict(page, number=number, extraction_completed=False) for number in page_numbers
    ]
    with pytest.raises(ValueError, match="Seitennummern"):
        canonical_sections(payload, doc)


@pytest.mark.parametrize("bad_blocks", [None, "Invented text", ["not a block"]])
def test_rejects_invalid_block_schema_on_failed_page(scan_pdf, tmp_path, bad_blocks):
    doc = read_document("A.pdf", scan_pdf, "offer", "pdf_extractor", tmp_path)
    payload = canonical(doc)
    payload["pages"][0].update(state="FAILED", extraction_completed=False, blocks=bad_blocks)
    with pytest.raises(ValueError, match="Ungültige Struktur"):
        canonical_sections(payload, doc)


def test_partial_pdf_preparation_keeps_original_content_and_visible_warning(
    scan_pdf, tmp_path, monkeypatch
):
    doc = read_document("A.pdf", scan_pdf, "offer", "pdf_extractor", tmp_path)
    payload = canonical(doc)
    payload["pages"].pop()
    payload["pages"][0].update(state="FAILED", extraction_completed=False)
    original_blocks = payload["pages"][0]["blocks"]

    async def partial_document(document, root):
        sections, warnings = canonical_sections(payload, document)
        return sections, warnings, "navidc"

    monkeypatch.setattr(document_reader(), "extract_document", partial_document)
    project = Project(
        name="Partial capture",
        is_demo=False,
        documents=[doc],
        requirements=[],
        suppliers=[],
        run=Run(context_tokens=32000, job_input_tokens=16000, output_tokens=4096),
    )
    store = ProjectStore(tmp_path)
    assert asyncio.run(prepare_documents(project, object(), store))
    assert not doc.read_complete
    assert len(doc.sections) == 1 and doc.sections[0].blocks == original_blocks
    assert doc.sections[0].text == "| Taktzeit | 28 s |"
    assert any("Nicht erfasste PDF-Seiten: 2" in warning for warning in doc.warnings)
    assert any("Seite 1" in warning and "FAILED" in warning for warning in doc.warnings)
    issues = list(project.analysis.processing_issues.values())
    assert len(issues) == 1 and issues[0].status == "blocked" and not issues[0].retryable
    assert not store.get(project.id).documents[0].read_complete


def test_empty_failed_pdf_page_is_not_invented_readable_content(scan_pdf, tmp_path):
    doc = read_document("A.pdf", scan_pdf, "offer", "pdf_extractor", tmp_path)
    payload = canonical(doc)
    for page in payload["pages"]:
        page.update(blocks=[], state="FAILED", extraction_completed=False)
    sections, warnings = canonical_sections(payload, doc)
    assert all(section.text == "" and section.blocks == [] for section in sections)
    assert not canonical_read_complete(sections, doc.page_count)
    assert len(warnings) == doc.page_count


def test_extractor_is_explicit_and_loopback_only(monkeypatch):
    monkeypatch.delenv("PDF_EXTRACTOR_URL", raising=False)
    with pytest.raises(ValueError, match="noch nicht"):
        extractor_url()


def test_cancellation_reaches_extractor(scan_pdf, tmp_path, monkeypatch):
    doc = read_document("A.pdf", scan_pdf, "offer", "pdf_extractor", tmp_path)
    cancelled = []

    def handle(req):
        if req.url.path == "/extract/jobs":
            return httpx.Response(201, json={"attempt_id": "b" * 32})
        if req.url.path == "/extract":
            raise asyncio.CancelledError()
        assert req.url.path.startswith("/extract/cancel/mae-")
        assert req.headers["X-Extraction-Attempt-ID"] == "b" * 32
        cancelled.append(req.url.path)
        return httpx.Response(200, json={"status": "cancelled"})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "app.adapters.outbound.documents.extractor_adapter.httpx.AsyncClient",
        lambda **kw: original(**kw, transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setenv("PDF_EXTRACTOR_URL", "http://127.0.0.1:8001")
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(extract_document(doc, tmp_path))
    assert len(cancelled) == 1
    monkeypatch.setenv("PDF_EXTRACTOR_URL", "https://external.example")
    with pytest.raises(ValueError, match="lokale"):
        extractor_url()
