import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_failures import ProviderTaskError
from app.application.workflow.demo import create_demo
from app.application.workflow.engine import Engine
from app.domain.evidence_models import CriteriaMappingResponse
from app.domain.model_policy import resolve_budgets
from app.infrastructure.diagnostics.diagnostics import diagnostic_run, export_diagnostics

PRIVATE = "private_provider_payload_marker"
REPLY = {"complete": True, "rows": []}


def fixture(tmp_path):
    project = create_demo()
    for key, value in resolve_budgets(
        {"context_tokens": 200000, "max_output_tokens": 32768}
    ).items():
        setattr(project.run, key, value)
    project.run.model = "fixture"
    project.run.status = "running"
    project.run.text_concurrency = 2
    store = ProjectStore(tmp_path)
    store.save(project)
    return project, store


def events_for(tmp_path, project):
    report = export_diagnostics(tmp_path, project.id)
    assert PRIVATE not in json.dumps(report)
    assert not report["issues"]
    return [event for run in report["runs"] for event in run["events"]]


def test_job_resume_and_cache_are_distinct_from_in_call_retries(tmp_path):
    class Model:
        calls = 0

        async def run_structured_task(self, *_):
            self.calls += 1
            if self.calls == 1:
                raise ValueError("TLS handshake failed " + PRIVATE)
            return REPLY

    project, store = fixture(tmp_path)
    model = Model()

    async def scenario():
        with diagnostic_run(tmp_path, project.id, str(uuid4())), pytest.raises(ProviderTaskError):
            await StructuredTaskRunner(project, model, store).run(
                "mapping", "Test", {}, CriteriaMappingResponse
            )
        with diagnostic_run(tmp_path, project.id, str(uuid4())):
            runner = StructuredTaskRunner(project, model, store)
            first = await runner.run("mapping", "Test", {}, CriteriaMappingResponse)
            cached = await runner.run("mapping", "Test", {}, CriteriaMappingResponse)
            assert first == cached

    asyncio.run(scenario())
    assert model.calls == 2
    events = events_for(tmp_path, project)
    lifecycle = [event for event in events if event["event"] == "job.lifecycle"]
    assert sorted(event["disposition"] for event in lifecycle) == ["cache_reused", "new", "resumed"]
    assert len({event["job_id"] for event in lifecycle}) == 1
    assert len({event["job_execution_id"] for event in lifecycle}) == 3
    attempts = [
        event
        for event in events
        if event["event"] == "operation.start" and event["operation"] == "structured.attempt"
    ]
    assert sorted(event["job_attempt"] for event in attempts) == [1, 2]
    assert [event["retry_attempt"] for event in attempts] == [1, 1]
    assert not any(event["event"] == "retry.scheduled" for event in events)
    queued = [event for event in events if event["event"] == "job.acquired"]
    assert {event["queue_kind"] for event in queued} == {"job_lock", "provider_slot"}
    assert all(event["wait_seconds"] >= 0 and event["job_id"] for event in queued)


def test_each_in_call_retry_retains_job_and_execution_correlation(tmp_path, monkeypatch):
    class Session:
        def __init__(self, client):
            self.client = client

        async def send_and_wait(self, *_args, **_kwargs):
            self.client.calls += 1
            if self.client.calls == 1:
                raise TimeoutError(PRIVATE)
            return SimpleNamespace(data=SimpleNamespace(content=json.dumps(REPLY)))

        async def abort(self):
            pass

        async def disconnect(self):
            pass

    class Client:
        calls = 0

        async def create_session(self, **_):
            return Session(self)

    project, store = fixture(tmp_path)
    monkeypatch.setattr("app.application.analysis.tasks.structured_tasks.retry_delay", lambda *_: 0)

    async def scenario():
        with diagnostic_run(tmp_path, project.id, project.run.id):
            await StructuredTaskRunner(project, Client(), store).run(
                "mapping", "Test", {}, CriteriaMappingResponse
            )

    asyncio.run(scenario())
    events = events_for(tmp_path, project)
    calls = [
        event
        for event in events
        if event["event"] == "operation.start" and event["operation"] == "send_and_wait"
    ]
    assert [event["retry_attempt"] for event in calls] == [1, 2]
    assert [event["job_attempt"] for event in calls] == [1, 2]
    assert len({event["job_id"] for event in calls}) == 1
    assert len({event["job_execution_id"] for event in calls}) == 1


