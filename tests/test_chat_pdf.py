from types import SimpleNamespace

import pypdfium2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.chat_pdf import chat_answer_pdf
from app.chat_store import ChatStore
from app.demo import create_demo
from app.main import value_error
from app.routes.chat import router
from app.store import ProjectStore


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


def test_pdf_long_answer_paginates_without_losing_end():
    message = {
        "status": "completed",
        "question": "Frage",
        "answer": "\n\n".join(
            f"Abschnitt {i}: genügend langer Text zur Prüfung." for i in range(160)
        ),
        "citations": [],
    }
    pages = pdf_text(chat_answer_pdf("Projekt", 1, message))
    assert len(pages) > 1
    assert "Abschnitt 0:" in pages[0]
    assert "Abschnitt 159:" in pages[-1]


def test_markdown_table_spans_pages_and_retains_all_cells():
    rows = [
        f"| Anforderung {i} | **Nicht erfüllt** | {'Langer Nachweis. ' * 35} Ende {i} |"
        for i in range(24)
    ]
    answer = "\n".join(["## Liste", "| Anforderung | Status | Frage |", "|---|---|---|", *rows])
    pages = pdf_text(
        chat_answer_pdf(
            "Projekt",
            1,
            {
                "status": "completed",
                "question": "Frage",
                "answer": answer,
                "citations": [],
            },
        )
    )
    text = "\n".join(pages)
    assert len(pages) > 2
    assert (
        sum("Anforderung" in page and "Status" in page and "Frage" in page for page in pages) >= 2
    )
    for i in range(24):
        assert f"Anforderung {i}" in text
        assert f"Ende {i}" in text
    assert "**Nicht erfüllt**" not in text
    assert "Nicht erfüllt" in text


def test_markdown_lists_escape_html_and_wide_tables_keep_all_columns():
    answer = (
        "### Ergebnis\n- **Wichtig**: <Prüfung>\n1. Zweiter Punkt\n\n"
        "| A | B | C | D | E |\n|---|---|---|---|---|\n| 1 | 2 | 3 | 4 | 5 |"
    )
    text = "\n".join(
        pdf_text(
            chat_answer_pdf(
                "Projekt",
                1,
                {
                    "status": "completed",
                    "question": "Frage",
                    "answer": answer,
                    "citations": [],
                },
            )
        )
    )
    assert "Ergebnis" in text and "###" not in text
    assert "Wichtig: <Prüfung>" in text
    assert "Zweiter Punkt" in text
    assert "E: 5" in text
