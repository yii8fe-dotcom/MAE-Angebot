"""Rejected responses remain rejected while independent work reaches durable checkpoints."""

import asyncio
import json
from collections import Counter
from uuid import uuid4

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.evidence_pipeline import run_evidence_pipeline
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_failures import (
    ProviderTaskError,
    StaleTaskError,
    TaskValidationError,
)
from app.domain.evidence_models import CriteriaMappingResponse
from app.infrastructure.diagnostics import diagnostics
from app.infrastructure.work_pool import IncompletePoolError, PauseRequested, bounded_map
from tests.application.analysis.pipeline.test_evidence_pipeline import FakeModel, fixture_project

GOOD = {"complete": True, "rows": []}


@pytest.mark.parametrize(
    "rejection,reason,bad_calls",
    [
        ("schema", "schema_invalid", 2),
        ("semantic", "source_validation", 2),
        ("json", "json_invalid", 2),
        ("complete", "model_incomplete", 2),
    ],
)
def test_rejected_item_runs_existing_fallbacks_then_drains_independent_work(
    tmp_path, monkeypatch, rejection, reason, bad_calls
):
    calls, captures = Counter(), []

    class Model:
        async def run_structured_task(self, _kind, payload, *_):
            calls[payload["index"]] += 1
            await asyncio.sleep(0)
            if payload["index"] != 1:
                return GOOD
            if rejection == "schema":
                return {"complete": True}
            if rejection == "semantic":
                return {**GOOD, "rows": [{"id": "foreign", "matches": []}]}
            if rejection == "json":
                return '{"complete":true,"rows":['
            return {**GOOD, "complete": False}

    async def capture(_directory, _project, job, _text, *, failure_stage):
        assert job.status == "failed" and job.result is None
        captures.append((job.id, failure_stage))
        return {"status": "disabled"}

    monkeypatch.setattr(
        "app.infrastructure.diagnostics.diagnostic_capture.capture_invalid_response", capture
    )

    def validate(result):
        if result.rows:
            raise ValueError("Foreign criterion ID.")

    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        project.run.text_concurrency = 2
        runner = StructuredTaskRunner(project, Model(), store)
        with diagnostics.diagnostic_run(tmp_path, project.id, str(uuid4())):
            with pytest.raises(IncompletePoolError) as caught:
                await runner.map(
                    range(4),
                    lambda i: runner.run(
                        "test", "Validate", {"index": i}, CriteriaMappingResponse, validate
                    ),
                )
            assert (
                caught.value.completed_count,
                caught.value.failed_count,
                caught.value.not_started_count,
            ) == (3, 1, 0)
            assert caught.value.original_errors[0].response_failure_reason == reason
            diagnostics.record("run.error", error=caught.value)
        assert calls == {0: 1, 1: bad_calls, 2: 1, 3: 1}
        assert len(captures) == bad_calls
        assert runner.provider_successes == 3
        saved = ProjectStore(tmp_path).get(project.id)
        assert sum(j.status == "completed" for j in saved.analysis.jobs.values()) == 3
        rejected = [j for j in saved.analysis.jobs.values() if j.status == "failed"]
        assert len(rejected) == bad_calls and all(j.result is None for j in rejected)
        assert all(j.response_failure_reason == reason for j in rejected)
        assert sum(j.response_retry_on_resume for j in rejected) == 1
        report = diagnostics.export_diagnostics(tmp_path, project.id)
        events = report["runs"][0]["events"]
        assert not any(e["event"] == "pool.item_cancelled" for e in events)
        assert not any(e["event"] == "retry.scheduled" for e in events)
        if rejection in {"schema", "json", "semantic"}:
            validation = [e for e in events if e["event"] == "validation.error"]
            terminal = next(e for e in events if e["event"] == "run.error")["error"]
            assert terminal["origin_identity_complete"]
            assert set(terminal["origin_error_ids"]) <= {e["error"]["error_id"] for e in validation}

    asyncio.run(scenario())


