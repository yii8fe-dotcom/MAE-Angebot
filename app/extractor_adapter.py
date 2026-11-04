"""Adapter for the existing local lastenheft-extraktor HTTP contract."""

import asyncio
import json
import os
import re
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from .models import Section
from .pdf_assets import asset_dir
from .store import DATA_DIR


def extractor_url():
    url = os.environ.get("PDF_EXTRACTOR_URL", "").rstrip("/")
    if not url:
        raise ValueError(
            "Der optionale PDF-Extractor ist noch nicht verbunden. Bitte PDF_EXTRACTOR_URL auf dessen lokale Serveradresse setzen."
        )
    parsed = urlsplit(url)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in ("127.0.0.1", "localhost")
        or parsed.username
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("PDF_EXTRACTOR_URL muss eine lokale HTTP-Adresse ohne Pfad sein.")
    return url


def canonical_sections(payload, document):
    if (
        not isinstance(payload, dict)
        or payload.get("source_sha256") != document.sha256
        or payload.get("source_page_count") != document.page_count
    ):
        raise ValueError("Das Extractor-Ergebnis stimmt nicht mit der hochgeladenen PDF überein.")
    pages = payload.get("pages", [])
    if not isinstance(pages, list) or any(not isinstance(p, dict) for p in pages):
        raise ValueError("Das Extractor-Ergebnis enthält keine gültige Seitenliste.")
    numbers = [p.get("number") for p in pages]
    if any(
        type(n) is not int or not 1 <= n <= document.page_count for n in numbers
    ) or numbers != sorted(set(numbers)):
        raise ValueError(
            "Das Extractor-Ergebnis enthält ungültige, doppelte oder falsch geordnete PDF-Seitennummern."
        )
    sections, warnings = [], []
    missing = sorted(set(range(1, document.page_count + 1)) - set(numbers))
    if missing:
        warnings.append(
            "Nicht erfasste PDF-Seiten: "
            + ", ".join(map(str, missing))
            + ". Vorhandene Originalinhalte werden weiterverarbeitet."
        )
    for page in pages:
        blocks = page.get("blocks")
        if (
            not isinstance(blocks, list)
            or any(not isinstance(block, dict) for block in blocks)
            or type(page.get("extraction_completed")) is not bool
            or not isinstance(page.get("state"), str)
            or not isinstance(page.get("warnings", []), list)
        ):
            raise ValueError(f"Seite {page['number']}: Ungültige Struktur der Extractor-Antwort.")
        if not page["extraction_completed"] or page["state"] != "COMPLETE":
            warnings.append(
                f"Seite {page['number']}: Die Erfassung ist unvollständig oder ungeklärt "
                f"(Status: {page['state']}). Vorhandene Originalblöcke bleiben verfügbar."
            )
        # Preserve every block, cell, span, warning and source reference, rather than flattening tables.
        text = json.dumps(blocks, ensure_ascii=False, indent=2) if blocks else ""
        sections.append(
            Section(
                id=f"p{page['number']}",
                label=f"Seite {page['number']}",
                text=text,
                page_number=page["number"],
                blocks=blocks,
                kind="canonical",
                reader_metadata={
                    "extraction_completed": int(page["extraction_completed"]),
                    "extraction_state": page["state"],
                },
            )
        )
        warnings.extend(
            f"Seite {page['number']}: {json.dumps(w, ensure_ascii=False)}"
            for w in page.get("warnings", [])
        )
        if page.get("state") == "PARTIAL_REQUIRES_REVIEW":
            warnings.append(
                f"Seite {page['number']}: Der Extractor verlangt eine fachliche Prüfung."
            )
    return sections, warnings


def canonical_read_complete(sections, page_count):
    """Capture completeness is distinct from usable original content and technical validity."""
    return [section.page_number for section in sections] == list(range(1, page_count + 1)) and all(
        section.reader_metadata.get("extraction_completed") == 1
        and section.reader_metadata.get("extraction_state") == "COMPLETE"
        for section in sections
    )


async def extract_document(document, root=DATA_DIR):
    try:
        return await _extract(document, root)
    except (httpx.HTTPError, KeyError, TypeError) as exc:
        raise ValueError(
            "Der lokale PDF-Extractor ist nicht erreichbar oder hat kein gültiges Ergebnis geliefert. Bitte Adresse und Serverstatus prüfen."
        ) from exc


async def _extract(document, root):
    base = extractor_url()
    provider = os.environ.get("PDF_EXTRACTOR_MODEL", "navidc")
    if provider not in ("navidc", "paddleocr-vl-1.6"):
        raise ValueError("PDF_EXTRACTOR_MODEL muss navidc oder paddleocr-vl-1.6 sein.")
    job_id = "mae-" + uuid4().hex
    async with httpx.AsyncClient(
        base_url=base, timeout=httpx.Timeout(1800, connect=10), trust_env=False
    ) as http:
        registration = await http.post("/extract/jobs", json={"job_id": job_id})
        registration.raise_for_status()
        attempt_id = registration.json().get("attempt_id", "")
        if not re.fullmatch(r"[a-f0-9]{32}", attempt_id):
            raise ValueError("Der PDF-Extractor hat keine gültige Auftragskennung geliefert.")
        headers = {"X-Extraction-Job-ID": job_id, "X-Extraction-Attempt-ID": attempt_id}
        try:
            data = (asset_dir(document, root) / "source.pdf").read_bytes()
            response = await http.post(
                "/extract",
                headers=headers,
                data={"pdf_model": provider},
                files={"document_file": (document.name, data, "application/pdf")},
            )
            response.raise_for_status()
            status = await http.get(f"/extract/status/{job_id}", headers=headers)
            status.raise_for_status()
            items = status.json().get("committed_items", [])
            if len(items) != 1:
                raise ValueError(
                    "Der PDF-Extractor hat kein eindeutig veröffentlichtes Dokument geliefert."
                )
            run_id = items[0].get("run_id", "")
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", run_id) or ".." in run_id:
                raise ValueError("Ungültige Ergebniskennung des PDF-Extractors.")
            result = await http.get(f"/download/{run_id}/document")
            result.raise_for_status()
            payload = result.json()
            sections, warnings = canonical_sections(payload, document)
            (asset_dir(document, root) / "extractor-canonical.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            return sections, warnings, payload.get("provider", provider)
        except BaseException:
            try:
                cancelled = await asyncio.wait_for(
                    http.post(f"/extract/cancel/{job_id}", headers=headers), 10
                )
                cancelled.raise_for_status()
            except (httpx.HTTPError, TimeoutError):
                document.warnings.append(
                    "Der Abbruch konnte beim PDF-Extractor nicht bestätigt werden. Bitte dessen Oberfläche prüfen."
                )
            raise
