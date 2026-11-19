import asyncio
import inspect
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from copilot.generated.rpc import Model
from copilot.tools import ToolInvocation

from app.chat import AnalysisChat, ChatRequest
from app.chat_context import AnalysisContext, ReadRequest, SearchRequest, source_key
from app.chat_store import ChatStore
from app.demo import create_demo
from app.models import Result
from app.store import ProjectStore

NEWLINE = chr(10)
TOKEN_A = "github_pat_" + "a" * 30
TOKEN_B = "github_pat_" + "b" * 30


@pytest.fixture(autouse=True)
def copilot_token(monkeypatch):
    # The chat only answers with a configured token; new_client itself is faked.
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", TOKEN_A)


def completed_project():
    project = create_demo()
    project.run.status = "completed"
    project.run.mode = "demo"
    project.run.model = "demo-fixture-v1"
    project.results = [
        Result(
            status="fulfilled",
            rationale=f"Angebot von {supplier.name} erfüllt {requirement.title}.",
            evidence=[],
            requirement_id=requirement.id,
            supplier_id=supplier.id,
            mode="demo",
            model="demo-fixture-v1",
        )
        for requirement in project.requirements
        for supplier in project.suppliers
    ]
    return project


def event(name, **data):
    return SimpleNamespace(type=SimpleNamespace(value=name), data=SimpleNamespace(**data))


class FakeSession:
    def __init__(self, owner, options):
        self.owner, self.options = owner, options

    async def send_and_wait(self, prompt, **_):
        self.owner.prompts.append(prompt)
        emit = self.options["on_event"]
        tools = {tool.name: tool for tool in self.options["tools"]}

        async def invoke(name, arguments):
            result = tools[name].handler(ToolInvocation(arguments=arguments))
            if inspect.isawaitable(result):
                result = await result
            assert result.result_type == "success", result.error
            return json.loads(result.text_result_for_llm)

        hits = await invoke("search_analysis", {"query": "Taktzeit", "kind": "document"})
        record = await invoke("read_analysis", {"source_id": hits["hits"][0]["source_id"]})
        answer = (
            "## Taktzeit"
            + NEWLINE
            + f"Die Quelle nennt die Taktzeit [[{record['id']}]]."
            + getattr(self.owner, "extra", "")
        )
        middle = len(answer) // 2
        emit(event("assistant.message_delta", delta_content=answer[:middle]))
        if self.owner.entered:
            self.owner.entered.set()
            await self.owner.release.wait()
        emit(event("assistant.message_delta", delta_content=answer[middle:]))
        emit(event("assistant.message", content=answer))
        emit(
            event(
                "assistant.usage",
                input_tokens=getattr(self.owner, "input_tokens", 1000),
                finish_reason=getattr(self.owner, "finish", "stop"),
            )
        )
        return SimpleNamespace(data=SimpleNamespace(content=answer))

    async def disconnect(self):
        self.owner.disconnected = True

    async def abort(self):
        self.owner.aborted = True


class FakeClient:
    def __init__(self):
        self.prompts, self.options = [], []
        self.stopped = self.aborted = self.disconnected = False
        self.entered = self.release = None
        self.rpc = SimpleNamespace(models=SimpleNamespace(list=self.models))

    async def start(self):
        pass

    async def stop(self):
        self.stopped = True

    async def models(self, _):
        return SimpleNamespace(
            models=[
                Model.from_dict(
                    {
                        "id": "fixture",
                        "name": "Fixture",
                        "capabilities": {
                            "limits": {
                                "max_context_window_tokens": 200000,
                                "max_prompt_tokens": 180000,
                                "max_output_tokens": 20000,
                            },
                            "supports": {},
                        },
                        "supportedReasoningEfforts": ["high"],
                        "supportedContextTiers": ["default", "long_context"],
                    }
                )
            ]
        )

    async def create_session(self, **options):
        self.options.append(options)
        return FakeSession(self, options)


def services(tmp_path):
    projects = ProjectStore(tmp_path)
    project = completed_project()
    projects.save(project)
    chats = ChatStore(tmp_path)
    return project, projects, chats, AnalysisChat(projects, chats)


def request(**changes):
    values = {
        "request_id": uuid4(),
        "question": "Was sagen die Quellen zur Taktzeit?",
        "model": "fixture",
        "reasoning_effort": "high",
        **changes,
    }
    return ChatRequest(**values)


