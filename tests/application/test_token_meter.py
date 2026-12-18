"""Every way MAE calls a model reaches the usage ledger, and a broken ledger harms nothing."""

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest

from app.adapters.outbound.documents.documents import read_document
from app.adapters.outbound.persistence.store import ProjectStore
from app.adapters.outbound.persistence.usage_store import UsageStore
from app.application import token_meter
from app.application.analysis.tasks.structured_tasks import isolated_json_call
from app.application.ports import model_provider, use_usage_sink
from app.application.token_meter import measured_run, usage_meter, usage_scope
from app.application.workflow.demo import create_demo
from app.application.workflow.engine import Engine
from app.domain.models import StartRequest
from tests.application.analysis.pipeline import test_catalogue_comparison as catalogue
from tests.application.chat import test_chat as chat
from tests.application.ingestion import test_vision as vision


def usage(**data):
    return SimpleNamespace(
        type=SimpleNamespace(value="assistant.usage"), data=SimpleNamespace(**data)
    )


@pytest.fixture
def ledger(tmp_path):
    store = UsageStore(tmp_path)
    use_usage_sink(store)
    yield store
    use_usage_sink(None)


class ReportingClient:
    """Answers every isolated call and reports its usage, also when the call then fails."""

    def __init__(self, fail=False, **data):
        self.fail, self.data = fail, data or {"input_tokens": 100, "output_tokens": 10}

    async def create_session(self, **options):
        owner = self

        class Session:
            async def send_and_wait(self, *_args, **_kwargs):
                options["on_event"](SimpleNamespace(type="session.start", data=None))
                await asyncio.sleep(0)
                options["on_event"](usage(**owner.data))
                if owner.fail:
                    raise RuntimeError("503 temporary outage")
                return SimpleNamespace(data=SimpleNamespace(content="{}"))

            async def abort(self):
                pass

            async def disconnect(self):
                pass

        return Session()


def call(client, task="mapping"):
    return isolated_json_call(client, "fixture", task, {}, "prompt", {})


def test_parallel_isolated_calls_count_for_their_own_comparison(ledger):
    async def comparison(identifier, count):
        with usage_scope(identifier, "run"):
            await asyncio.gather(*(call(ReportingClient()) for _ in range(count)))

    async def scenario():
        await asyncio.gather(comparison("a", 5), comparison("b", 3))

    asyncio.run(scenario())
    assert ledger.summary("a")["comparison"]["total_tokens"] == 550
    assert ledger.summary("b")["comparison"]["total_tokens"] == 330
    assert ledger.summary("a")["today"]["total_tokens"] == 880


def test_a_failed_call_counts_what_copilot_reported(ledger):
    async def scenario():
        with usage_scope("a"), pytest.raises(RuntimeError):
            await call(ReportingClient(fail=True))

    asyncio.run(scenario())
    assert ledger.summary("a")["comparison"]["total_tokens"] == 110


def test_missing_and_invalid_numbers_are_never_guessed(ledger):
    with usage_scope("a"):
        meter = usage_meter("analysis")
    meter(usage())
    meter(usage(input_tokens=True, output_tokens=-1, reasoning_tokens=float("nan")))
    meter(usage(input_tokens=5, output_tokens=1, copilot_usage=SimpleNamespace(total_nano_aiu=2e9)))
    comparison = ledger.summary("a")["comparison"]
    assert comparison["calls"] == 3 and comparison["incomplete_calls"] == 2
    assert comparison["total_tokens"] == 6 and comparison["credits"] == 2


def test_the_connection_test_counts_for_today_only(ledger):
    asyncio.run(call(ReportingClient(), task="connection_test"))
    summary = ledger.summary("a")
    assert summary["comparison"]["calls"] == 0
    assert [a["area"] for a in summary["today"]["areas"]] == ["connection_test"]


def test_package_comparison_counts_every_call(ledger, tmp_path):
    project = catalogue.project_fixture(3)
    client = catalogue.FakeClient()
    store = ProjectStore(tmp_path)
    with usage_scope(project.id, "run"):
        catalogue.execute(project, client, store)
    expected = sum(len(session.requests) for session in client.sessions)
    comparison = ledger.summary(project.id)["comparison"]
    assert expected > 0 and comparison["calls"] == expected
    assert comparison["total_tokens"] == expected * 2200
    steps = {s["step"]: s for s in ledger.runs(project.id)["outside"]}
    assert steps == {}
    with ledger._connect() as db:
        kinds = {row[0] for row in db.execute("SELECT DISTINCT kind FROM calls")}
        durations = [row[0] for row in db.execute("SELECT duration_ms FROM calls")]
    assert kinds == {request["task"] for s in client.sessions for request in s.requests}
    assert all(duration is not None and duration >= 0 for duration in durations)
    # Usage that arrives after its call has ended still belongs to the comparison.
    client.sessions[0].options["on_event"](usage(input_tokens=1, output_tokens=1))
    assert ledger.summary(project.id)["comparison"]["calls"] == expected + 1