def test_invalid_responses_do_not_trigger_the_provider_outage_guard(tmp_path):
    calls = []

    class Model:
        invalid = False

        async def run_structured_task(self, _kind, payload, *_):
            calls.append(payload["index"])
            return '{"complete":' if self.invalid else GOOD

    async def scenario():
        project, model, store = fixture_project(), Model(), ProjectStore(tmp_path)
        project.run.text_concurrency = 1
        runner = StructuredTaskRunner(project, model, store)
        for index in (10, 11, 12):
            await runner.run("test", "Validate", {"index": index}, CriteriaMappingResponse)
        model.invalid = True
        calls.clear()
        with pytest.raises(IncompletePoolError) as caught:
            await runner.map(
                [0, 10, 1, 11, 2, 12, 3],
                lambda i: runner.run("test", "Validate", {"index": i}, CriteriaMappingResponse),
            )
        assert calls == [0, 0, 1, 1, 2, 2, 3, 3]
        assert caught.value.stop_reason == "item_failures"
        assert (
            caught.value.completed_count,
            caught.value.failed_count,
            caught.value.not_started_count,
        ) == (3, 4, 0)

    asyncio.run(scenario())


@pytest.mark.parametrize("rejection,bad_calls", [("json", 2), ("schema", 2)])
def test_incomplete_stage_resumes_only_the_rejected_reference_job(tmp_path, rejection, bad_calls):
    class Model(FakeModel):
        invalid = True

        def __init__(self):
            super().__init__()
            self.references = Counter()

        async def run_structured_task(self, kind, payload, schema, model):
            if kind == "reference":
                section = payload["source_fragments"][0]["section_id"]
                self.references[section] += 1
                if self.invalid and section == "p2":
                    return '{"complete":' if rejection == "json" else {"complete": True}
            return await super().run_structured_task(kind, payload, schema, model)

    async def scenario():
        project, model, store = fixture_project(), Model(), ProjectStore(tmp_path)
        first = project.documents[0].sections[0]
        project.documents[0].sections += [
            first.model_copy(update={"id": f"p{i}"}) for i in (2, 3, 4)
        ]
        assert await run_evidence_pipeline(project, model, store)
        assert model.references == {"p1": 1, "p2": bad_calls, "p3": 1, "p4": 1}
        assert not project.analysis.reference_complete and project.analysis.requirements
        assert project.analysis.stages["reference_extraction"].status == "partial"
        assert project.analysis.stages["reference_extraction"].status != "completed"
        store = ProjectStore(tmp_path)
        project = store.get(project.id)
        project.run.status = "running"
        model.invalid = False
        model.references.clear()
        with diagnostics.diagnostic_run(tmp_path, project.id, str(uuid4())):
            assert await run_evidence_pipeline(project, model, store)
        assert model.references == {"p2": 1}
        assert project.analysis.reference_complete and project.results
        report = diagnostics.export_diagnostics(tmp_path, project.id)["runs"][0]
        assert report["jobs"]["complete"]
        assert report["jobs"].get("unfinished_jobs", 0) == 0
        if rejection == "schema":
            assert report["jobs"]["cached_validation_rejection_jobs"] == 1

    asyncio.run(scenario())


def test_resume_reuses_output_overflow_parents_and_retries_only_invalid_children(tmp_path):
    class Model(FakeModel):
        invalid = True

        def __init__(self):
            super().__init__()
            self.references = Counter()

        async def run_structured_task(self, kind, payload, schema, model):
            if kind == "reference":
                fragment = payload["source_fragments"][0]
                self.references[fragment["id"]] += 1
                if fragment["section_id"] == "p2" and len(fragment["text"].encode()) > 256:
                    return {"complete": True, "requirements": [], "uncertainty": "x" * 20000}
                if self.invalid and fragment["section_id"] == "p2":
                    return '{"complete":'
            return await super().run_structured_task(kind, payload, schema, model)

    async def scenario():
        project, model, store = fixture_project(), Model(), ProjectStore(tmp_path)
        first = project.documents[0].sections[0]
        project.documents[0].sections.append(
            first.model_copy(update={"id": "p2", "text": first.text * 12})
        )
        assert await run_evidence_pipeline(project, model, store)
        rejected = [
            j
            for j in project.analysis.jobs.values()
            if j.response_failure_reason in {"json_invalid", "output_budget"}
        ]
        assert len(rejected) > 1
        # Every finally rejected part may be retried on resume (siblings of a rejected
        # part are still processed); split parents are reused, never re-requested.
        flagged = [j for j in rejected if j.response_retry_on_resume]
        assert flagged and all(j.response_failure_reason == "json_invalid" for j in flagged)
        split_parents = {
            json.loads(j.prompt)["source_data"]["source_fragments"][0]["id"]
            for j in rejected
            if j.response_failure_reason == "output_budget"
        }
        store = ProjectStore(tmp_path)
        project = store.get(project.id)
        project.run.status = "running"
        model.invalid = False
        before = model.references.copy()
        with diagnostics.diagnostic_run(tmp_path, project.id, str(uuid4())):
            assert await run_evidence_pipeline(project, model, store)
        assert all(model.references[k] == before[k] for k in split_parents)
        coverage = sorted(
            (c.start, c.end)
            for c in project.analysis.coverage.values()
            if c.phase == "reference" and c.section_id == "p2"
        )
        end = 0
        for start, stop in coverage:
            assert start <= end
            end = max(end, stop)
        assert end == len(project.documents[0].sections[1].text)
        summary = diagnostics.export_diagnostics(tmp_path, project.id)["runs"][0]["jobs"]
        assert summary["complete"] and summary.get("unfinished_jobs", 0) == 0
        assert summary["cached_incomplete_jobs"] == len(split_parents)

    asyncio.run(scenario())