def test_chat_sources_are_project_scoped_and_citation_marks_become_numbers():
    project = completed_project()
    inactive = project.documents[-1].model_copy(
        deep=True, update={"id": "inactive-secret", "active": False}
    )
    project.documents.append(inactive)
    context = AnalysisContext(project)
    assert not any(
        record.get("document_id") == "inactive-secret" for record in context.records.values()
    )
    assert "error" in context.read(ReadRequest(source_id="../../.env"))
    hits = context.search(SearchRequest(query="Taktzeit", kind="document"))
    identifier = hits["hits"][0]["source_id"]
    assert hits["hits"][0]["snippet"]
    result = project.results[0]
    mark = f"result:{result.requirement_id}:{result.supplier_id}"
    text, citations = context.citations(
        f"Laut Angebot [[{identifier}]] und Bewertung [[{mark}]], nicht [[erfunden]]. "
        f"Nochmals [[{identifier}]]."
    )
    assert text == "Laut Angebot [1] und Bewertung [2], nicht. Nochmals [1]."
    assert [c["source_id"] for c in citations] == [identifier, mark + ":0"]
    assert citations[0]["document_id"] == context.records[identifier]["document_id"]
    assert citations[0]["quote"] and not citations[1]["quote"]


def test_search_filters_by_supplier():
    project = completed_project()
    context = AnalysisContext(project)
    supplier = project.suppliers[0]
    hits = context.search(SearchRequest(kind="assessment", supplier=supplier.name, limit=40))
    assert hits["hits"]
    assert all(context.records[h["source_id"]]["supplier_id"] == supplier.id for h in hits["hits"])


