"""One bounded, synthetic support probe through the application's native SDK path."""

# Every operational failure must still produce a sanitized support artifact.
# ruff: noqa: BLE001

import asyncio
import json
import math
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from . import diagnostics
from .copilot_models import available_models, task_timeout, validate_options
from .diagnostic_runtime import application_build_identity
from .structured_tasks import isolated_json_call
from .work_pool import bounded_map

STARTUP_SECONDS = 45
CLEANUP_SECONDS = 20
SESSION_CLEANUP_SECONDS = 10
FIXTURE_ID = "mae-provider-probe-v1"
EXPECTED = {"complete": True, "probe": FIXTURE_ID, "sum": 6}
PROMPT = (
    "This is a synthetic connectivity check without documents. "
    "Add the numbers 1, 2 and 3. Return only this JSON object: "
    '{"complete":true,"probe":"mae-provider-probe-v1","sum":6}. '
    "Do not use tools, files or additional content."
)
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": list(EXPECTED),
    "properties": {key: {"const": value} for key, value in EXPECTED.items()},
}


@dataclass(frozen=True)
class ProbeOptions:
    model: str
    reasoning_effort: str | None
    context_tier: str
    count: int = 1
    concurrency: int = 1

    def __post_init__(self):
        if not self.model or not 1 <= self.count <= 4 or not 1 <= self.concurrency <= 4:
            raise ValueError("Probe model and bounds are required")

    @property
    def execution_seconds(self):
        return STARTUP_SECONDS + math.ceil(self.count / self.concurrency) * (
            task_timeout(self.reasoning_effort) + SESSION_CLEANUP_SECONDS
        )

    def metadata(self):
        return {
            "fixture": FIXTURE_ID,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "context_tier": self.context_tier,
            "requested_calls": self.count,
            "concurrency": min(self.count, self.concurrency),
            "application_attempts_per_call": 1,
            "configured_call_timeout_seconds": task_timeout(self.reasoning_effort),
            "execution_budget_seconds": self.execution_seconds,
            "cleanup_budget_seconds": CLEANUP_SECONDS,
            "session_cleanup_allowance_seconds": SESSION_CLEANUP_SECONDS,
            "total_async_budget_seconds": self.execution_seconds + CLEANUP_SECONDS,
            "export_flush_budget_seconds": 5,
            "deadline_enforcement": "asyncio_cancellation_with_cleanup_escalation",
            "project_documents_read": False,
            "model_responses_exported": False,
            "application_build": application_build_identity(),
        }


class ProbeFailure(RuntimeError):
    def __init__(self, code):
        super().__init__("Synthetic provider probe could not complete")
        self.probe_code = code


@contextmanager
def _trace_environment(seconds):
    values = {
        "MAE_DIAGNOSTICS_SDK_TRACE": "1",
        "MAE_DIAGNOSTICS_SDK_TRACE_SECONDS": str(min(1800, int(seconds))),
        "MAE_DIAGNOSTICS_SDK_TRACE_EVENTS": "256",
    }
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


async def _deadline(awaitable, seconds, scope, *, cleanup=False):
    """Tag our diagnostic watchdog before its existing task cancellation occurs."""
    task = asyncio.current_task()
    expired = False
    escalation = None

    def force_expire():
        diagnostics.mark_cancellation(
            task, "timeout", attribution="diagnostic_probe_cleanup_escalation", source_scope=scope
        )
        task.cancel()

    def expire():
        nonlocal expired, escalation
        expired = True
        diagnostics.mark_cancellation(
            task, "timeout", attribution="diagnostic_probe_budget", source_scope=scope
        )
        task.cancel()
        if cleanup:
            # stop_client catches the first cancellation to try force_stop.
            # Bound that fallback too without changing production shutdown.
            escalation = asyncio.get_running_loop().call_later(min(1, seconds), force_expire)

    handle = asyncio.get_running_loop().call_later(
        max(0, seconds - 1) if cleanup else seconds, expire
    )
    try:
        value = await awaitable
        if expired:
            raise ProbeFailure(scope + "_deadline")
        return value
    except asyncio.CancelledError:
        if expired:
            raise ProbeFailure(scope + "_deadline") from None
        raise
    finally:
        handle.cancel()
        if escalation is not None:
            escalation.cancel()