def test_legacy_cached_incomplete_is_isolated_without_new_calls(tmp_path):
    class Model:
        calls = 0
        complete = True

        async def run_structured_task(self, *_):
            self.calls += 1
            return {**GOOD, "complete": self.complete}

    async def scenario():
        project, model, store = fixture_project(), Model(), ProjectStore(tmp_path)
        runner = StructuredTaskRunner(project, model, store)
        await runner.run("test", "Validate", {}, CriteriaMappingResponse)
        key, job = next(iter(project.analysis.jobs.items()))
        project.analysis.jobs[key] = job.model_copy(
            update={
                "response_failure_reason": None,
                "status": "failed",
                "result": None,
                "provider_error_category": "incomplete",
            }
        )
        store.save(project)
        with diagnostics.diagnostic_run(tmp_path, project.id, str(uuid4())):
            with pytest.raises(IncompletePoolError) as caught:
                await runner.map(
                    [0], lambda _: runner.run("test", "Validate", {}, CriteriaMappingResponse)
                )
            assert caught.value.original_errors[0].response_failure_reason == "cached_incomplete"
        assert model.calls == 1
        assert project.analysis.jobs[key].response_retry_on_resume
        assert project.analysis.jobs[key].response_failure_reason is None
        summary = diagnostics.export_diagnostics(tmp_path, project.id)["runs"][0]["jobs"]
        assert summary["complete"] and summary["cached_incomplete_jobs"] == 1
        assert summary.get("attempted_jobs", 0) == 0 and summary.get("unfinished_jobs", 0) == 0
        store = ProjectStore(tmp_path)
        resumed = store.get(project.id)
        resumed.run.status = "running"
        model.complete = True
        runner = StructuredTaskRunner(resumed, model, store)
        await runner.map([0], lambda _: runner.run("test", "Validate", {}, CriteriaMappingResponse))
        assert model.calls == 2 and resumed.analysis.jobs[key].status == "completed"

    asyncio.run(scenario())


