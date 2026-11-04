import os

from fastapi import APIRouter

from ..copilot_adapter import check_connection, configured

router = APIRouter()


@router.get("/api/copilot/status")
def copilot_status():
    return {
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
