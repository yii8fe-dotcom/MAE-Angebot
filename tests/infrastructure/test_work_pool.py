import asyncio

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.evidence_pipeline import run_evidence_pipeline
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_failures import ProviderTaskError
from app.domain.evidence_models import CriteriaMappingResponse
from app.infrastructure.work_pool import bounded_map
from tests.application.analysis.pipeline.test_evidence_pipeline import FakeModel, fixture_project


def test_pool_limit_and_order():
    async def scenario():
        active = maximum = 0

        async def worker(value):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.002)
            active -= 1
            return value * 2

        assert await bounded_map(range(100), worker, limit=3) == [i * 2 for i in range(100)]
        assert maximum == 3 and active == 0

    asyncio.run(scenario())


def test_duplicate_job_publishes_once_and_detaches_payload(tmp_path):
    class Model:
        calls = 0

        async def run_structured_task(self, kind, payload, schema, model):
            self.calls += 1
            payload["value"] = "provider mutation"
            await asyncio.sleep(0.005)
            return {"complete": True, "rows": []}

    async def scenario():
        project, model = fixture_project(), Model()
        project.run.text_concurrency = 3
        runner = StructuredTaskRunner(project, model, ProjectStore(tmp_path))
        payload = {"value": "original"}
        results = await runner.map(
            range(8), lambda _: runner.run("test", "Instruction", payload, CriteriaMappingResponse)
        )
        assert model.calls == 1 and len({r[1] for r in results}) == 1
        assert payload == {"value": "original"}
        assert len(project.analysis.jobs) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [429, 502, 503])
def test_provider_retry_and_sanitized_attempts(tmp_path, status):
    class Error(Exception):
        retry_after_seconds = 0.001

    class Model:
        calls = 0

        async def run_structured_task(self, *_):
            self.calls += 1
            if self.calls == 1:
                raise Error(f"{status} secret_token_should_not_be_saved")
            return {"complete": True, "rows": []}

    async def scenario():
        project, store, model = fixture_project(), ProjectStore(tmp_path), Model()
        result, job_id = await StructuredTaskRunner(project, model, store).run(
            "test", "Test", {}, CriteriaMappingResponse
        )
        assert result.complete and model.calls == 2
        job = store.get(project.id).analysis.jobs[job_id]
        assert job.status == "completed" and job.attempts == 2
        assert "secret_token" not in ProjectStore(tmp_path).get(project.id).model_dump_json()

    asyncio.run(scenario())


def test_provider_value_error_and_quota_fail_closed_without_leaking_secret(tmp_path):
    class Model:
        calls = 0

        async def run_structured_task(self, *_):
            self.calls += 1
            raise ValueError("429 weekly quota secret_token_should_not_be_saved")

    async def scenario():
        project, model, store = fixture_project(), Model(), ProjectStore(tmp_path)
        with pytest.raises(ProviderTaskError) as error:
            await StructuredTaskRunner(project, model, store).run(
                "test", "Test", {}, CriteriaMappingResponse
            )
        assert model.calls == 1
        assert "secret_token" not in str(error.value)
        assert "secret_token" not in ProjectStore(tmp_path).get(project.id).model_dump_json()

    asyncio.run(scenario())


def test_pause_drains_active_jobs_and_restart_reuses_completed_results(tmp_path):
    class Model(FakeModel):
        def __init__(self, project):
            super().__init__(project)
            self.started = 0
            self.active = 0
            self.release = asyncio.Event()

        async def run_structured_task(self, *args):
            if args[0] != "reference":
                return await super().run_structured_task(*args)
            self.active += 1
            self.started += 1
            if self.started <= 2:
                if self.started == 2:
                    self.project.run.pause_requested = True
                    self.release.set()
                await self.release.wait()
            try:
                return await super().run_structured_task(*args)
            finally:
                self.active -= 1

    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        project.run.text_concurrency = 2
        first = project.documents[0].sections[0]
        project.documents[0].sections += [
            first.model_copy(update={"id": "p2"}),
            first.model_copy(update={"id": "p3"}),
        ]
        model = Model(project)
        assert not await asyncio.wait_for(run_evidence_pipeline(project, model, store), 15)
        assert model.active == 0 and model.started == 2
        assert (
            sum(
                j.status == "completed" and j.kind == "reference"
                for j in project.analysis.jobs.values()
            )
            == 2
        )
        recovered_store = ProjectStore(tmp_path)
        recovered = recovered_store.get(project.id)
        recovered.run.pause_requested = False
        recovered.run.status = "running"
        fresh = FakeModel()
        assert await run_evidence_pipeline(recovered, fresh, recovered_store)
        assert sum(k == "reference" for k, _, _ in fresh.calls) == 1
        assert len(recovered.results) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("shutdown", [False, True])
def test_cancel_aborts_every_running_worker_and_keeps_no_partial_result(tmp_path, shutdown):
    class Model:
        def __init__(self):
            self.started = 0
            self.aborted = 0
            self.ready = asyncio.Event()

        async def run_structured_task(self, *_):
            self.started += 1
            if self.started == 2:
                self.ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.aborted += 1
                raise

    async def scenario():
        project, store, model = fixture_project(), ProjectStore(tmp_path), Model()
        project.run.text_concurrency = 2
        runner = StructuredTaskRunner(project, model, store)
        task = asyncio.create_task(
            runner.map(
                range(100), lambda i: runner.run("test", "Test", {"i": i}, CriteriaMappingResponse)
            )
        )
        await model.ready.wait()
        if shutdown:
            from app.application.workflow.engine import Engine

            engine = Engine(store)
            engine.tasks[project.id] = task
            await engine.shutdown()
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert model.started == model.aborted == 2
        assert all(
            j.status == "cancelled" and j.result is None for j in project.analysis.jobs.values()
        )
        assert not project.results

    asyncio.run(scenario())


def test_pause_interrupts_provider_cooldown_without_retrying(tmp_path):
    class Error(Exception):
        retry_after_seconds = 30

    class Model:
        calls = 0

        async def run_structured_task(self, *_):
            self.calls += 1
            project.run.pause_requested = True
            raise Error("429 temporary throttle")

    async def scenario():
        from app.infrastructure.work_pool import PauseRequested

        nonlocal project
        project = fixture_project()
        model, store = Model(), ProjectStore(tmp_path)
        with pytest.raises(PauseRequested):
            await asyncio.wait_for(
                StructuredTaskRunner(project, model, store).run(
                    "test", "Test", {}, CriteriaMappingResponse
                ),
                1,
            )
        assert model.calls == 1
        assert next(iter(project.analysis.jobs.values())).status == "cancelled"

    project = None
    asyncio.run(scenario())
