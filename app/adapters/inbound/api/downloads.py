import json

from fastapi import APIRouter, Request
from fastapi.responses import Response

from app.adapters.inbound.api.project_view import comparison_diagnostics
from app.adapters.outbound.copilot.connection_trace import recent as recent_connection_checks
from app.adapters.outbound.reporting.evaluation_export import evaluation_workbook
from app.adapters.outbound.reporting.exports import catalog_workbook, export_workbook, sample_zip
from app.application.workflow.demo import create_demo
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
