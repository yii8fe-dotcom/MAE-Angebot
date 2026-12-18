from types import SimpleNamespace

import pypdfium2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters.inbound.api.chat import router
from app.adapters.outbound.persistence.chat_store import ChatStore
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.workflow.demo import create_demo
from app.main import value_error


@pytest.fixture
def client_and_message(tmp_path):
    projects = ProjectStore(tmp_path)
    project = create_demo()
    projects.save(project)
    other = create_demo()
    projects.save(other)
    chats = ChatStore(tmp_path)
    conversation = chats.create(project.id, "source", 7)
    message = {
        "id": "message-1",
        "conversation_id": conversation["id"],
        "status": "completed",
        "question": "Welche Lösung erfüllt die Anforderungen?",
        "answer": "## Ergebnis\nDie Lösung erfüllt die Größe [1].\n\n| Wert | Einheit |\n|---|---|\n| 20 | mm |",
        "model": "fixture",
        "citations": [{"label": "Angebot · Seite 2", "quote": "Größe 20 mm"}],
        "changes": [{"summary": "Punkte geändert", "title": "Qualität"}],
    }
    chats.save_message(message)
    app = FastAPI()
    app.add_exception_handler(ValueError, value_error)
    app.state.store = projects
    app.state.chat = SimpleNamespace(chats=chats)
    app.include_router(router)
    return TestClient(app), project, other, chats, message


def pdf_text(data):
    with pypdfium2.PdfDocument(data) as document:
        pages = []
        for page in document:
            text = page.get_textpage()
            try:
                pages.append(text.get_text_range())
            finally:
                text.close()
                page.close()
        return pages


def test_completed_answer_pdf_contains_question_answer_and_sources(client_and_message):
    client, project, _, _, message = client_and_message
    response = client.get(f"/api/projects/{project.id}/chat/messages/{message['id']}/pdf")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert "attachment" in response.headers["content-disposition"]
    assert response.content.startswith(b"%PDF-")
    text = "\n".join(pdf_text(response.content))
    for expected in (
        "Prüfversion 7",
        "Welche Lösung",
        "Die Lösung erfüllt die Größe [1]",
        "Wert",
        "Einheit",
        "[1] Angebot",
        "Größe 20 mm",
        "Punkte geändert",
        "Qualität",
    ):
        assert expected in text
    assert "|---|---|" not in text
    assert "## Ergebnis" not in text


def test_pdf_export_respects_project_ownership_and_completed_status(client_and_message):
    client, project, other, chats, message = client_and_message
    path = f"/api/projects/{other.id}/chat/messages/{message['id']}/pdf"
    assert client.get(path).status_code == 404
    message["status"] = "running"
    chats.save_message(message)
    response = client.get(f"/api/projects/{project.id}/chat/messages/{message['id']}/pdf")
    assert response.status_code == 400
    assert "abgeschlossene Chatantworten" in response.json()["detail"]
