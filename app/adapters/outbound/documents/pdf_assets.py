"""Original PDF storage and deterministic page rendering; no text extraction."""

import hashlib
import threading
from pathlib import Path
from uuid import uuid4

import pypdfium2 as pdfium

from app.adapters.outbound.documents.document_files import MAX_FILE_BYTES, clean_name
from app.adapters.outbound.persistence.store import DATA_DIR
from app.domain.models import Document
from app.infrastructure.budgeting import BudgetExceededError

RENDER_DPI = 200
MAX_PAGE_PIXELS = 32_000_000
_PDFIUM_LOCK = threading.Lock()  # PDFium must not run on concurrent threads.


class PageRenderError(BudgetExceededError):
    """One page cannot become a page image; only that page remains an open point."""

    @property
    def issue_reason(self):
        # The message is code-owned and names the cause for this page.
        return str(self)


def page_pixels(width: float, height: float) -> float:
    return width * height * (RENDER_DPI / 72) ** 2


def asset_dir(document: Document, root: Path = DATA_DIR) -> Path:
    if len(document.id) != 20 or not all(c in "0123456789abcdef" for c in document.id):
        raise ValueError("Ungültige PDF-Dokument-ID.")
    return root / "assets" / document.id


def prepare_pdf(name, data, kind, reader="copilot_vision", root: Path = DATA_DIR):
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError("Eine PDF darf höchstens 50 MB groß sein.")
    if reader not in ("copilot_vision", "pdf_extractor"):
        raise ValueError("Bitte einen unterstützten PDF-Leseweg wählen.")
    try:
        with _PDFIUM_LOCK, pdfium.PdfDocument(data) as pdf:
            count = len(pdf)
            if not 1 <= count <= 500:
                raise ValueError("Der Prototyp unterstützt 1 bis 500 Seiten pro PDF.")
            # Reject before any page is read and billed; a later run would stop at this page.
            oversized = [
                index + 1
                for index in range(count)
                if page_pixels(*pdf.get_page_size(index)) > MAX_PAGE_PIXELS
            ]
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(
            "Die PDF konnte nicht geöffnet werden. Bitte eine gültige, unverschlüsselte Datei verwenden."
        ) from exc
    if oversized:
        raise ValueError(
            "PDF-Seite "
            + ", ".join(map(str, oversized))
            + " überschreitet bei 200 dpi das Bildlimit von 32 Millionen Pixeln "
            "(z. B. Großformatzeichnung). Bitte diese Seiten getrennt oder in kleinerem "
            "Format bereitstellen; es wird nicht automatisch verkleinert."
        )
    digest = hashlib.sha256(data).hexdigest()
    doc = Document(
        id=uuid4().hex[:20],
        name=clean_name(name),
        kind=kind,
        sections=[],
        sha256=digest,
        size=len(data),
        reader=reader,
        page_count=count,
        read_complete=False,
    )
    directory = asset_dir(doc, root)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "source.pdf").write_bytes(data)
    return doc


def render_page(document: Document, page_number: int, root: Path = DATA_DIR) -> Path:
    if not 1 <= page_number <= document.page_count:
        raise ValueError("Ungültige PDF-Seitennummer.")
    directory = asset_dir(document, root)
    output = directory / f"page-{page_number}.png"
    with _PDFIUM_LOCK:
        if output.exists():
            return output
        with pdfium.PdfDocument(directory / "source.pdf") as pdf:
            failed = PageRenderError(
                f"PDF-Seite {page_number} konnte nicht als Seitenbild erzeugt werden "
                "und bleibt als offener Punkt am Original zu prüfen."
            )
            try:
                pdf.init_forms()
                page = pdf[page_number - 1]
            except pdfium.PdfiumError as error:
                raise failed from error
            try:
                width, height = page.get_size()
                if page_pixels(width, height) > MAX_PAGE_PIXELS:
                    # Recoverable per page: the run continues and the page stays an open point.
                    raise PageRenderError(
                        f"PDF-Seite {page_number} überschreitet bei 200 dpi das Bildlimit von "
                        "32 Millionen Pixeln. Sie wird nicht automatisch verkleinert und bleibt "
                        "als offener Punkt am Original zu prüfen."
                    )
                try:
                    bitmap = page.render(scale=RENDER_DPI / 72)
                except pdfium.PdfiumError as error:
                    raise failed from error
                temporary = output.with_suffix(f".{uuid4().hex}.tmp")
                try:
                    with bitmap.to_pil() as image:
                        image.save(temporary, format="PNG")
                    temporary.replace(output)
                finally:
                    temporary.unlink(missing_ok=True)
                    bitmap.close()
            finally:
                page.close()
    return output