@pytest.mark.parametrize("corruption", ["schema", "incomplete", "validator"])
def test_completed_cache_corruption_stays_fatal_without_new_calls_or_capture(
    tmp_path, monkeypatch, corruption
):
    class Model:
        calls = 0

        async def run_structured_task(self, *_):
            self.calls += 1
            return GOOD

    async def never_capture(*_, **__):
        raise AssertionError("Completed cache corruption is not a fresh model response")

    def validator(_):
        if corruption == "validator":
            raise ValueError("Corrupt cached source evidence")

    async def scenario():
        project, model, store = fixture_project(), Model(), ProjectStore(tmp_path)
        runner = StructuredTaskRunner(project, model, store)
        _, key = await runner.run("test", "Validate", {}, CriteriaMappingResponse)
        if corruption != "validator":
            result = {"complete": True} if corruption == "schema" else {**GOOD, "complete": False}
            runner.publish_job(project.analysis.jobs[key].model_copy(update={"result": result}))
        monkeypatch.setattr(
            "app.infrastructure.diagnostics.diagnostic_capture.capture_invalid_response",
            never_capture,
        )
        with (
            diagnostics.diagnostic_run(tmp_path, project.id, str(uuid4())),
            pytest.raises(ValueError) as caught,
        ):
            await runner.map(
                [0],
                lambda _: runner.run("test", "Validate", {}, CriteriaMappingResponse, validator),
            )
        assert not isinstance(caught.value, IncompletePoolError)
        assert model.calls == 1
        summary = diagnostics.export_diagnostics(tmp_path, project.id)["runs"][0]["jobs"]
        assert summary["complete"] and summary.get("attempted_jobs", 0) == 0
        assert summary["cache_invalid_jobs"] == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "fatal", [OSError("storage failed"), StaleTaskError("stale"), ProviderTaskError("auth")]
)
def test_fatal_failure_during_response_recovery_still_cancels_peers(tmp_path, fatal):
    ready, blocked = None, []

    class Model:
        async def run_structured_task(self, _kind, payload, *_):
            nonlocal ready
            if payload["index"] == 0:
                return '{"complete":'
            blocked.append(payload["index"])
            if len(blocked) == 2:
                ready.set()
            await ready.wait()
            if payload["index"] == 1:
                raise fatal
            await asyncio.Event().wait()

    async def scenario():
        nonlocal ready
        ready = asyncio.Event()
        project, store = fixture_project(), ProjectStore(tmp_path)
        project.run.text_concurrency = 2
        runner = StructuredTaskRunner(project, Model(), store)

        # Provider exceptions are sanitized by the existing boundary. Storage and
        # stale errors are tested at the operation boundary where they originate.
        async def work(index):
            if index == 1:
                blocked.append(index)
                if len(blocked) == 2:
                    ready.set()
                await ready.wait()
                raise fatal
            return await runner.run("test", "Validate", {"index": index}, CriteriaMappingResponse)

        with pytest.raises(type(fatal)) as caught:
            await runner.map(range(5), work)
        assert caught.value is fatal
        assert len(blocked) == 2

    asyncio.run(scenario())


def test_taskgroup_unwrap_retains_original_validator_identity_without_cycle(tmp_path):
    async def scenario():
        with diagnostics.diagnostic_run(tmp_path, str(uuid4()), str(uuid4())):
            original = ValueError("Invalid source citation")
            source_id = diagnostics.record_failure(original, failure_origin="validation")
            wrapped = diagnostics.link_failure(TaskValidationError("Rejected"), original)

            async def work(_):
                raise wrapped

            with pytest.raises(TaskValidationError) as caught:
                await bounded_map([0], work, limit=1)
            evidence = diagnostics.error_evidence(caught.value)
            assert evidence["origin_identity_complete"]
            assert evidence["origin_error_ids"] == [source_id]
            assert not evidence.get("origin_identity_cycle_detected")

    asyncio.run(scenario())


@pytest.mark.parametrize("source", ["pause", "user", "shutdown"])
def test_pause_and_cancellation_keep_precedence_after_rejected_response(tmp_path, source):
    async def scenario():
        ready, release = asyncio.Event(), asyncio.Event()
        blocked = []

        class Model:
            async def run_structured_task(self, _kind, payload, *_):
                if payload["index"] == 0:
                    return '{"complete":'
                blocked.append(payload["index"])
                if len(blocked) == 2:
                    ready.set()
                await release.wait()
                return GOOD

        project, store = fixture_project(), ProjectStore(tmp_path)
        project.run.text_concurrency = 2
        runner = StructuredTaskRunner(project, Model(), store)
        with diagnostics.diagnostic_run(tmp_path, project.id, str(uuid4())):
            task = asyncio.create_task(
                runner.map(
                    range(10),
                    lambda i: runner.run("test", "Validate", {"index": i}, CriteriaMappingResponse),
                )
            )
            await ready.wait()
            if source == "pause":
                project.run.pause_requested = True
                release.set()
            else:
                diagnostics.mark_cancellation(task, source)
                task.cancel()
            with pytest.raises(PauseRequested if source == "pause" else asyncio.CancelledError):
                await task
        assert len(blocked) == 2

    asyncio.run(scenario())
