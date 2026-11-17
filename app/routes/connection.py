import hashlib
import os
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from ..copilot_adapter import check_connection, configured

router = APIRouter()

ModelId = Annotated[str, Field(max_length=120)]


class ModelOptions(BaseModel):
    reasoning_effort: Annotated[str, Field(max_length=40)] | None
    context_tier: Literal["default", "long_context"]


class AnalysisDefaults(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid")
    model: ModelId
    reader_model: ModelId
    mapping_model: ModelId
    model_options: ModelOptions
    reader_options: ModelOptions
    mapping_options: ModelOptions
    analysis_mode: Literal["targeted", "exhaustive", "catalogue_batched"]
    text_concurrency: int = Field(ge=1, le=4)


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
    token = os.environ.get("COPILOT_GITHUB_TOKEN", "").strip()
    return hashlib.sha256(token.encode()).hexdigest() if token else ""


def has_profile_consent(request: Request) -> bool:
    try:
        stamp = _preference_path(request, "copilot-consent-v1").read_text(encoding="utf-8")
    except FileNotFoundError:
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


@router.get("/api/copilot/status")
def copilot_status(request: Request):
    try:
        defaults = AnalysisDefaults.model_validate_json(
            _preference_path(request, "analysis.json").read_text(encoding="utf-8")
        )
    except (FileNotFoundError, ValueError):
        defaults = None
    return {
        "start_defaults": defaults.model_dump(by_alias=True) if defaults else None,
        "profile_consent": has_profile_consent(request),
        "configured": configured(),
        "connected": False,
        "models": [],
        "message": "Verbindung noch nicht geprüft."
        if configured()
        else "Noch kein GitHub-Copilot-Zugang konfiguriert. Die Demo funktioniert ohne Anmeldung.",
    }


@router.post("/api/copilot/check")
async def copilot_check():
    return await check_connection()


@router.get("/api/extractor/status")
def extractor_status():
    from ..extractor_adapter import extractor_url

    try:
        url = extractor_url()
        return {
            "configured": True,
            "url": url,
            "model": os.environ.get("PDF_EXTRACTOR_MODEL", "navidc"),
        }
    except ValueError:
        return {"configured": False, "url": None, "model": None}
