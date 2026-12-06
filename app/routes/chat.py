from fastapi import APIRouter, Request

from app.application.chat.chat import ChatRequest
from app.application.chat.chat_context import source_key

router = APIRouter()


@router.get("/api/projects/{project_id}/chat")
def chat_state(project_id: str, request: Request, conversation_id: str | None = None):
    project = request.app.state.store.get(project_id)
    return request.app.state.chat.state(project, conversation_id)


@router.post("/api/projects/{project_id}/chat/conversations")
def new_chat(project_id: str, request: Request):
    project = request.app.state.store.get(project_id)
    if project.run.status not in {"completed", "completed_with_warnings"}:
        raise ValueError("Bitte zuerst die Analyse abschließen.")
    conversation = request.app.state.chat.chats.create(
        project.id, source_key(project), project.revision
    )
    return request.app.state.chat.state(project, conversation["id"])


@router.post("/api/projects/{project_id}/chat/messages", status_code=202)
async def chat_message(project_id: str, body: ChatRequest, request: Request):
    project = request.app.state.store.get(project_id)
    return request.app.state.chat.start(project, body)


@router.post("/api/projects/{project_id}/chat/messages/{message_id}/cancel")
async def cancel_message(project_id: str, message_id: str, request: Request):
    request.app.state.store.get(project_id)
    return await request.app.state.chat.cancel(project_id, message_id)
