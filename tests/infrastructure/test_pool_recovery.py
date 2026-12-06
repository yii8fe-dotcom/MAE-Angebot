"""Bounded item recovery keeps validated checkpoints and never returns map holes."""

import asyncio
from collections import Counter
from uuid import uuid4

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.evidence_pipeline import run_evidence_pipeline
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_failures import ProviderTaskError, StaleTaskError
from app.domain.evidence_models import CriteriaMappingResponse
from app.infrastructure.diagnostics import diagnostics
from app.infrastructure.work_pool import IncompletePoolError, PauseRequested, bounded_map
from tests.application.analysis.pipeline.test_evidence_pipeline import FakeModel, fixture_project


def item_error():
    return ProviderTaskError(
        "Sicherer Providerfehler",
        recoverable_for_item=True,
        provider_failure_reason="transport_interrupted",
        retry_exhaustion="application_attempt_limit",
    )


def recoverable(error):
    return isinstance(error, ProviderTaskError) and error.recoverable_for_item


def test_default_pool_still_fails_fast():
    async def scenario():
        started, cancelled = [], []
        ready = asyncio.Event()

        async def work(index):
            started.append(index)
            if len(started) == 2:
                ready.set()
            await ready.wait()
            if index == 0:
                raise item_error()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(index)
                raise

        with pytest.raises(ProviderTaskError):
            await bounded_map(range(10), work, limit=2)
        assert started == [0, 1] and cancelled == [1]

    asyncio.run(scenario())


def test_one_recoverable_failure_keeps_independent_work_and_never_returns_partial_map():
    async def scenario():
        started, finished = [], []
        progress = 0

        async def work(index):
            nonlocal progress
            started.append(index)
            await asyncio.sleep(0)
            if index == 2:
                raise item_error()
            finished.append(index)
            progress += 1
            return index * 2

        with pytest.raises(IncompletePoolError) as caught:
            await bounded_map(
                range(8), work, limit=3, recoverable=recoverable, provider_progress=lambda: progress
            )
        error = caught.value
        assert sorted(started) == list(range(8))
        assert sorted(finished) == [0, 1, 3, 4, 5, 6, 7]
        assert (error.completed_count, error.failed_count, error.not_started_count) == (7, 1, 0)
        assert error.stop_reason == "item_failures"
        assert len(error.original_errors) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("draining_success", [False, True])
def test_outage_stops_new_dispatch_but_drains_existing_tasks(draining_success):
    async def scenario():
        started, cancelled = [], []
        progress = 0

        async def work(index):
            nonlocal progress
            started.append(index)
            try:
                await asyncio.sleep(0)
                if index < 4 or not draining_success:
                    raise item_error()
                progress += 1
                return index
            except asyncio.CancelledError:
                cancelled.append(index)
                raise

        with pytest.raises(IncompletePoolError) as caught:
            await bounded_map(
                range(30),
                work,
                limit=4,
                recoverable=recoverable,
                provider_progress=lambda: progress,
            )
        error = caught.value
        assert not cancelled
        assert 4 <= len(started) <= 7  # threshold plus at most limit - 1 in flight
        assert error.not_started_count == 30 - len(started)
        assert error.completed_count + error.failed_count == len(started)
        assert error.stop_reason == "provider_failure_limit"
        assert error.completed_count == (len(started) - 4 if draining_success else 0)

    asyncio.run(scenario())


def test_cache_successes_do_not_reset_provider_outage_guard():
    async def scenario():
        started = []
        items = ["fail", "cache", "cache", "fail", "cache", "fail", "fresh"]

        async def work(item):
            started.append(item)
            if item == "fail":
                raise item_error()
            return item

        with pytest.raises(IncompletePoolError) as caught:
            await bounded_map(
                items, work, limit=1, recoverable=recoverable, provider_progress=lambda: 0
            )
        assert started == items[:-1]
        assert caught.value.failed_count == 3
        assert caught.value.not_started_count == 1

    asyncio.run(scenario())


