import asyncio
import io
import json
import zipfile
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, Request, UploadFile
from pydantic import TypeAdapter

from app.adapters.outbound.documents.document_files import MAX_FILE_BYTES, clean_name
from app.adapters.outbound.documents.documents import make_doc, read_catalog, read_document
from app.adapters.outbound.documents.matrix_import import create_configuration, import_matrix
from app.application.analysis.tasks import live_activity
from app.application.workflow.demo import create_demo
from app.domain.decision import validate_weights
from app.domain.matrix_models import ManualRequirement, WeightScenario
from app.domain.models import Project, Section, Supplier
from app.domain.project_view import progress_view, project_view
from app.domain.requirement_coverage import uncovered_statements

router = APIRouter()


@router.get("/api/projects")
def project_list(request: Request):
    return [
        {
            "id": p.id,
            "name": p.name,
            "is_demo": p.is_demo,
            "created_at": p.created_at,
            "status": p.run.status,
            "completed": len(p.results),
        }
        for p in sorted(
            request.app.state.store.projects.values(), key=lambda p: p.created_at, reverse=True
        )
    ]


@router.get("/api/projects/latest")
def latest(request: Request, summary: bool = False):
    return project_view(request.app.state.store.latest(), summary)


@router.get("/api/projects/{project_id}")
def project_get(project_id: str, request: Request, summary: bool = False):
    return project_view(request.app.state.store.get(project_id), summary)


@router.get("/api/projects/{project_id}/progress")
def project_progress(project_id: str, request: Request):
    store = request.app.state.store
    with store.lock:
        return progress_view(store.get(project_id))


@router.get("/api/projects/{project_id}/uncovered-statements")
def project_uncovered_statements(project_id: str, request: Request):
    """Obligations and measured values of the specification without a requirement; no model."""
    store = request.app.state.store
    with store.lock:
        project = store.get(project_id)
        # A running extraction replaces both lists; later edits never change them in place.
        documents, requirements = (
            list(project.documents),
            list(project.analysis.extracted_requirements),
        )
    return uncovered_statements(documents, requirements)


@router.get("/api/projects/{project_id}/activity")
def project_activity(project_id: str, after: int = 0):
    # In-memory live protocol of the current or last run; never persisted.
    return live_activity.snapshot(project_id, max(0, after))


@router.post("/api/projects/demo")
def new_demo(request: Request):
    project = create_demo()
    request.app.state.store.save(project)
    return project


async def read_upload(upload: UploadFile):
    data = await upload.read(MAX_FILE_BYTES + 1)
    await upload.close()
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError(
            f"{clean_name(upload.filename or 'Datei')}: Bitte eine Datei mit Inhalt "
            "und höchstens 50 MB auswählen."
        )
    return data


