import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.adapters.inbound.api import (
    analysis,
    chat,
    connection,
    documents,
    downloads,
    matrix,
    projects,
    usage,
    weight_advice,
)
from app.adapters.inbound.api.desktop_bridge import router as desktop_router
from app.adapters.outbound.documents.document_files import MAX_FILE_BYTES
from app.adapters.outbound.persistence.chat_store import ChatStore
from app.adapters.outbound.persistence.matrix_standard import MatrixStandardStore
from app.adapters.outbound.persistence.portable_run import open_store
from app.adapters.outbound.persistence.store import ROOT
from app.adapters.outbound.persistence.usage_store import UsageStore
from app.application.chat.chat import AnalysisChat
from app.application.evaluation.weight_advice import WeightAdvisor
from app.application.ports import use_usage_sink
from app.application.workflow.demo import create_demo
from app.application.workflow.engine import Engine
from app.bootstrap import wire
from app.infrastructure.diagnostics.diagnostics import flush_diagnostics
from app.infrastructure.release import APP_VERSION

wire()


@asynccontextmanager
async def lifespan(app):
    app.state.store = open_store()
    app.state.standards = MatrixStandardStore(app.state.store.directory)
    app.state.engine = Engine(app.state.store)
    app.state.usage = UsageStore(app.state.store.directory)
    use_usage_sink(app.state.usage)
    app.state.chat = AnalysisChat(app.state.store, ChatStore(app.state.store.directory))
    app.state.weight_advisor = WeightAdvisor(app.state.store)
    if not app.state.store.latest():
        app.state.store.save(create_demo())
    yield
    paused = (
        [p.id for p in app.state.store.projects.values() if p.run.status == "running"]
        if getattr(app.state, "desktop", None)
        else []
    )
    await app.state.engine.shutdown()
    await app.state.chat.shutdown()
    await app.state.weight_advisor.shutdown()
    use_usage_sink(None)
    for identifier in paused:
        project = app.state.store.get(identifier)
        project.run.status = "paused"
        project.run.error = (
            "Die Anwendung wurde geschlossen. Der gespeicherte Fortschritt kann fortgesetzt werden."
        )
        app.state.store.save(project)
    await flush_diagnostics()


app = FastAPI(title="MAE Agent", version=APP_VERSION, lifespan=lifespan)
# Loopback names only: no test or single-label hosts that a LAN resolver could rebind.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
# A separate frontend dev server is opt-in and never trusted by the desktop app.
DEV_ORIGINS = {"http://127.0.0.1:5173", "http://localhost:5173"}


@app.middleware("http")
async def local_access(request: Request, call_next):
    if request.url.path.startswith("/api"):
        desktop = getattr(request.app.state, "desktop", None)
        if desktop and request.url.path != "/api/health" and not desktop.authorized(request):
            return JSONResponse(
                {"detail": "Bitte die Oberfläche über MAE-Agent.exe öffnen."}, status_code=403
            )
        origin = request.headers.get("origin")
        allowed = {str(request.base_url).rstrip("/")}
        if not desktop and os.environ.get("MAE_DEV_ORIGINS") == "1":
            allowed |= DEV_ORIGINS
        if origin and origin not in allowed:
            return JSONResponse(
                {"detail": "Diese Anfrage stammt nicht von der lokalen Oberfläche."},
                status_code=403,
            )
        try:
            length = int(request.headers.get("content-length", "0"))
        except ValueError:
            return JSONResponse({"detail": "Ungültige Uploadgröße."}, status_code=400)
        # Catalogue, reference and eight offers, plus multipart framing.
        if length > 10 * MAX_FILE_BYTES + 1024 * 1024:
            return JSONResponse({"detail": "Der Upload ist zu groß."}, status_code=413)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    if request.url.path.startswith("/api"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(ValueError)
async def value_error(_request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.exception_handler(KeyError)
async def missing(_request, _exc):
    return JSONResponse({"detail": "Vergleich nicht gefunden."}, status_code=404)


@app.get("/api/health")
def health(request: Request):
    from app.infrastructure.release import release_version

    result = {
        "ok": True,
        "app": "MAE Agent",
        "server": "FastAPI / Uvicorn",
        "version": APP_VERSION,
        "release": release_version(),
    }
    desktop = getattr(request.app.state, "desktop", None)
    if desktop:
        result["desktop_instance"] = desktop.instance_id
    return result


for router in (
    projects.router,
    analysis.router,
    chat.router,
    downloads.router,
    connection.router,
    documents.router,
    matrix.router,
    usage.router,
    weight_advice.router,
    desktop_router,
):
    app.include_router(router)

web = ROOT / "web"
app.mount("/assets", StaticFiles(directory=web / "assets", check_dir=False), name="assets")


@app.get("/favicon.svg")
def favicon():
    return FileResponse(web / "favicon.svg", media_type="image/svg+xml")


@app.get("/")
def frontend():
    if not (web / "index.html").is_file():
        return JSONResponse(
            {
                "message": "Die Oberfläche fehlt. Bitte mit uv run python scripts/build_frontend.py bauen.",
                "api": "/docs",
            },
            status_code=503,
        )
    return FileResponse(web / "index.html")