def test_fresh_success_resets_guard_and_original_error_retention_is_bounded(tmp_path):
    async def scenario():
        progress = 0

        async def work(index):
            nonlocal progress
            if index % 2 == 0:
                raise item_error()
            progress += 1
            return index

        with diagnostics.diagnostic_run(tmp_path, str(uuid4()), str(uuid4())):
            with pytest.raises(IncompletePoolError) as caught:
                await bounded_map(
                    range(40),
                    work,
                    limit=1,
                    recoverable=recoverable,
                    provider_progress=lambda: progress,
                )
            error = caught.value
            assert (error.completed_count, error.failed_count, error.not_started_count) == (
                20,
                20,
                0,
            )
            assert len(error.original_errors) == 16 and error.omitted_error_count == 4
            evidence = diagnostics.error_evidence(error)
            assert evidence["origin_identity_complete"] is False
            assert evidence["origin_identity_omitted_relations"] >= 4

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "fatal",
    [ProviderTaskError("Nicht freigegeben"), StaleTaskError("veraltet"), OSError("Speicherfehler")],
)
def test_fatal_errors_still_cancel_siblings_after_a_deferred_failure(fatal):
    async def scenario():
        started, cancelled = [], []
        ready = asyncio.Event()

        async def work(index):
            started.append(index)
            if len(started) == 3:
                ready.set()
            await ready.wait()
            if index == 0:
                raise item_error()
            if index == 1:
                raise fatal
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(index)
                raise

        with pytest.raises(type(fatal)) as caught:
            await bounded_map(range(10), work, limit=3, recoverable=recoverable)
        assert caught.value is fatal
        assert cancelled and max(started) < 5

    asyncio.run(scenario())


def test_pause_takes_precedence_over_deferred_item_failures():
    async def scenario():
        paused = False
        started = []

        async def work(index):
            nonlocal paused
            started.append(index)
            if index == 0:
                raise item_error()
            paused = True
            return index

        with pytest.raises(PauseRequested):
            await bounded_map(
                range(10), work, limit=1, paused=lambda: paused, recoverable=recoverable
            )
        assert started == [0, 1]

    asyncio.run(scenario())


def test_user_cancel_is_not_replaced_by_incomplete_pool_error():
    async def scenario():
        blocked, cancelled = [], []
        ready = asyncio.Event()

        async def work(index):
            if index == 0:
                raise item_error()
            blocked.append(index)
            if len(blocked) == 2:
                ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(index)
                raise

        task = asyncio.create_task(bounded_map(range(10), work, limit=2, recoverable=recoverable))
        await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(blocked) == len(cancelled) == 2

    asyncio.run(scenario())


def test_stage_remains_incomplete_and_resume_only_calls_missing_reference_job(
    tmp_path, monkeypatch
):
    class Model(FakeModel):
        def __init__(self):
            super().__init__()
            self.fail = True
            self.references = Counter()

        async def run_structured_task(self, kind, payload, schema, model):
            if kind == "reference":
                section = payload["source_fragments"][0]["section_id"]
                self.references[section] += 1
                if self.fail and section == "p2":
                    raise TimeoutError("fixture transport timeout")
            return await super().run_structured_task(kind, payload, schema, model)

    monkeypatch.setattr("app.application.analysis.tasks.structured_tasks.retry_delay", lambda *_: 0)

    async def scenario():
        project, model, store = fixture_project(), Model(), ProjectStore(tmp_path)
        project.run.text_concurrency = 2
        first = project.documents[0].sections[0]
        project.documents[0].sections += [
            first.model_copy(update={"id": f"p{i}"}) for i in (2, 3, 4)
        ]
        assert await run_evidence_pipeline(project, model, store)
        assert not project.analysis.reference_complete
        assert project.analysis.requirements  # successful source units remain usable
        assert project.analysis.stages["reference_extraction"].status == "partial"
        assert sorted(
            j.status for j in project.analysis.jobs.values() if j.kind == "reference"
        ) == ["completed"] * 3 + ["failed"]
        recovered_store = ProjectStore(tmp_path)
        recovered = recovered_store.get(project.id)
        recovered.run.status = "running"
        model.fail = False
        model.references.clear()
        assert await run_evidence_pipeline(recovered, model, recovered_store)
        assert model.references == {"p2": 1}
        assert recovered.analysis.reference_complete
        assert recovered.analysis.stages["reference_extraction"].status == "completed"
        assert recovered.results

    asyncio.run(scenario())


def test_runner_progress_counts_only_fresh_validated_durable_results(tmp_path, monkeypatch):
    class Model:
        async def run_structured_task(self, *_):
            return {"complete": True, "rows": []}

    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        runner = StructuredTaskRunner(project, Model(), store)
        await runner.run("test", "Fixture", {"i": 1}, CriteriaMappingResponse)
        await runner.run("test", "Fixture", {"i": 1}, CriteriaMappingResponse)
        assert runner.provider_successes == 1
        original_save = store.save

        def fail_completed(project):
            if any(
                job.status == "completed" and '"i":2' in job.prompt
                for job in project.analysis.jobs.values()
            ):
                raise OSError("simulated durable publication failure")
            original_save(project)

        monkeypatch.setattr(store, "save", fail_completed)
        with pytest.raises(OSError):
            await runner.run("test", "Fixture", {"i": 2}, CriteriaMappingResponse)
        assert runner.provider_successes == 1

    asyncio.run(scenario())
