import asyncio
import shutil
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from app.adapters.inbound.api.projects import preserve_original, read_upload
from app.adapters.outbound.documents.documents import read_document
from app.adapters.outbound.documents.pdf_assets import asset_dir, render_page
from app.application.workflow.project_changes import (
    editable,
    invalidate,
    record_change,
    supplier_document_ids,
)
from app.domain.models import Supplier

router = APIRouter()


def find_document(request, project_id, document_id):
    project = request.app.state.store.get(project_id)
    document = next((d for d in project.documents if d.id == document_id), None)
    if not document or not document.page_count:
        raise HTTPException(404, "PDF nicht gefunden.")
    return document


@router.get("/api/projects/{project_id}/documents/{document_id}/original")
def original(project_id: str, document_id: str, request: Request):
    project = request.app.state.store.get(project_id)
    document = next((d for d in project.documents if d.id == document_id), None)
    if not document:
        raise HTTPException(404, "Dokument nicht gefunden.")
    root = request.app.state.store.directory.resolve()
    path = (
        (root / document.original_path).resolve()
        if document.original_path
        else asset_dir(document, root) / "source.pdf"
    )
    if not path.is_relative_to(root) or not path.is_file():
        raise HTTPException(
            404, "Die Originaldatei ist für diesen älteren Vergleich nicht gespeichert."
        )
    return FileResponse(path, filename=document.name)


@router.get("/api/projects/{project_id}/documents/{document_id}/pages/{number}")
def page_image(project_id: str, document_id: str, number: int, request: Request):
    document = find_document(request, project_id, document_id)
    path = render_page(document, number, request.app.state.store.directory)
    return FileResponse(path, media_type="image/png")


@router.get("/api/projects/{project_id}/documents/{document_id}/images/{image_id}")
def word_image(project_id: str, document_id: str, image_id: str, request: Request):
    import io

    from PIL import Image

    from app.adapters.outbound.documents.word_reader import image_bytes

    store = request.app.state.store
    document = next((d for d in store.get(project_id).documents if d.id == document_id), None)
    image = next((i for i in document.images if i.id == image_id), None) if document else None
    if not image or image.status == "unsupported":
        raise HTTPException(404, "Kein darstellbares eingebettetes Originalbild vorhanden.")
    data = image_bytes(document, image, store.directory)
    with Image.open(io.BytesIO(data)) as original:
        output = io.BytesIO()
        original.convert("RGBA").save(output, format="PNG")
    return Response(
        output.getvalue(), media_type="image/png", headers={"X-Content-Type-Options": "nosniff"}
    )


@router.get("/api/projects/{project_id}/documents/{document_id}/canonical")
def canonical(project_id: str, document_id: str, request: Request):
    document = find_document(request, project_id, document_id)
    path = asset_dir(document, request.app.state.store.directory) / "extractor-canonical.json"
    if document.reader != "pdf_extractor" or not path.is_file():
        raise HTTPException(404, "Noch kein Extractor-Ergebnis vorhanden.")
    return FileResponse(path, media_type="application/json", filename="extractor-canonical.json")


@router.post("/api/projects/{project_id}/documents")
async def add_document(
    project_id: str,
    request: Request,
    file: Annotated[UploadFile, File()],
    kind: Annotated[Literal["reference", "offer"], Form()],
    supplier_id: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
    replaces_document_id: Annotated[str, Form()] = "",
    pdf_reader: Annotated[Literal["copilot_vision", "pdf_extractor"], Form()] = "copilot_vision",
):
    store = request.app.state.store
    previous = store.get(project_id)
    editable(previous)
    version = previous.revision
    data = await read_upload(file)
    document = await asyncio.to_thread(
        read_document, file.filename or "document", data, kind, pdf_reader, store.directory
    )
    assets = store.directory / "assets" / document.id
    # PDFs are stored under a fresh random ID while parsing; other originals only
    # when accepted. A rejected upload must not leave its own folder behind.
    created = bool(document.page_count) or not assets.exists()
    try:
        return _accept_document(
            store,
            project_id,
            version,
            document,
            data,
            kind,
            supplier_id,
            name,
            replaces_document_id,
        )
    except BaseException:
        if created:
            shutil.rmtree(assets, ignore_errors=True)
        raise


