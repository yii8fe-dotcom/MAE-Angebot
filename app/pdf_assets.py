"""Original PDF storage and deterministic page rendering; no text extraction."""

import hashlib
import threading
from pathlib import Path
from uuid import uuid4

import pypdfium2 as pdfium

from .documents import MAX_FILE_BYTES, clean_name
from .models import Document
from .store import DATA_DIR

RENDER_DPI = 200
_PDFIUM_LOCK = threading.Lock()  # PDFium must not run on concurrent threads.


def asset_dir(document: Document, root: Path = DATA_DIR) -> Path:
    if len(document.id) != 20 or not all(c in "0123456789abcdef" for c in document.id):
        raise ValueError("Ungültige PDF-Dokument-ID.")
    return root / "assets" / document.id


def prepare_pdf(name, data, kind, reader="copilot_vision", root: Path = DATA_DIR):
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError("Eine PDF darf höchstens 10 MB groß sein.")
    if reader not in ("copilot_vision", "pdf_extractor"):
        raise ValueError("Bitte einen unterstützten PDF-Leseweg wählen.")
    try:
        with _PDFIUM_LOCK, pdfium.PdfDocument(data) as pdf:
            count = len(pdf)
            if not 1 <= count <= 100:
                raise ValueError("Der Prototyp unterstützt 1 bis 100 Seiten pro PDF.")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(
            "Die PDF konnte nicht geöffnet werden. Bitte eine gültige, unverschlüsselte Datei verwenden."
        ) from exc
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
            pdf.init_forms()
            page = pdf[page_number - 1]
            width, height = page.get_size()
            if width * height * (RENDER_DPI / 72) ** 2 > 32_000_000:
                raise ValueError(
                    "Diese großformatige PDF-Seite überschreitet das Bildlimit bei 200 dpi. Sie wird nicht automatisch verkleinert."
                )
            bitmap = page.render(scale=RENDER_DPI / 72)
            temporary = output.with_suffix(f".{uuid4().hex}.tmp")
            try:
                with bitmap.to_pil() as image:
                    image.save(temporary, format="PNG")
                temporary.replace(output)
            finally:
                temporary.unlink(missing_ok=True)
                bitmap.close()
                page.close()
    return output
