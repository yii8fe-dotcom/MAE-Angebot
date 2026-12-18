from typing import Annotated

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

router = APIRouter()


class WeightAdviceRequest(BaseModel):
    """The sub-weights of the active criteria as the user sees them, also before saving."""

    weights: dict[str, Annotated[float, Field(ge=0, le=1)]]
    scenario_id: str | None = None


@router.get("/api/projects/{project_id}/matrix/weights/advice")
def advice_state(project_id: str, request: Request):
    return request.app.state.weight_advisor.state(request.app.state.store.get(project_id))


@router.post("/api/projects/{project_id}/matrix/weights/advice", status_code=202)
async def request_advice(project_id: str, body: WeightAdviceRequest, request: Request):
    project = request.app.state.store.get(project_id)
    return request.app.state.weight_advisor.start(project, body.weights, body.scenario_id)


@router.delete("/api/projects/{project_id}/matrix/weights/advice")
async def discard_advice(project_id: str, request: Request):
    await request.app.state.weight_advisor.discard(project_id)
    return {"status": "idle"}
