"""Adapter for the existing local lastenheft-extraktor HTTP contract."""

import asyncio
import json
import os
import re
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from app.adapters.outbound.documents.pdf_assets import asset_dir
from app.adapters.outbound.persistence.store import DATA_DIR
from app.domain.models import Section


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
        # The blocks keep every cell, span, warning and source reference. The section
        # text is their readable original wording, so verbatim quotes can be checked.
        text = "\n\n".join(t for t in (block_text(block) for block in blocks) if t)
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


_TEXT_KEYS = ("text", "markdown", "content", "caption")
_CHILD_KEYS = ("blocks", "children", "items", "paragraphs", "lines", "spans")
_STRUCTURAL_KEYS = {"type", "id", "block_id", "state", "kind", "role"}


def _strings(value, key=None):
    if isinstance(value, str):
        if key not in _STRUCTURAL_KEYS and value.strip():
            yield value
    elif isinstance(value, dict):
        for child_key, child in value.items():
            yield from _strings(child, child_key)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child, key)


def _cell_column(cell):
    for key in ("col", "column", "column_index"):
        if type(cell.get(key)) is int:
            return cell[key]
    return None


def _cell_text(cell):
    if isinstance(cell, str):
        return cell
    return block_text(cell) if isinstance(cell, dict) else ""


def _table_text(rows):
    lines = ["| " + " | ".join(" ".join(c.split()) for c in row) + " |" for row in rows if row]
    if len(lines) > 1:
        lines.insert(1, "|" + " --- |" * max(len(row) for row in rows))
    return "\n".join(lines)


def _cells_table(cells):
    grouped = {}
    for cell in cells:
        row = cell.get("row", cell.get("row_index"))
        grouped.setdefault(row if type(row) is int else None, []).append(cell)
    order = sorted(k for k in grouped if k is not None) + ([None] if None in grouped else [])
    positions = [_cell_column(c) for c in cells if _cell_column(c) is not None]
    base = min(positions, default=0)
    width = max(positions, default=-1) - base + 1
    rows = []
    for key in order:
        entries = grouped[key]
        if all(_cell_column(c) is not None for c in entries):
            # Keep explicit column positions: a missing cell stays an empty column
            # instead of shifting the following values one column to the left.
            positioned = {_cell_column(c) - base: block_text(c) for c in entries}
            rows.append([positioned.get(i, "") for i in range(width)])
        else:
            rows.append([block_text(c) for c in entries])
    return _table_text(rows)


def block_text(block):
    """Readable original wording of one canonical block; the JSON block stays authoritative."""
    parts = [
        block[key] for key in _TEXT_KEYS if isinstance(block.get(key), str) and block[key].strip()
    ]
    cells = block.get("cells")
    if isinstance(cells, list) and cells and all(isinstance(c, dict) for c in cells):
        parts.append(_cells_table(cells))
    rows = block.get("rows")
    if isinstance(rows, list) and rows:
        if all(isinstance(r, dict) and isinstance(r.get("cells"), list) for r in rows):
            rows = [r["cells"] for r in rows]
        if all(isinstance(r, list) for r in rows):
            parts.append(_table_text([[_cell_text(c) for c in r] for r in rows]))
    # Nested original content is always kept, also below a caption or heading of the
    # parent; only a child text identical to an already included part is skipped.
    for key in _CHILD_KEYS:
        children = block.get(key)
        if isinstance(children, list):
            for text in (block_text(c) for c in children if isinstance(c, dict)):
                if text and text not in parts:
                    parts.append(text)
    if not parts and any(_strings(block)):
        # Unknown block shape with text: keep its complete original data readable.
        parts.append(json.dumps(block, ensure_ascii=False))
    return "\n".join(parts)


def stored_extraction_current(document, root=DATA_DIR):
    """Reuse a stored canonical result of this exact PDF that already covers every page.

    A page whose capture finished but needs review (e.g. PARTIAL_REQUIRES_REVIEW) is a
    final result; a failed or unprocessed page (extraction_completed false) is not and
    stays eligible for a new extraction on resume.
    """
    if [s.page_number for s in document.sections] != list(range(1, document.page_count + 1)):
        return False
    if any(s.reader_metadata.get("extraction_completed") != 1 for s in document.sections):
        return False
    try:
        payload = json.loads(
            (asset_dir(document, root) / "extractor-canonical.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return False
    return (
        isinstance(payload, dict)
        and payload.get("source_sha256") == document.sha256
        and payload.get("source_page_count") == document.page_count
    )


_EXTRACTOR_WARNING = re.compile(r"^(Nicht erfasste PDF-Seiten: |Seite \d+: )")


def replace_extractor_warnings(existing, new):
    """A new extraction result replaces, never appends to, the previous result's warnings."""
    kept = [w for w in existing if not _EXTRACTOR_WARNING.match(w)]
    return list(dict.fromkeys([*kept, *new]))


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