def test_a_paused_and_resumed_run_adds_page_reading_and_analysis(
    ledger, scan_pdf, tmp_path, monkeypatch
):
    project = create_demo()
    project.is_demo = False
    project.suppliers = project.suppliers[:1]
    reference = read_document("R.pdf", scan_pdf, "reference", root=tmp_path)
    offer = read_document("A.pdf", scan_pdf, "offer", root=tmp_path)
    project.documents = [project.documents[0], reference, offer]
    project.suppliers[0].document_id = offer.id
    fake = vision.FakeClient()
    create = fake.create_session

    async def reporting_session(**options):
        session = await create(**options)
        send = session.send_and_wait

        async def send_and_wait(*args, **kwargs):
            answer = await send(*args, **kwargs)
            options["on_event"](usage(input_tokens=1000, output_tokens=100))
            if len(fake.calls) == 1:
                project.run.pause_requested = True
            return answer

        session.send_and_wait = send_and_wait
        return session

    fake.create_session = reporting_session
    monkeypatch.setattr(model_provider(), "new_client", lambda: fake)

    async def analyse(current, _client, store):
        await call(ReportingClient())
        store.save(current)
        return True

    monkeypatch.setattr("app.application.workflow.engine.run_evidence_pipeline", analyse)

    async def scenario():
        engine = Engine(ProjectStore(tmp_path))
        start = StartRequest(mode="copilot", model="test-vision", consent=True)
        engine.start(project, start)
        await engine.tasks[project.id]
        assert project.run.status == "paused"
        paused = ledger.summary(project.id)["comparison"]["calls"]
        assert 0 < paused < 4
        engine.start(project, start)
        await engine.tasks[project.id]

    asyncio.run(scenario())
    areas = {
        a["area"]: (a["calls"], a["total_tokens"])
        for a in ledger.summary(project.id)["comparison"]["areas"]
    }
    assert areas == {"reading": (4, 4400), "analysis": (1, 110)}
    resumed, paused = ledger.runs(project.id)["runs"]
    assert (paused["status"], resumed["status"]) == ("paused", project.run.status)
    assert [s["step"] for s in paused["steps"]] == ["reading"]
    assert [s["step"] for s in resumed["steps"]] == ["reading", "mapping"]
    assert paused["calls"] + resumed["calls"] == 5
    assert resumed["seconds"] > 0 and resumed["settings"]["scoring"]["model"] == "test-vision"


def test_the_time_of_a_call_is_measured_by_mae_itself(ledger):
    class SlowClient(ReportingClient):
        async def create_session(self, **options):
            await asyncio.sleep(0.05)
            return await super().create_session(**options)

    async def scenario():
        with usage_scope("a"):
            await call(SlowClient())

    asyncio.run(scenario())
    [step] = ledger.runs("a")["outside"]
    assert step["step"] == "mapping" and 0.05 <= step["seconds"] < 5


def test_a_run_that_ends_with_an_error_is_never_left_running(ledger):
    project = create_demo()
    project.run.status = "running"
    with pytest.raises(OSError), measured_run(project):
        raise OSError("disk full")
    [run] = ledger.runs(project.id)["runs"]
    assert run["status"] == "failed" and run["seconds"] >= 0


def test_every_round_of_every_chat_answer_counts(ledger, tmp_path, monkeypatch):
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", chat.TOKEN_A)
    answer = chat.FakeSession.send_and_wait

    async def with_tool_round(self, prompt, **options):
        self.options["on_event"](usage(input_tokens=500, output_tokens=20))
        return await answer(self, prompt, **options)

    monkeypatch.setattr(chat.FakeSession, "send_and_wait", with_tool_round)

    async def scenario():
        project, _projects, chats, service = chat.services(tmp_path)
        monkeypatch.setattr(model_provider(), "new_client", chat.FakeClient)
        conversation = None
        for question in ("Was gilt?", "Und danach?"):
            message = service.start(
                project, chat.request(question=question, conversation_id=conversation)
            )
            await service.tasks[(project.id, message["id"])]
            assert chats.message(project.id, message["id"])["status"] == "completed"
            conversation = message["conversation_id"]
        await service.shutdown()
        return project.id

    identifier = asyncio.run(scenario())
    comparison = ledger.summary(identifier)["comparison"]
    assert comparison["calls"] == 4 and comparison["input_tokens"] == 3000
    assert comparison["output_tokens"] == 40 and comparison["incomplete_calls"] == 2
    assert [a["area"] for a in comparison["areas"]] == ["chat"]


def test_a_broken_ledger_never_disturbs_the_work_and_is_logged_once(monkeypatch, caplog):
    class Broken:
        def add(self, _entry):
            raise OSError("disk full")

    monkeypatch.setattr(token_meter, "_failure_logged", False)
    use_usage_sink(Broken())
    try:
        with caplog.at_level(logging.WARNING, token_meter.__name__):
            answers = [asyncio.run(call(ReportingClient())) for _ in range(3)]
    finally:
        use_usage_sink(None)
    assert [json.loads(answer) for answer in answers] == [{}, {}, {}]
    assert len(caplog.records) == 1


def test_scripts_without_a_ledger_record_nothing():
    use_usage_sink(None)
    assert asyncio.run(call(ReportingClient())) == "{}"