def test_independent_provider_failures_survive_peer_cleanup_cancellation(tmp_path):
    class Session:
        def __init__(self, client):
            self.client = client
            self.index = None

        async def send_and_wait(self, prompt, **_):
            self.index = json.loads(prompt)["source_data"]["index"]
            self.client.started += 1
            if self.client.started == 2:
                self.client.ready.set()
            await self.client.ready.wait()
            raise ValueError("TLS handshake failed " + PRIVATE)

        async def abort(self):
            pass

        async def disconnect(self):
            if self.index == 1:
                await asyncio.Event().wait()

    class Client:
        def __init__(self):
            self.started = 0
            self.ready = asyncio.Event()

        async def create_session(self, **_):
            return Session(self)

    project, store = fixture(tmp_path)

    async def scenario():
        with diagnostic_run(tmp_path, project.id, project.run.id):
            runner = StructuredTaskRunner(project, Client(), store)
            with pytest.raises(ProviderTaskError):
                await runner.map(
                    range(2),
                    lambda i: runner.run("mapping", "Test", {"index": i}, CriteriaMappingResponse),
                )

    asyncio.run(scenario())
    events = events_for(tmp_path, project)
    original = [
        event
        for event in events
        if event.get("failure_origin") == "provider" and event.get("error_id")
    ]
    assert len({event["job_id"] for event in original}) == 2
    assert len({event["error_id"] for event in original}) == 2
    snapshot = next(event for event in events if event["event"] == "failure.first_observed")
    assert len(snapshot["active_jobs"]) == 2
    assert {job["job_id"] for job in snapshot["active_jobs"]} == {
        event["job_id"] for event in original
    }
    sends = [
        event
        for event in events
        if event["event"] == "operation.end" and event["operation"] == "send_and_wait"
    ]
    assert len(sends) == 2 and all(event["status"] == "failed" for event in sends)
    cancelled = [event for event in events if event["event"] == "pool.item_cancelled"]
    assert len(cancelled) == 1
    assert cancelled[0]["cancellation"]["source"] == "peer_failure"
    assert cancelled[0]["cancellation"]["attribution"] == "taskgroup_failure_propagation"
    assert cancelled[0]["cancellation"]["cause_error_ids"]
    assert "call_id" not in cancelled[0]
    trigger = cancelled[0]["cancellation"]
    assert trigger["trigger_job_execution_id"] != cancelled[0]["job_execution_id"]
    assert trigger["trigger_call_id"] != cancelled[0]["last_call_id"]
    job_cancel = next(
        event
        for event in events
        if event["event"] == "job.error"
        and event.get("job_execution_id") == cancelled[0]["job_execution_id"]
    )
    assert job_cancel["cancellation"]["source"] == "peer_failure"
    assert {job.status for job in project.analysis.jobs.values()} == {"failed", "cancelled"}


@pytest.mark.parametrize("source", ["user", "shutdown", "unknown"])
def test_cancellation_source_follows_explicit_engine_request_to_pool_children(tmp_path, source):
    class Model:
        def __init__(self):
            self.started = 0
            self.ready = asyncio.Event()

        async def run_structured_task(self, *_):
            self.started += 1
            if self.started == 2:
                self.ready.set()
            await asyncio.Event().wait()

    project, store = fixture(tmp_path)

    async def scenario():
        model = Model()
        engine = Engine(store)
        with diagnostic_run(tmp_path, project.id, project.run.id):
            runner = StructuredTaskRunner(project, model, store)
            task = asyncio.create_task(
                runner.map(
                    range(3),
                    lambda i: runner.run("mapping", "Test", {"index": i}, CriteriaMappingResponse),
                )
            )
            engine.tasks[project.id] = task
            await model.ready.wait()
            if source == "user":
                await engine.control(project, "cancel")
            elif source == "shutdown":
                await engine.shutdown()
            else:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    asyncio.run(scenario())
    events = events_for(tmp_path, project)
    cancelled = [event for event in events if event["event"] == "pool.item_cancelled"]
    assert len(cancelled) == 2
    assert all(event["cancellation"]["source"] == source for event in cancelled)
    assert not any(event["cancellation"].get("candidate_source") for event in cancelled)
    assert len(project.analysis.jobs) == 2
    assert all(job.status == "cancelled" for job in project.analysis.jobs.values())