async def _execute(options, directory, project_id):
    # desktop.prepare must apply the chosen profile before the adapter imports
    # store.DATA_DIR. No ProjectStore or document loader is instantiated here.
    from .copilot_adapter import new_client, start_client, stop_client

    client = None
    result = {"status": "failed", "calls": [], "issue": None}
    first_failure = None

    async def one_call(index):
        nonlocal first_failure
        execution = str(uuid4())
        outcome = {"index": index + 1, "job_execution_id": execution, "status": "failed"}
        result["calls"].append(outcome)
        with diagnostics.job_scope(
            "probe:" + str(index + 1),
            execution,
            kind="mapping",
            model=options.model,
            job_attempt=1,
            retry_attempt=1,
        ):
            diagnostics.record("job.lifecycle", disposition="new", prior_attempts=0)
            try:
                content = await isolated_json_call(
                    client,
                    options.model,
                    "mapping",
                    {"fixture": FIXTURE_ID, "numbers": [1, 2, 3]},
                    PROMPT,
                    SCHEMA,
                    reasoning_effort=options.reasoning_effort,
                    context_tier=options.context_tier,
                )
                try:
                    parsed = json.loads(content)
                    valid = (
                        isinstance(parsed, dict)
                        and parsed.keys() == EXPECTED.keys()
                        and parsed["complete"] is True
                        and parsed["probe"] == FIXTURE_ID
                        and type(parsed["sum"]) is int
                        and parsed["sum"] == 6
                    )
                except (ValueError, TypeError):
                    valid = False
                # Neither response text nor JSON parsing errors enter diagnostics.
                del content
                if not valid:
                    raise ProbeFailure("unexpected_response_shape")
                outcome["status"] = "completed"
                diagnostics.record("job.completed", job_attempt=1)
            except asyncio.CancelledError as error:
                outcome["status"] = "cancelled"
                diagnostics.record("job.error", error=error)
                raise
            except Exception as error:
                outcome["issue"] = getattr(error, "probe_code", "provider_call_failed")
                first_failure = first_failure or error
                diagnostics.record("job.error", error=error)
                # This support experiment drains all requested calls. Production
                # bounded_map and its normal fail-fast behavior remain unchanged.
            return outcome["status"] == "completed"

    async def work():
        async def startup():
            nonlocal client
            client = new_client()
            with diagnostics.operation("client.start", timeout_seconds=STARTUP_SECONDS):
                await start_client(client)
            with diagnostics.operation("probe.authentication"):
                authentication = await client.get_auth_status()
                if not authentication.isAuthenticated:
                    raise ProbeFailure("authentication_required")
            with diagnostics.operation("models.list", timeout_seconds=STARTUP_SECONDS):
                models = await available_models(client)
            if options.model not in models:
                raise ProbeFailure("model_unavailable")
            try:
                validate_options(
                    models[options.model],
                    {
                        "reasoning_effort": options.reasoning_effort,
                        "context_tier": options.context_tier,
                    },
                )
            except ValueError:
                raise ProbeFailure("model_options_unavailable") from None

        with diagnostics.operation("probe.startup", timeout_seconds=STARTUP_SECONDS):
            await _deadline(startup(), STARTUP_SECONDS, "probe_startup")
        return await bounded_map(range(options.count), one_call, limit=options.concurrency)

    with diagnostics.diagnostic_run(
        directory,
        project_id,
        str(uuid4()),
        model=options.model,
        reasoning_effort=options.reasoning_effort,
        context_tier=options.context_tier,
        text_concurrency=options.concurrency,
        stage="provider_probe",
    ):
        try:
            outcomes = await _deadline(work(), options.execution_seconds, "probe_execution")
            result["status"] = "completed" if all(outcomes) else "failed"
            if first_failure is not None:
                diagnostics.record("run.error", error=first_failure)
                result["issue"] = "one_or_more_probe_calls_failed"
        except asyncio.CancelledError as error:
            result["status"] = "cancelled"
            result["issue"] = "probe_cancelled"
            diagnostics.record("run.error", error=error)
        except Exception as error:
            result["issue"] = getattr(error, "probe_code", "probe_startup_or_execution_failed")
            diagnostics.record("run.error", error=error)
        finally:
            if client is not None:
                try:
                    with diagnostics.operation("client.cleanup", timeout_seconds=CLEANUP_SECONDS):
                        await _deadline(
                            stop_client(client), CLEANUP_SECONDS, "probe_cleanup", cleanup=True
                        )
                except (Exception, asyncio.CancelledError) as error:
                    result["status"] = "failed"
                    result["issue"] = "probe_cleanup_incomplete"
                    diagnostics.record("cleanup.error", error=error)
            diagnostics.record("run.result", status=result["status"])
    await diagnostics.flush_diagnostics(5)
    report = diagnostics.export_diagnostics(directory, project_id)
    report["probe"] = {**options.metadata(), **result}
    return report


def _save_result(path, report):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        pending.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def run_probe(profile, output, options):
    """Use only the existing local profile login; never load a project store."""
    from .desktop import prepare
    from .desktop_runtime import InstanceLock

    profile = Path(profile).resolve()
    lock = InstanceLock(profile)
    report = {
        "schema_version": diagnostics.SCHEMA_VERSION,
        "runs": [],
        "issues": [],
        "probe": {**options.metadata(), "status": "failed"},
    }
    acquired = False
    try:
        acquired = lock.acquire()
        if not acquired:
            report["probe"].update(status="refused", issue="desktop_profile_already_in_use")
        else:
            prepare(profile)
            with (
                _trace_environment(options.execution_seconds + CLEANUP_SECONDS),
                tempfile.TemporaryDirectory(prefix="MAE-Provider-Probe-") as directory,
            ):
                report = asyncio.run(_execute(options, Path(directory), str(uuid4())))
    except (Exception, KeyboardInterrupt) as error:
        report["probe"].update(issue="probe_setup_failed", error=diagnostics.error_evidence(error))
    finally:
        if acquired:
            lock.close()
    _save_result(output, report)
    return 0 if report["probe"]["status"] == "completed" else 2
