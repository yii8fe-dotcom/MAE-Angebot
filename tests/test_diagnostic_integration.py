import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.adapters.outbound.copilot.copilot_models import resolve_budgets
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.tasks.structured_tasks import (
    ProviderTaskError,
    StructuredTaskRunner,
    TaskValidationError,
    isolated_json_call,
)
from app.application.ingestion.vision_reader import read_page
from app.application.workflow.demo import create_demo
from app.application.workflow.engine import Engine
from app.domain.evidence_models import CriteriaMappingResponse
from app.domain.models import StartRequest
from app.infrastructure.diagnostics.diagnostics import diagnostic_run, export_diagnostics

PRIVATE = "private_document_and_token_sentinel"


class SessionClient:
    def __init__(self, error=None):
        self.error = error
        self.calls = 0
        self.aborts = 0
        self.disconnects = 0
        self.options = {}

    async def create_session(self, **options):
        self.options = options
        return self

    async def send_and_wait(self, prompt, **options):
        self.calls += 1
        self.timeout = options["timeout"]
        callback = self.options["on_event"]
        callback(
            SimpleNamespace(type="assistant.message_delta", data=SimpleNamespace(delta=PRIVATE))
        )
        callback(
            SimpleNamespace(
                type="assistant.usage",
                data=SimpleNamespace(input_tokens=40, output_tokens=15, reasoning_tokens=5),
            )
        )
        if self.error is not None:
            callback(
                SimpleNamespace(
                    type="session.error",
                    data=SimpleNamespace(message=f"ETIMEDOUT {PRIVATE}", error_type="timeout"),
                )
            )
            raise self.error
        return SimpleNamespace(data=SimpleNamespace(content='{"complete":true}'))

    async def abort(self):
        self.aborts += 1

    async def disconnect(self):
        self.disconnects += 1


def report_for(tmp_path, project_id):
    report = export_diagnostics(tmp_path, project_id)
    assert not report["issues"]
    assert len(report["runs"]) == 1
    assert PRIVATE not in json.dumps(report)
    for path in (tmp_path / "diagnostics").rglob("*.jsonl"):
        assert PRIVATE not in path.read_text(encoding="utf-8")
    return report["runs"][0]


def operation_ends(report, name):
    return [
        event
        for event in report["events"]
        if event["event"] == "operation.end" and event["operation"] == name
    ]


def test_vision_timeout_keeps_original_evidence_and_sdk_counts(tmp_path, monkeypatch):
    project_id = str(uuid4())
    image = tmp_path / "page.png"
    image.write_bytes(PRIVATE.encode())
    monkeypatch.setattr("app.application.ingestion.vision_reader.render_page", lambda *_: image)
    document = SimpleNamespace(id="document-1", page_count=2)
    client = SessionClient(TimeoutError(PRIVATE))

    async def scenario():
        with diagnostic_run(tmp_path, project_id, str(uuid4())):
            await read_page(client, document, 2, "fixture", tmp_path, reasoning_effort="max")

    with pytest.raises(ProviderTaskError) as failure:
        asyncio.run(scenario())
    assert PRIVATE not in str(failure.value)
    assert client.timeout == 600
    assert client.calls == client.aborts == client.disconnects == 3
    report = report_for(tmp_path, project_id)
    assert report["status"] == "failed"
    assert report["provider_calls"]["observed_calls"] == 3
    assert len(operation_ends(report, "send_and_wait")) == 3
    assert len(operation_ends(report, "vision.call")) == 3
    assert operation_ends(report, "pdf.render")[0]["status"] == "completed"
    send = operation_ends(report, "send_and_wait")[0]
    assert send["error"]["types"] == ["TimeoutError"]
    assert "timeout" in send["error"]["categories"]
    assert send["timeout_seconds"] == 600
    call = operation_ends(report, "vision.call")[0]
    assert call["page_number"] == 2 and call["document_id"] == "document-1"
    assert call["image_bytes"] == len(PRIVATE.encode())
    assert call["sdk"]["event_counts"]["assistant.message_delta"] == 1
    assert call["sdk"]["event_counts"]["session.error"] == 1
    assert call["sdk"]["first_event_seconds"] is not None
    assert operation_ends(report, "session.abort")[0]["status"] == "completed"
    assert operation_ends(report, "session.disconnect")[0]["status"] == "completed"


def test_local_render_failure_is_distinct_from_provider_failure(tmp_path, monkeypatch):
    project_id = str(uuid4())

    def fail(*_):
        raise FileNotFoundError(PRIVATE)

    monkeypatch.setattr("app.application.ingestion.vision_reader.render_page", fail)
    client = SessionClient()

    async def scenario():
        with diagnostic_run(tmp_path, project_id, str(uuid4())):
            await read_page(client, SimpleNamespace(id="document-1"), 1, "fixture", tmp_path)

    with pytest.raises(FileNotFoundError):
        asyncio.run(scenario())
    report = report_for(tmp_path, project_id)
    assert operation_ends(report, "pdf.render")[0]["error"]["types"] == ["FileNotFoundError"]
    assert not operation_ends(report, "session.create")
    assert not client.options


