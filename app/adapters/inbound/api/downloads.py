import json
import re
import unicodedata

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from app.adapters.outbound.copilot.connection_trace import recent as recent_connection_checks
from app.adapters.outbound.reporting.evaluation_export import evaluation_workbook
from app.adapters.outbound.reporting.exports import catalog_workbook, export_workbook, sample_zip
from app.adapters.outbound.reporting.missing_information_pdf import render_missing_information_pdf
from app.application.workflow.demo import create_demo
from app.domain.project_view import comparison_diagnostics
from app.infrastructure.diagnostics.diagnostics import export_diagnostics

router = APIRouter()


@router.get("/api/projects/{project_id}/diagnostics")
def diagnostics(project_id: str, request: Request):
    store = request.app.state.store
    project = store.get(project_id)
    report = export_diagnostics(store.directory, project_id)
    # Connection checks belong to the computer, not the project; the export is
    # what users send in, so it carries the latest checks with their causes.
    report["connection_checks"] = recent_connection_checks()
    if project.run.analysis_mode == "catalogue_batched":
        report["catalogue_comparison"] = comparison_diagnostics(project)
    return Response(
        json.dumps(report, ensure_ascii=False, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="MAE-Diagnose.json"'},
    )


@router.get("/api/projects/{project_id}/export")
def export(project_id: str, request: Request):
    project = request.app.state.store.get(project_id)
    prefix = "DEMO-" if project.is_demo and project.run.mode != "copilot" else ""
    filename = "MAE-Evaluationsmatrix.xlsx" if project.matrix else "MAE-Vergleich.xlsx"
    return Response(
        evaluation_workbook(project) if project.matrix else export_workbook(project),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{prefix}{filename}"'},
    )


@router.get("/api/projects/{project_id}/report")
def report(project_id: str, request: Request):
    project = request.app.state.store.get(project_id)
    prefix = "DEMO-" if project.is_demo and project.run.mode != "copilot" else ""
    return Response(
        export_workbook(project),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{prefix}MAE-Pruefbericht.xlsx"'},
    )


@router.get("/api/projects/{project_id}/suppliers/{supplier_id}/missing-information.pdf")
def supplier_missing_information_pdf(
    project_id: str,
    supplier_id: str,
    request: Request,
    include_deviations: bool = False,
):
    project = request.app.state.store.get(project_id)
    supplier = next((item for item in project.suppliers if item.id == supplier_id), None)
    if supplier is None:
        raise HTTPException(status_code=404, detail="Lieferant nicht gefunden.")
    if project.run.status not in {"completed", "completed_with_warnings"}:
        raise HTTPException(
            status_code=409,
            detail="Der PDF-Bericht ist erst nach erfolgreichem Abschluss der Analyse verfügbar.",
        )
    try:
        content = render_missing_information_pdf(project, supplier, include_deviations)
    except Exception as error:
        raise HTTPException(
            status_code=500, detail="Der PDF-Bericht konnte nicht erstellt werden."
        ) from error

    filename = unicodedata.normalize("NFKD", supplier.name).encode("ascii", "ignore").decode()
    filename = re.sub(r"[^A-Za-z0-9._-]+", "-", filename).strip(".-") or "Lieferant"
    return Response(
        content,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="MAE-Fehlende-Angaben-{filename}.pdf"'
        },
    )


@router.get("/api/projects/{project_id}/json")
def export_json(project_id: str, request: Request):
    project = request.app.state.store.get(project_id)
    return Response(
        project.model_dump_json(indent=2),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="MAE-Projekt.json"'},
    )


@router.get("/api/examples")
def examples():
    return Response(
        sample_zip(create_demo()),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="MAE-Beispieldokumente.zip"'},
    )


@router.get("/api/template")
def template():
    return Response(
        catalog_workbook(create_demo()),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="Anforderungskatalog-Vorlage.xlsx"'},
    )