def _accept_document(
    store, project_id, version, document, data, kind, supplier_id, name, replaces_document_id
):
    # File parsing yields to the event loop; reject stale concurrent writes.
    previous = store.get(project_id)
    editable(previous)
    if previous.revision != version:
        raise ValueError(
            "Der Vergleich wurde während des Uploads geändert. Bitte erneut hochladen."
        )
    updated = previous.model_copy(deep=True)
    if any(d.id == document.id for d in updated.documents) or any(
        d.active and d.sha256 == document.sha256 for d in updated.documents
    ):
        # Identical content under another name or a new PDF ID is still a duplicate.
        raise ValueError("Diese Datei ist bereits im Vergleich vorhanden.")
    old = next((d for d in updated.documents if d.id == replaces_document_id and d.active), None)
    if replaces_document_id and (not old or old.kind != kind):
        raise ValueError("Die zu ersetzende aktive Dokumentversion wurde nicht gefunden.")
    affected = None
    if kind == "offer":
        supplier = next((s for s in updated.suppliers if s.id == supplier_id), None)
        if supplier_id and not supplier:
            raise ValueError("Unbekannter Lieferant.")
        if not supplier:
            if old:
                raise ValueError("Zum Ersetzen eines Angebots bitte dessen Lieferanten auswählen.")
            if len(updated.suppliers) >= 8:
                raise ValueError("Ein Vergleich unterstützt bis zu acht Lieferanten.")
            supplier = Supplier(
                id="supplier-" + uuid4().hex[:12],
                name=name.strip() or Path(document.name).stem,
                document_id=document.id,
                document_ids=[],
            )
            updated.suppliers.append(supplier)
        ids = supplier_document_ids(supplier)
        if old and old.id not in ids:
            raise ValueError("Die alte Angebotsversion gehört zu einem anderen Lieferanten.")
        if old:
            ids.discard(old.id)
        ids.add(document.id)
        supplier.document_ids = sorted(ids)
        if old and supplier.document_id == old.id:
            supplier.document_id = document.id
        affected = {supplier.id}
    if old:
        old.active = False
        document.revision = old.revision + 1
        document.replaces_document_id = old.id
    preserve_original(store.directory, document, data)
    updated.documents.append(document)
    invalidate(updated, affected)
    return record_change(
        store,
        previous,
        updated,
        "Dokumentversion ersetzt"
        if old
        else "Referenznachtrag ergänzt"
        if kind == "reference"
        else "Lieferantenunterlage ergänzt",
    )


class SupplierNotesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int
    internal_notes: str = Field(default="", max_length=8000)


@router.put("/api/projects/{project_id}/suppliers/{supplier_id}/notes")
def update_supplier_notes(
    project_id: str, supplier_id: str, body: SupplierNotesRequest, request: Request
):
    """Optional buyer-internal knowledge; only the relative scoring depends on it."""
    store = request.app.state.store
    previous = store.get(project_id)
    editable(previous)
    if previous.revision != body.revision:
        raise ValueError(
            "Der Vergleich wurde zwischenzeitlich geändert. Bitte den Vergleich neu laden."
        )
    updated = previous.model_copy(deep=True)
    supplier = next((s for s in updated.suppliers if s.id == supplier_id), None)
    if supplier is None:
        raise ValueError("Unbekannter Lieferant.")
    notes = body.internal_notes.strip()
    if notes == supplier.internal_notes:
        return previous
    supplier.internal_notes = notes
    if updated.matrix and any(s.points is not None for s in updated.matrix.scores):
        # Existing points do not reflect the new notes until scoring runs again.
        reason = f"Interne Lieferanteninformationen zu {supplier.name} geändert"
        if reason not in updated.analysis.scores_outdated:
            updated.analysis.scores_outdated.append(reason)
    return record_change(store, previous, updated, "Interne Lieferanteninformation geändert")