def test_structured_attempts_preserve_timeout_before_friendly_error(tmp_path, monkeypatch):
    project = create_demo()
    for key, value in resolve_budgets(
        {"context_tokens": 200000, "max_output_tokens": 32768}
    ).items():
        setattr(project.run, key, value)
    project.run.model = "fixture"
    project.run.reasoning_effort = "max"
    store = ProjectStore(tmp_path)
    store.save(project)
    client = SessionClient(TimeoutError(PRIVATE))
    monkeypatch.setattr("app.application.analysis.tasks.structured_tasks.retry_delay", lambda *_: 0)

    async def scenario():
        with diagnostic_run(tmp_path, project.id, project.run.id):
            await StructuredTaskRunner(project, client, store).run(
                "mapping", "Test", {"text": PRIVATE}, CriteriaMappingResponse
            )

    with pytest.raises(ProviderTaskError) as failure:
        asyncio.run(scenario())
    assert PRIVATE not in str(failure.value)
    assert client.calls == client.aborts == client.disconnects == 3
    report = report_for(tmp_path, project.id)
    attempts = operation_ends(report, "structured.attempt")
    assert [event["attempt"] for event in attempts] == [1, 2, 3]
    assert len({event["job_id"] for event in attempts}) == 1
    assert all(event["error"]["types"] == ["TimeoutError"] for event in attempts)
    assert all(event["kind"] == "mapping" and event["timeout_seconds"] == 600 for event in attempts)
    retries = [event for event in report["events"] if event["event"] == "retry.scheduled"]
    assert [event["attempt"] for event in retries] == [1, 2]
    assert all(event["delay_seconds"] == 0 for event in retries)
    assert next(iter(project.analysis.jobs.values())).status == "failed"


def test_sdk_diagnostics_preserve_existing_usage_handler(tmp_path):
    project_id = str(uuid4())
    client = SessionClient()
    usage = {}

    async def scenario():
        with diagnostic_run(tmp_path, project_id, str(uuid4())):
            return await isolated_json_call(
                client, "fixture", "mapping", {}, PRIVATE, {}, usage=usage
            )

    assert asyncio.run(scenario()) == '{"complete":true}'
    assert usage["input_tokens"] == 40
    assert usage["output_tokens"] == 15
    assert usage["reasoning_tokens"] == 5
    assert usage["response_tokens"] == 10
    report = report_for(tmp_path, project_id)
    assert (
        operation_ends(report, "structured.call")[0]["sdk"]["event_counts"]["assistant.usage"] == 1
    )


def test_schema_error_is_classified_without_retaining_rejected_output(tmp_path):
    class InvalidClient:
        async def run_structured_task(self, *_):
            return {"complete": PRIVATE, "rows": []}

    project = create_demo()
    for key, value in resolve_budgets(
        {"context_tokens": 200000, "max_output_tokens": 32768}
    ).items():
        setattr(project.run, key, value)
    project.run.model = "fixture"
    store = ProjectStore(tmp_path)
    store.save(project)

    async def scenario():
        with diagnostic_run(tmp_path, project.id, project.run.id):
            await StructuredTaskRunner(project, InvalidClient(), store).run(
                "mapping", "Test", {}, CriteriaMappingResponse
            )

    with pytest.raises(TaskValidationError):
        asyncio.run(scenario())
    report = report_for(tmp_path, project.id)
    errors = [event for event in report["events"] if event["event"] == "validation.error"]
    assert errors
    assert all("ValidationError" in event["error"]["types"] for event in errors)
    assert all("validation" in event["error"]["categories"] for event in errors)


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "paused", "completed"])
def test_engine_records_swallowed_outcome_after_client_cleanup(tmp_path, monkeypatch, outcome):
    class Client:
        stopped = False

        async def start(self):
            if outcome == "failed":
                raise TimeoutError(PRIVATE)
            if outcome == "cancelled":
                raise asyncio.CancelledError()

        async def stop(self):
            self.stopped = True

    client = Client()
    monkeypatch.setattr("app.application.workflow.engine.new_client", lambda: client)

    async def catalogue(_):
        return {"fixture": SimpleNamespace()}

    async def prepare(project, *_):
        if outcome == "paused":
            project.run.status = "paused"
            return False
        return True

    async def complete(*_):
        return True

    monkeypatch.setattr("app.application.workflow.engine.available_models", catalogue)
    monkeypatch.setattr("app.application.workflow.engine.validate_options", lambda *_: None)
    monkeypatch.setattr(
        "app.application.workflow.engine.model_limits",
        lambda *_: {"context_tokens": 32_000, "max_output_tokens": 8192, "max_prompt_tokens": None},
    )
    monkeypatch.setattr("app.application.workflow.engine.prepare_documents", prepare)
    monkeypatch.setattr("app.application.workflow.engine.run_evidence_pipeline", complete)
    monkeypatch.setattr("app.application.workflow.engine.propose_scores", complete)
    project = create_demo()
    engine = Engine(ProjectStore(tmp_path))

    async def scenario():
        engine.start(project, StartRequest(mode="copilot", model="fixture", consent=True))
        await engine.tasks[project.id]

    asyncio.run(scenario())
    assert project.run.status == outcome
    assert client.stopped
    report = report_for(tmp_path, project.id)
    assert report["status"] == outcome
    events = report["events"]
    cleanup = operation_ends(report, "client.cleanup")[0]
    result = next(event for event in events if event["event"] == "run.result")
    assert events.index(cleanup) < events.index(result)
    assert events[-1]["event"] == "run.end"
    assert events[-1]["status"] == outcome
    if outcome == "failed":
        assert "timeout" in operation_ends(report, "client.start")[0]["error"]["categories"]
    if outcome in {"completed", "paused"}:
        assert report["budgets"]["output_budget_mode"] == "provider-maximum"
        assert report["budgets"]["effective_output_tokens"] == 8192