def test_briefing_holds_the_whole_comparison_and_shrinks_to_fit():
    project = completed_project()
    context = AnalysisContext(project)
    full, level = context.briefing(10_000_000)
    assert level == 0
    for requirement in project.requirements:
        assert f"[[requirement:{requirement.id}]]" in full
    for result in project.results:
        assert f"[[result:{result.requirement_id}:{result.supplier_id}]]" in full
        assert " ".join(result.rationale.split()) in full
    smaller, smaller_level = context.briefing(len(full) // 6)
    assert smaller_level > 0 and len(smaller) < len(full)
    assert "read_analysis" in smaller
    _, minimal = context.briefing(1)
    assert minimal == 4


def test_context_read_budget_is_explicit():
    context = AnalysisContext(completed_project())
    identifier = next(iter(context.records))
    context.read_limit = 10
    assert "Kontext" in context.read(ReadRequest(source_id=identifier))["error"]
    context.read_limit = None
    assert context.read(ReadRequest(source_id=identifier))["text"]


def test_one_session_per_chat_streams_answers_and_never_changes_analysis(tmp_path, monkeypatch):
    async def scenario():
        project, projects, chats, service = services(tmp_path)
        before = project.model_dump()
        client = FakeClient()
        client.entered, client.release = asyncio.Event(), asyncio.Event()
        monkeypatch.setattr("app.chat.new_client", lambda: client)
        first_body = request()
        first = service.start(project, first_body)
        task = service.tasks[(project.id, first["id"])]
        assert service.start(project, first_body)["id"] == first["id"]
        await asyncio.wait_for(client.entered.wait(), 3)
        conversation = service.state(project, first["conversation_id"])["conversation"]
        running = conversation["messages"][0]
        assert running["status"] == "running"
        assert running["partial"].startswith("## Taktzeit")
        client.release.set()
        await task
        first = chats.message(project.id, first["id"])
        assert first["status"] == "completed", first["error"]
        assert first["answer"].startswith("## Taktzeit") and "[1]" in first["answer"]
        assert len(first["citations"]) == 1
        assert "<vergleich>" in client.prompts[0] and first["question"] in client.prompts[0]
        other_chat = chats.create(project.id, source_key(project), project.revision)
        with pytest.raises(ValueError, match="Anfragekennung"):
            service.start(
                project,
                first_body.model_copy(update={"conversation_id": UUID(other_chat["id"])}),
            )
        client.entered = None
        second = service.start(
            project, request(conversation_id=first["conversation_id"], question="Und B?")
        )
        await service.tasks[(project.id, second["id"])]
        assert chats.message(project.id, second["id"])["status"] == "completed"
        # The session stays open: a follow-up sends only the question.
        assert len(client.options) == 1 and client.prompts[1] == "Und B?"
        options = client.options[0]
        assert options["streaming"] is True and options["reasoning_effort"] == "high"
        assert options["available_tools"] == ["custom:search_analysis", "custom:read_analysis"]
        assert {tool.name for tool in options["tools"]} == {"search_analysis", "read_analysis"}
        assert options["enable_session_store"] is False
        assert project.model_dump() == before
        assert projects.get(project.id) is project
        await service.shutdown()
        assert client.stopped

    asyncio.run(scenario())


def test_a_reopened_chat_replays_its_history_in_a_new_session(tmp_path, monkeypatch):
    async def scenario():
        project, projects, chats, service = services(tmp_path)
        client = FakeClient()
        monkeypatch.setattr("app.chat.new_client", lambda: client)
        first = service.start(project, request())
        await service.tasks[(project.id, first["id"])]
        await service.shutdown()
        answer = chats.message(project.id, first["id"])["answer"]
        restarted = AnalysisChat(projects, ChatStore(tmp_path))
        second = restarted.start(
            project, request(conversation_id=first["conversation_id"], question="Und B?")
        )
        await restarted.tasks[(project.id, second["id"])]
        assert len(client.options) == 2
        assert "<verlauf>" in client.prompts[1] and answer in client.prompts[1]
        assert client.prompts[1].endswith("Frage: Und B?")
        await restarted.shutdown()

    asyncio.run(scenario())


def test_a_full_chat_asks_for_a_new_one(tmp_path, monkeypatch):
    async def scenario():
        project, _, chats, service = services(tmp_path)
        client = FakeClient()
        client.input_tokens = 10**9
        monkeypatch.setattr("app.chat.new_client", lambda: client)
        first = service.start(project, request())
        await service.tasks[(project.id, first["id"])]
        second = service.start(project, request(conversation_id=first["conversation_id"]))
        await service.tasks[(project.id, second["id"])]
        stored = chats.message(project.id, second["id"])
        assert stored["status"] == "failed" and "neuen Chat" in stored["error"]
        await service.shutdown()

    asyncio.run(scenario())


def test_an_answer_cut_at_the_output_limit_is_kept_with_a_note(tmp_path, monkeypatch):
    async def scenario():
        project, _, chats, service = services(tmp_path)
        client = FakeClient()
        client.finish = "length"
        monkeypatch.setattr("app.chat.new_client", lambda: client)
        message = service.start(project, request())
        await service.tasks[(project.id, message["id"])]
        stored = chats.message(project.id, message["id"])
        assert stored["status"] == "completed"
        assert stored["answer"].startswith("## Taktzeit")
        assert "Längengrenze" in stored["answer"]
        await service.shutdown()

    asyncio.run(scenario())


def test_cancellation_aborts_the_sdk_and_preserves_the_question(tmp_path, monkeypatch):
    async def scenario():
        project, _, chats, service = services(tmp_path)
        client = FakeClient()
        client.entered, client.release = asyncio.Event(), asyncio.Event()
        monkeypatch.setattr("app.chat.new_client", lambda: client)
        message = service.start(project, request())
        await asyncio.wait_for(client.entered.wait(), 3)
        cancelled = await service.cancel(project.id, message["id"])
        assert cancelled["status"] == "cancelled"
        assert client.aborted and client.disconnected and client.stopped
        assert chats.message(project.id, message["id"])["question"] == message["question"]
        assert project.run.status == "completed"

    asyncio.run(scenario())


def test_cancel_before_first_instruction_is_durable(tmp_path):
    async def scenario():
        project, _, chats, service = services(tmp_path)
        message = service.start(project, request())
        await service.shutdown()
        assert chats.message(project.id, message["id"])["status"] == "cancelled"

    asyncio.run(scenario())


def test_old_conversation_is_readable_but_cannot_answer_for_a_new_revision(tmp_path):
    async def scenario():
        project, _, chats, service = services(tmp_path)
        old = chats.create(project.id, source_key(project), project.revision)
        project.revision += 1
        with pytest.raises(ValueError, match="Prüfversion"):
            service.start(project, request(conversation_id=old["id"]))
        assert service.state(project)["conversation"] is None
        assert service.state(project, old["id"])["conversation"]["revision"] == 1

    asyncio.run(scenario())


def test_a_new_token_gets_a_new_session_and_a_removed_token_stops_the_chat(tmp_path, monkeypatch):
    async def scenario():
        project, _, chats, service = services(tmp_path)
        clients = []

        def open_client():
            clients.append(FakeClient())
            return clients[-1]

        monkeypatch.setattr("app.chat.new_client", open_client)
        first = service.start(project, request())
        await service.tasks[(project.id, first["id"])]
        monkeypatch.setenv("COPILOT_GITHUB_TOKEN", TOKEN_B)
        second = service.start(project, request(conversation_id=first["conversation_id"]))
        await service.tasks[(project.id, second["id"])]
        assert chats.message(project.id, second["id"])["status"] == "completed"
        # The runtime holding token A is closed; token B gets its own runtime.
        assert len(clients) == 2 and clients[0].stopped and not clients[1].stopped
        monkeypatch.delenv("COPILOT_GITHUB_TOKEN")
        with pytest.raises(ValueError, match="noch nicht verbunden"):
            service.start(project, request(conversation_id=first["conversation_id"]))
        await service.shutdown()

    asyncio.run(scenario())


def test_a_token_removed_while_queued_is_reported_as_not_connected(tmp_path, monkeypatch):
    async def scenario():
        project, _, chats, service = services(tmp_path)
        monkeypatch.setattr("app.chat.new_client", FakeClient)
        message = service.start(project, request())
        monkeypatch.delenv("COPILOT_GITHUB_TOKEN")
        await service.tasks[(project.id, message["id"])]
        stored = chats.message(project.id, message["id"])
        assert stored["status"] == "failed" and "noch nicht verbunden" in stored["error"]

    asyncio.run(scenario())


@pytest.mark.parametrize("step", ["start", "create_session"])
def test_a_slow_connection_start_is_not_reported_as_a_slow_answer(tmp_path, monkeypatch, step):
    async def scenario():
        project, _, chats, service = services(tmp_path)
        client = FakeClient()

        async def never_ready(*_args, **_kwargs):
            raise TimeoutError

        setattr(client, step, never_ready)
        monkeypatch.setattr("app.chat.new_client", lambda: client)
        message = service.start(project, request())
        await service.tasks[(project.id, message["id"])]
        stored = chats.message(project.id, message["id"])
        assert stored["status"] == "failed" and "Verbindungsaufbau" in stored["error"]
        assert "10 Minuten" not in stored["error"] and client.stopped

    asyncio.run(scenario())


def test_external_errors_cannot_expose_a_credential(tmp_path, monkeypatch):
    async def scenario():
        project, _, chats, service = services(tmp_path)

        def fail():
            raise ValueError("Provider error with token super-secret-token")

        monkeypatch.setattr("app.chat.new_client", fail)
        message = service.start(project, request())
        await service.tasks[(project.id, message["id"])]
        stored = chats.message(project.id, message["id"])
        assert stored["status"] == "failed"
        assert "super-secret-token" not in json.dumps(stored)

    asyncio.run(scenario())


def test_chat_restart_and_cross_project_access(tmp_path):
    project, _, chats, service = services(tmp_path)
    conversation = chats.create(project.id, source_key(project), 1)
    message = {
        "id": str(uuid4()),
        "conversation_id": conversation["id"],
        "status": "running",
        "question": "Frage",
        "error": None,
    }
    chats.save_message(message)
    restored = ChatStore(tmp_path)
    assert restored.message(project.id, message["id"])["status"] == "failed"
    assert restored.message("another-project", message["id"]) is None
    with pytest.raises(ValueError):
        restored.conversation("another-project", conversation["id"])
    another = chats.create("another-project", "another-key", 1)
    with pytest.raises(ValueError):
        chats.save_message({**message, "conversation_id": another["id"]})
    assert len(service.state(project)["conversation"]["messages"]) == 1


def test_chat_routes_require_a_completed_analysis_and_reject_cross_origin(client):
    project = client.get("/api/projects/latest").json()
    base = f"/api/projects/{project['id']}/chat"
    assert client.get(base).json()["ready"] is False
    response = client.post(base + "/messages", json=request().model_dump(mode="json"))
    assert response.status_code == 400
    assert "abgeschlossenen Analyse" in response.json()["detail"]
    assert (
        client.post(
            base + "/conversations", headers={"origin": "https://foreign.example"}
        ).status_code
        == 403
    )
