import asyncio
import inspect
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from copilot.generated.rpc import Model
from copilot.tools import ToolInvocation

from app.chat import AnalysisChat, ChatRequest
from app.chat_context import AnalysisContext, ChatAnswer, ReadRequest, SearchRequest, source_key
from app.chat_store import ChatStore
from app.demo import create_demo
from app.store import ProjectStore


def completed_project():
    project = create_demo()
    project.run.status = "completed"
    project.run.mode = "demo"
    project.run.model = "demo-fixture-v1"
    return project


class FakeSession:
    def __init__(self, owner, options):
        self.owner, self.options = owner, options

    async def send_and_wait(self, prompt, **_):
        self.owner.prompts.append(json.loads(prompt))
        if self.owner.entered:
            self.owner.entered.set()
            await self.owner.release.wait()
        tools = {tool.name: tool for tool in self.options["tools"]}

        async def invoke(name, arguments):
            result = tools[name].handler(ToolInvocation(arguments=arguments))
            if inspect.isawaitable(result):
                result = await result
            assert result.result_type == "success", result.error
            return json.loads(result.text_result_for_llm)

        hits = await invoke("search_analysis", {"query": "Taktzeit", "kind": "document"})
        record = await invoke("read_analysis", {"source_id": hits["hits"][0]["source_id"]})
        quote = record["text"][:80]
        value = {
            "complete": True,
            "answer": f"Die gelesene Quelle nennt: {quote} [1]",
            "citations": [{"source_id": record["id"], "quote": quote}],
        }
        if len(self.owner.prompts) <= getattr(self.owner, "invalid_replies", 0):
            value["citations"][0]["quote"] += " Ergänzung, die nicht in der Quelle steht."
        return SimpleNamespace(data=SimpleNamespace(content=json.dumps(value, ensure_ascii=False)))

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
    return ChatRequest(
        request_id=uuid4(),
        question="Was sagen die Quellen zur Taktzeit?",
        model="fixture",
        reasoning_effort="high",
        **changes,
    )


def test_chat_sources_are_project_scoped_and_citations_are_verified():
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
    record = context.records[identifier]
    answer = ChatAnswer(
        complete=True,
        answer="Belegt [1]",
        citations=[{"source_id": identifier, "quote": record["text"][:30]}],
    )
    with pytest.raises(ValueError, match="Quellenangabe"):
        context.validate(answer)
    context.read(ReadRequest(source_id=identifier))
    assert context.validate(answer)[0]["document_id"] == record["document_id"]
    answer.citations[0].quote = "Erfundenes Zitat, das in keiner Quelle steht."
    with pytest.raises(ValueError, match="Quellenangabe"):
        context.validate(answer)


def test_context_budget_is_explicit_and_does_not_mark_unread_sources_as_seen():
    context = AnalysisContext(completed_project())
    identifier = next(iter(context.records))
    context.read_limit = 10
    result = context.read(ReadRequest(source_id=identifier))
    assert "Context budget" in result["error"]
    assert identifier not in context.seen
    context.read_limit = 100000
    result = context.read(ReadRequest(source_id=identifier))
    assert result["text"] == context.records[identifier]["text"]
    assert identifier in context.seen


def test_followup_reuses_full_chat_history_and_never_changes_analysis(tmp_path, monkeypatch):
    async def scenario():
        project, projects, chats, service = services(tmp_path)
        before = project.model_dump()
        client = FakeClient()
        monkeypatch.setattr("app.chat.new_client", lambda: client)
        first_body = request()
        first = service.start(project, first_body)
        task = service.tasks[(project.id, first["id"])]
        duplicate = service.start(project, first_body)
        assert duplicate["id"] == first["id"]
        await task
        first = chats.message(project.id, first["id"])
        assert first["status"] == "completed", first["error"]
        assert first["citations"]
        other_chat = chats.create(project.id, source_key(project), project.revision)
        with pytest.raises(ValueError, match="Anfragekennung"):
            service.start(
                project,
                first_body.model_copy(update={"conversation_id": UUID(other_chat["id"])}),
            )
        second = service.start(project, request(conversation_id=first["conversation_id"]))
        await service.tasks[(project.id, second["id"])]
        assert client.prompts[1]["conversation"][0]["answer"] == first["answer"]
        assert client.options[0]["reasoning_effort"] == "high"
        assert client.options[0]["available_tools"] == [
            "custom:search_analysis",
            "custom:read_analysis",
        ]
        assert {tool.name for tool in client.options[0]["tools"]} == {
            "search_analysis",
            "read_analysis",
        }
        assert client.options[0]["enable_session_store"] is False
        assert project.model_dump() == before
        assert projects.get(project.id) is project
        assert (
            len(ChatStore(tmp_path).conversation(project.id, first["conversation_id"])["messages"])
            == 2
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("invalid_replies, expected", [(1, "completed"), (2, "failed")])
def test_invalid_citations_get_one_correction_without_relaxing_validation(
    tmp_path, monkeypatch, invalid_replies, expected
):
    async def scenario():
        project, _, chats, service = services(tmp_path)
        client = FakeClient()
        client.invalid_replies = invalid_replies
        monkeypatch.setattr("app.chat.new_client", lambda: client)
        message = service.start(project, request())
        await service.tasks[(project.id, message["id"])]
        result = chats.message(project.id, message["id"])
        assert result["status"] == expected
        assert len(client.prompts) == 2
        assert "Quellenangabe" in client.prompts[1]["validation_error"]
        if expected == "failed":
            assert result["answer"] is None
            assert not result["citations"]
        else:
            assert result["citations"]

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
