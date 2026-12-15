import logging
import sqlite3

from fastapi import APIRouter, Request

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/api/usage")
def token_usage(request: Request, project_id: str | None = None):
    """AI Credits and tokens Copilot reported for one comparison, today and this month."""
    try:
        return {"available": True, **request.app.state.usage.summary(project_id)}
    except sqlite3.Error as error:
        logger.debug("Token-Verbrauch nicht lesbar (%s).", type(error).__name__)
        empty = dict.fromkeys(("since", "comparison", "today", "month"))
        return {"available": False, **empty}
