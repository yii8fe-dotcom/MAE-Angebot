import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.adapters.outbound.copilot.connection_trace import recent as recent_connection_checks
from app.adapters.outbound.copilot.connection_trace import render_text as render_trace
from app.adapters.outbound.copilot.copilot_adapter import (
    check_connection,
    configured,
    credential_generation,
    credential_stamp,
)
from app.support.connection_test import connection_test


@asynccontextmanager
async def _lifespan(_app):
    try:
        yield
    finally:
        await connection_test.shutdown()


router = APIRouter(lifespan=_lifespan)

ModelId = Annotated[str, Field(max_length=120)]


class ModelOptions(BaseModel):
    reasoning_effort: Annotated[str, Field(max_length=40)] | None
    context_tier: Literal["default", "long_context"]


class AnalysisDefaults(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid")
    model: ModelId
    reader_model: ModelId
    mapping_model: ModelId
    # Optional: preferences saved by earlier versions do not contain it.
    scoring_model: ModelId = ""
    model_options: ModelOptions
    reader_options: ModelOptions
    mapping_options: ModelOptions
    scoring_options: ModelOptions = ModelOptions(reasoning_effort=None, context_tier="default")
    analysis_mode: Literal["targeted", "exhaustive", "catalogue_batched"]
    text_concurrency: int = Field(ge=1, le=4)


class ConnectionTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: UUID | None = None
    model: ModelId | None = None
    options: ModelOptions | None = None


def _preference_path(request: Request, name: str) -> Path:
    return request.app.state.store.directory / "preferences" / name


def _write_preference(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _access_stamp() -> str:
    return credential_stamp()


def has_profile_consent(request: Request) -> bool:
    try:
        stamp = _preference_path(request, "copilot-consent-v1").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        # Missing or unreadable counts as not granted; it never blocks a check.
        return False
    return bool(stamp) and stamp == _access_stamp()


def remember_consent(request: Request):
    _write_preference(_preference_path(request, "copilot-consent-v1"), _access_stamp())


@router.delete("/api/copilot/start-consent")
def revoke_consent(request: Request):
    _preference_path(request, "copilot-consent-v1").unlink(missing_ok=True)
    return {"profile_consent": False}


@router.put("/api/copilot/start-defaults")
def save_defaults(body: AnalysisDefaults, request: Request):
    _write_preference(
        _preference_path(request, "analysis.json"), body.model_dump_json(by_alias=True)
    )
    return {"saved": True}


def _defaults(request: Request):
    try:
        return AnalysisDefaults.model_validate_json(
            _preference_path(request, "analysis.json").read_text(encoding="utf-8")
        )
    except (FileNotFoundError, ValueError):
        return None


@router.get("/api/copilot/status")
def copilot_status(request: Request):
    defaults = _defaults(request)
    return {
        "start_defaults": defaults.model_dump(by_alias=True) if defaults else None,
        "profile_consent": has_profile_consent(request),
        # Changes whenever the token changes, so the page can drop a stale result.
        "credential": credential_generation(),
        "configured": configured(),
        "connected": False,
        "models": [],
        "message": "Verbindung noch nicht geprüft."
        if configured()
        else "Noch kein GitHub-Copilot-Zugang konfiguriert. Die Demo funktioniert ohne Anmeldung.",
    }


@router.post("/api/copilot/check")
async def copilot_check(request: Request):
    credential = credential_generation()
    result = await check_connection()
    if credential_generation() != credential:
        # The token changed during the check: its result belongs to the old one.
        result = {
            "configured": configured(),
            "connected": False,
            "models": [],
            "message": "Der Zugang wurde während der Prüfung geändert. Bitte die Verbindung erneut prüfen.",
        }
    return {
        **result,
        "profile_consent": has_profile_consent(request),
        "credential": credential_generation(),
    }


@router.get("/api/copilot/check-log")
def connection_check_log():
    """The latest connection checks of this computer, also those from the settings window."""
    traces = recent_connection_checks()
    return {"traces": [{**trace, "text": render_trace(trace)} for trace in traces[:3]]}


@router.post("/api/copilot/connection-test", status_code=202)
async def start_connection_test(request: Request, body: ConnectionTestRequest | None = None):
    if not configured():
        raise HTTPException(409, "Bitte zuerst den GitHub-Copilot-Zugang einrichten.")
    if any(not task.done() for task in request.app.state.engine.tasks.values()):
        raise HTTPException(409, "Eine Analyse läuft. Bitte den Verbindungstest danach starten.")
    body = body or ConnectionTestRequest()
    store = request.app.state.store
    project = store.get(str(body.project_id)) if body.project_id else store.latest()
    if project is None:
        raise HTTPException(404, "Für den Diagnoseexport fehlt ein Vergleich.")
    defaults = _defaults(request)
    model = body.model or (defaults.model if defaults else None)
    options = body.options or (
        defaults.model_options
        if defaults and defaults.model == model
        else ModelOptions(reasoning_effort=None, context_tier="default")
    )
    if not connection_test.start(store.directory, project.id, model, options.model_dump()):
        raise HTTPException(409, "Ein Verbindungstest läuft bereits.")
    return connection_test.snapshot()


@router.get("/api/copilot/connection-test")
async def connection_test_status():
    return connection_test.snapshot()


@router.get("/api/extractor/status")
def extractor_status():
    from app.adapters.outbound.documents.extractor_adapter import extractor_url

    try:
        url = extractor_url()
        return {
            "configured": True,
            "url": url,
            "model": os.environ.get("PDF_EXTRACTOR_MODEL", "navidc"),
        }
    except ValueError:
        return {"configured": False, "url": None, "model": None}
