"""Authenticated loopback bridge; credentials never pass through the browser."""

import asyncio
import secrets
from dataclasses import dataclass, field
from queue import Queue
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.adapters.inbound.desktop.desktop_settings import SettingsStore

router = APIRouter()


@dataclass
class DesktopBridge:
    settings: SettingsStore
    port: int
    secret: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    instance_id: str = field(default_factory=lambda: secrets.token_hex(16))
    commands: Queue = field(default_factory=Queue)
    stop_state: str = "idle"

    @property
    def cookie_name(self):
        return f"mae_desktop_{self.port}"

    @property
    def launch_url(self):
        return f"http://127.0.0.1:{self.port}/desktop/open/{self.secret}"

    def authorized(self, request: Request) -> bool:
        return secrets.compare_digest(request.cookies.get(self.cookie_name, ""), self.secret)


def active_work(app) -> bool:
    return any(
        not task.done()
        for owner in (app.state.engine, app.state.chat, app.state.weight_advisor)
        for task in tuple(owner.tasks.values())
    )


@router.get("/desktop/open/{key}")
def desktop_open(key: str, request: Request):
    bridge = getattr(request.app.state, "desktop", None)
    if not bridge or not secrets.compare_digest(key, bridge.secret):
        raise HTTPException(404, "Startlink nicht gültig. Bitte MAE-Agent.exe öffnen.")
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(bridge.cookie_name, bridge.secret, httponly=True, samesite="strict")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.get("/api/desktop/status")
def desktop_status(request: Request):
    bridge = getattr(request.app.state, "desktop", None)
    from app.infrastructure.release import APP_VERSION, release_version

    return {"desktop": bool(bridge), "version": APP_VERSION, "release": release_version()}


@router.post("/api/desktop/action/{action}", status_code=202)
async def desktop_action(
    action: Literal["settings", "open-data", "open-browser", "stop"], request: Request
):
    bridge = getattr(request.app.state, "desktop", None)
    if not bridge or not bridge.authorized(request):
        raise HTTPException(403, "Bitte die Anwendung über MAE-Agent.exe öffnen.")
    if action == "stop":
        if bridge.stop_state not in ("pending", "stopping"):
            bridge.stop_state = "pending"
            bridge.commands.put(action)
        # Keep the request alive through native confirmation. A cancelled exit must
        # never close the page; graceful server shutdown drains this response first.
        for _ in range(300):
            if bridge.stop_state != "pending":
                break
            await asyncio.sleep(0.1)
        return {
            "queued": True,
            "close_window": bridge.stop_state == "stopping",
            "pending": bridge.stop_state == "pending",
        }
    bridge.commands.put(action)
    return {"queued": True}
