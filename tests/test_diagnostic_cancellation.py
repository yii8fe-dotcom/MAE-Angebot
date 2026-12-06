"""Local cancellation/propagation checks without provider requests."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.infrastructure.diagnostics import diagnostics as diagnostic
from app.infrastructure.work_pool import bounded_map


def events_for(tmp_path, project_id):
    report = diagnostic.export_diagnostics(tmp_path, project_id)
    assert not report["issues"]
    return report["runs"][0]["events"]


def test_exception_identity_survives_more_than_256_errors_and_wrapper_cycles(tmp_path):
    project_id = str(uuid4())
    with diagnostic.diagnostic_run(tmp_path, project_id, str(uuid4())) as run:
        errors = [RuntimeError("error sending request") for _ in range(400)]
        identifiers = [run.identify(error) for error in errors]
        assert len(set(identifiers)) == 400
        assert identifiers == [run.identify(error) for error in errors]
        assert not run.identities  # no retained traceback registry for normal exceptions
        wrapper = diagnostic.link_failure(ValueError("public message"), errors[-1])
        group = ExceptionGroup("parallel", [wrapper, errors[-2]])
        outer = diagnostic.link_failure(ValueError("public message"), group)
        outer.__context__ = group
        errors[-1].__cause__ = outer
        evidence = diagnostic.error_evidence(outer)
        assert evidence["origin_error_ids"] == [identifiers[-1], identifiers[-2]]
        assert len(evidence["nodes"]) <= 24
        diagnostic.record("run.error", error=outer)
    events = events_for(tmp_path, project_id)
    assert events[-1]["origin_error_ids"] == [identifiers[-1], identifiers[-2]]


def test_origin_id_cap_is_explicit_and_survives_wrapper_and_export(tmp_path):
    project_id = str(uuid4())
    with diagnostic.diagnostic_run(tmp_path, project_id, str(uuid4())):
        group = ExceptionGroup(
            "parallel", [RuntimeError("error sending request") for _ in range(20)]
        )
        evidence = diagnostic.error_evidence(group)
        assert len(evidence["nodes"]) == 21 and evidence["omitted_relations"] == 0
        assert len(evidence["origin_error_ids"]) == 16
        assert evidence["origin_identity_complete"] is False
        assert evidence["origin_identity_omitted_relations"] == 4
        wrapper = diagnostic.link_failure(ValueError("public error"), group)
        wrapped = diagnostic.error_evidence(wrapper)
        assert wrapped["origin_identity_complete"] is False
        assert wrapped["origin_identity_omitted_relations"] == 4
        diagnostic.record_failure(wrapper, failure_origin="provider")
        diagnostic.record("run.error", error=wrapper)
    run = diagnostic.export_diagnostics(tmp_path, project_id)["runs"][0]
    assert run["source_error_count"]["value"] is None
    assert run["source_error_count"]["complete"] is False
    assert run["events"][-1]["origin_identity_complete"] is False


@pytest.mark.parametrize("kind", ["cycle", "depth", "nodes"])
def test_origin_resolution_bounds_and_cycles_are_explicit(tmp_path, kind):
    with diagnostic.diagnostic_run(tmp_path, str(uuid4()), str(uuid4())):
        original = RuntimeError("error sending request")
        if kind == "cycle":
            parent = ValueError("wrapper")
            original.__cause__, parent.__cause__ = parent, original
        elif kind == "depth":
            for _ in range(12):
                parent = ValueError("wrapper")
                parent.__cause__, original = original, parent
        else:
            original = ExceptionGroup(
                "parallel", [RuntimeError("error sending request") for _ in range(100)]
            )
        evidence = diagnostic.error_evidence(original)
        assert evidence["origin_identity_complete"] is False
        assert evidence["origin_identity_omitted_relations"] > 0
        assert len(evidence["origin_error_ids"]) <= 16
        if kind in ("cycle", "depth"):
            assert evidence["origin_error_ids"] == [evidence["unresolved_error_id"]]


def test_immutable_exception_identity_cap_does_not_invent_repeated_failures(tmp_path):
    class FrozenError(Exception):
        def __setattr__(self, _name, _value):
            raise AttributeError("immutable")

    project_id = str(uuid4())
    with diagnostic.diagnostic_run(tmp_path, project_id, str(uuid4())) as run:
        errors = [FrozenError("error sending request") for _ in range(260)]
        for error in errors:
            diagnostic.record_failure(error, failure_origin="provider")
        repeated = [
            diagnostic.record_failure(errors[-1], failure_origin="provider") for _ in range(3)
        ]
        assert len(set(repeated)) == 1
        assert len(run.identities) == 256
        assert diagnostic.error_evidence(errors[-1])["error_identity_complete"] is False
    report = diagnostic.export_diagnostics(tmp_path, project_id)
    assert "diagnostic_error_identity_incomplete" in report["issues"]
    exported = report["runs"][0]
    assert exported["source_error_count"]["value"] is None
    assert exported["source_error_count"]["complete"] is False
    assert exported["events"][-1]["error_identity_complete"] is False


def test_peer_failure_uses_target_job_and_separate_trigger_ids(tmp_path):
    project_id = str(uuid4())

    async def scenario():
        ready = asyncio.Event()
        started = 0

        async def work(index):
            nonlocal started
            with diagnostic.job_scope(f"job-{index}", f"execution-{index}"):
                try:
                    with (
                        diagnostic.operation("structured.call"),
                        diagnostic.operation("send_and_wait"),
                    ):
                        started += 1
                        if started == 2:
                            ready.set()
                        await ready.wait()
                        if index == 0:
                            raise RuntimeError("error sending request")
                        await asyncio.Event().wait()
                except BaseException as error:
                    diagnostic.record("job.error", error=error)
                    raise

        with (
            diagnostic.diagnostic_run(tmp_path, project_id, str(uuid4())),
            diagnostic.operation("pipeline.stage"),
            pytest.raises(RuntimeError),
        ):
            await bounded_map(range(2), work, limit=2)

    asyncio.run(scenario())
    events = events_for(tmp_path, project_id)
    trigger = next(event for event in events if event["event"] == "cancellation.trigger")
    cancelled = next(event for event in events if event["event"] == "pool.item_cancelled")
    assert trigger["job_id"] == cancelled["job_id"] == "job-1"
    assert cancelled["cancellation"]["trigger_job_id"] == "job-0"
    assert cancelled["last_call_id"] != cancelled["cancellation"]["trigger_call_id"]
    assert not any(event.get("call_id") for event in events if event["event"].startswith("pool."))
    ends = [event for event in events if event["event"] == "operation.end"]
    cancelled_send = next(
        event
        for event in ends
        if event["operation"] == "send_and_wait" and event["status"] == "cancelled"
    )
    assert cancelled_send["cancellation"]["source"] == "peer_failure"
    assert (
        cancelled_send["cancellation"]["cause_error_id"]
        == trigger["cancellation"]["cause_error_id"]
    )


@pytest.mark.parametrize("source", ["user", "shutdown", "timeout"])
def test_explicit_parent_cancellation_wins_over_pending_peer_attribution(tmp_path, source):
    project_id = str(uuid4())

    async def scenario():
        ready = asyncio.Event()
        parent = asyncio.current_task()

        async def child():
            with diagnostic.diagnostic_context(_parent_task=parent):
                ready.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    diagnostic.record("job.cancelled", **diagnostic.cancellation_metadata())
                    raise

        with diagnostic.diagnostic_run(tmp_path, project_id, str(uuid4())):
            task = asyncio.create_task(child())
            await ready.wait()
            diagnostic.mark_cancellation(
                task, "peer_failure", str(uuid4()), attribution="taskgroup_failure_propagation"
            )
            diagnostic.mark_cancellation(parent, source)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    events = events_for(tmp_path, project_id)
    cancelled = next(event for event in events if event["event"] == "job.cancelled")
    assert cancelled["cancellation"]["source"] == source


def test_existing_external_cancel_is_not_relabelled_as_peer_failure(tmp_path):
    project_id = str(uuid4())

    async def scenario():
        ready = asyncio.Event()

        async def child():
            with diagnostic.diagnostic_context():
                ready.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    diagnostic.record("job.cancelled", **diagnostic.cancellation_metadata())
                    raise

        with diagnostic.diagnostic_run(tmp_path, project_id, str(uuid4())):
            task = asyncio.create_task(child())
            await ready.wait()
            task.cancel()
            diagnostic.mark_cancellation(
                task, "peer_failure", str(uuid4()), attribution="taskgroup_failure_propagation"
            )
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    events = events_for(tmp_path, project_id)
    cancelled = next(event for event in events if event["event"] == "job.cancelled")
    assert cancelled["cancellation"]["source"] == "unknown"
    assert not any(event["event"] == "cancellation.trigger" for event in events)


def test_external_controller_records_request_in_target_run(tmp_path):
    project_id = str(uuid4())

    async def scenario():
        ready = asyncio.Event()

        async def child():
            with diagnostic.diagnostic_run(tmp_path, project_id, str(uuid4())):
                try:
                    with diagnostic.operation("structured.call"):
                        ready.set()
                        await asyncio.Event().wait()
                except asyncio.CancelledError as error:
                    diagnostic.record("run.cancelled", error=error)
                    diagnostic.record("run.result", status="cancelled")

        task = asyncio.create_task(child())
        await ready.wait()
        diagnostic.mark_cancellation(task, "user")
        task.cancel()
        await task

    asyncio.run(scenario())
    events = events_for(tmp_path, project_id)
    requested = next(event for event in events if event["event"] == "cancellation.requested")
    cancelled = next(event for event in events if event["event"] == "run.cancelled")
    assert (
        requested["cancellation"]["cancellation_request_id"]
        == cancelled["cancellation"]["cancellation_request_id"]
    )
    assert events[-1]["status"] == "cancelled"


def test_parallel_failures_do_not_overwrite_first_peer_trigger(tmp_path):
    project_id = str(uuid4())

    async def scenario():
        ready = asyncio.Event()
        started = 0

        async def work(index):
            nonlocal started
            with diagnostic.job_scope(f"job-{index}", f"execution-{index}"):
                started += 1
                if started == 3:
                    ready.set()
                await ready.wait()
                if index < 2:
                    raise RuntimeError("error sending request")
                await asyncio.Event().wait()

        with (
            diagnostic.diagnostic_run(tmp_path, project_id, str(uuid4())),
            pytest.raises(RuntimeError),
        ):
            await bounded_map(range(3), work, limit=3)

    asyncio.run(scenario())
    events = events_for(tmp_path, project_id)
    failures = [event for event in events if event["event"] == "pool.failure"]
    cancelled = next(event for event in events if event["event"] == "pool.item_cancelled")
    assert len(failures) == 2
    assert cancelled["job_id"] == "job-2"
    assert cancelled["cancellation"]["cause_error_id"] == failures[0]["error_id"]
    assert cancelled["cancellation"]["cause_error_id"] != failures[1]["error_id"]


@pytest.mark.parametrize(
    "kind", ["configured_deadline", "provider_exception", "nested_provider_deadline"]
)
def test_deadline_expiry_requires_observed_wait_for_context(tmp_path, kind):
    project_id = str(uuid4())

    async def provider():
        if kind == "provider_exception":
            raise TimeoutError("Timeout after 600s waiting for session.idle")
        if kind == "nested_provider_deadline":
            await asyncio.wait_for(asyncio.Event().wait(), 0.001)
        await asyncio.Event().wait()

    async def scenario():
        timeout = 0.001 if kind == "configured_deadline" else 600
        with (
            diagnostic.diagnostic_run(tmp_path, project_id, str(uuid4())),
            pytest.raises(TimeoutError),
            diagnostic.operation("client.start", timeout_seconds=timeout),
        ):
            await asyncio.wait_for(provider(), timeout)

    asyncio.run(scenario())
    events = events_for(tmp_path, project_id)
    end = next(event for event in events if event["event"] == "operation.end")
    observed = [event for event in events if event["event"] == "timeout.observed"]
    if kind == "configured_deadline":
        assert end["timeout"]["observed_expiry"] is True
        assert observed[0]["cancellation"]["source"] == "timeout"
        assert observed[0]["cancellation"]["cancelled_error_id"] in {
            node["error_id"] for node in end["error"]["nodes"]
        }
    else:
        assert end["timeout"]["observed_expiry"] is None
        assert not observed


@pytest.mark.parametrize(
    "kind", ["idle_deadline", "provider_exception", "nested_provider_deadline"]
)
def test_real_sdk_timeout_wrapper_does_not_prove_idle_deadline_by_message(tmp_path, kind):
    from copilot.session import CopilotSession

    project_id = str(uuid4())

    async def send(*_args, **_kwargs):
        if kind == "provider_exception":
            raise TimeoutError("provider timed out")
        if kind == "nested_provider_deadline":
            await asyncio.wait_for(asyncio.Event().wait(), 0.001)

    session = SimpleNamespace(session_id="fixture", send=send, on=lambda _: lambda: None)

    async def scenario():
        with (
            diagnostic.diagnostic_run(tmp_path, project_id, str(uuid4())),
            pytest.raises(TimeoutError),
            diagnostic.operation("send_and_wait", timeout_seconds=0.001),
        ):
            # Real installed SDK method, with a local send double: no network/client.
            await CopilotSession.send_and_wait(session, "private input", timeout=0.001)

    asyncio.run(scenario())
    events = events_for(tmp_path, project_id)
    end = next(event for event in events if event["event"] == "operation.end")
    observed = [event for event in events if event["event"] == "timeout.observed"]
    assert bool(observed) is (kind == "idle_deadline")
    assert end["timeout"]["observed_expiry"] is (True if kind == "idle_deadline" else None)