@router.post("/api/projects/import")
async def import_project(
    request: Request,
    reference: Annotated[UploadFile, File()],
    offers: Annotated[list[UploadFile], File()],
    catalog: Annotated[UploadFile | None, File()] = None,
    name: Annotated[str, Form()] = "Neuer Angebotsvergleich",
    pdf_reader: Annotated[Literal["copilot_vision", "pdf_extractor"], Form()] = "copilot_vision",
    profile_id: Annotated[str, Form()] = "",
    standard_revision: Annotated[int | None, Form()] = None,
    manual_requirements: Annotated[str, Form()] = "[]",
    weights: Annotated[str | None, Form()] = None,
):
    if not 1 <= len(offers) <= 8:
        raise ValueError("Bitte ein bis acht Angebote auswählen.")
    if not name.strip() or len(name) > 120:
        raise ValueError("Bitte einen Projektnamen mit 1 bis 120 Zeichen eingeben.")
    ref_data = await read_upload(reference)
    matrix = None
    if catalog is None:
        matrix = request.app.state.standards.configuration(profile_id, standard_revision)
        filename = f"CGP-Standard-v{matrix.standard_snapshot.revision}.json"
        cat_data = json.dumps(
            {
                "template": matrix.template.model_dump(),
                "standard": matrix.standard_snapshot.model_dump(),
            },
            ensure_ascii=False,
        ).encode("utf-8")
    else:
        cat_data = await read_upload(catalog)
        filename = catalog.filename or "catalog"
    if matrix is not None or is_matrix_file(filename, cat_data):
        if matrix is None:
            template = await asyncio.to_thread(import_matrix, filename, cat_data)
            matrix = create_configuration(template, profile_id or None)
        template = matrix.template
        cat_doc = make_doc(
            filename,
            cat_data,
            "catalog",
            [
                Section(
                    id="matrix-template",
                    label="Matrixvorlage mit Zellquellen",
                    text=json.dumps(template.model_dump(), ensure_ascii=False),
                )
            ],
            template.warnings,
        )
        requirements = []
    else:
        cat_doc, requirements = await asyncio.to_thread(read_catalog, filename, cat_data)
    additions = TypeAdapter(list[ManualRequirement]).validate_json(manual_requirements)
    if additions and matrix is None:
        raise ValueError("Manuelle Ergänzungen benötigen eine Bewertungsmatrix.")
    if matrix:
        matrix.manual_requirements.extend(additions)
        from app.domain.matrix_validation import validate_manual_requirements

        validate_manual_requirements(matrix)
    if weights is not None:
        if matrix is None:
            raise ValueError("Eigene Gewichte benötigen eine Bewertungsmatrix.")
        scenario = WeightScenario.model_validate_json(weights)
        if scenario.id != matrix.active_scenario_id:
            raise ValueError("Die Gewichtung gehört nicht zum ausgewählten Maschinenprofil.")
        if set(scenario.sub) - {c.id for c in matrix.criteria}:
            raise ValueError("Die Gewichtung enthält unbekannte Kriterien.")
        validate_weights(scenario, matrix.criteria)
        matrix.scenarios = [scenario]
    root = request.app.state.store.directory
    ref_doc = await asyncio.to_thread(
        read_document, reference.filename or "reference", ref_data, "reference", pdf_reader, root
    )
    documents = [cat_doc, ref_doc]
    preserve_original(root, cat_doc, cat_data)
    preserve_original(root, ref_doc, ref_data)
    suppliers = []
    hashes = set()
    for index, upload in enumerate(offers):
        data = await read_upload(upload)
        doc = await asyncio.to_thread(
            read_document, upload.filename or "offer", data, "offer", pdf_reader, root
        )
        if doc.sha256 in hashes:
            raise ValueError(
                "Zwei Angebote enthalten identische Dateien. Bitte unterschiedliche Lieferantenangebote auswählen."
            )
        hashes.add(doc.sha256)
        documents.append(doc)
        preserve_original(root, doc, data)
        label = (
            Path(doc.name).stem.removeprefix("Angebot_").removeprefix("Angebot-").replace("_", " ")
        )
        suppliers.append(
            Supplier(id=f"supplier-{index}", name=label, document_id=doc.id, document_ids=[doc.id])
        )
    project = Project(
        name=name.strip(),
        is_demo=False,
        documents=documents,
        requirements=requirements,
        suppliers=suppliers,
        catalog_requirements=[r.model_copy(deep=True) for r in requirements],
        matrix=matrix,
    )
    request.app.state.store.save(project)
    return project


def is_matrix_file(filename, data):
    if Path(filename).suffix.lower() == ".xlsm":
        return True
    if Path(filename).suffix.lower() != ".xlsx":
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo("xl/workbook.xml")
            return info.file_size < 1_000_000 and b"ExplanationCriteria" in archive.read(info)
    except (zipfile.BadZipFile, KeyError):
        return False


def preserve_original(root, document, data):
    directory = root / "assets" / document.id
    directory.mkdir(parents=True, exist_ok=True)
    name = "source" + Path(document.name).suffix.lower()
    target = directory / name
    if not target.exists():
        target.write_bytes(data)
    document.original_path = f"assets/{document.id}/{name}"
