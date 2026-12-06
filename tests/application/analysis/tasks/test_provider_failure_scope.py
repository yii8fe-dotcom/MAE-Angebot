"""Provider recovery is explicit, bounded and separate from friendly messages."""

import asyncio
import json

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_failures import (
    ProviderTaskError,
    provider_failure_reason,
    retry_delay,
    sdk_retry_budget_exhausted,
    transient_error,
)
from app.domain.evidence_models import CriteriaMappingResponse
from app.infrastructure.budgeting import BudgetExceededError
from tests.application.analysis.pipeline.test_evidence_pipeline import fixture_project

PRIVATE = "PRIVATE_CUSTOMER_DOCUMENT_SECRET"
SDK_EXHAUSTED = (
    "Session error: Execution failed: Failed to get response from the AI model; "
    "retried 5 times (total retry wait time: 6.00 seconds) Last error: "
)


@pytest.mark.parametrize(
    "error,calls,reason,recoverable,exhaustion",
    [
        (
            TimeoutError("request timed out"),
            3,
            "request_timeout",
            True,
            "application_attempt_limit",
        ),
        (
            ConnectionResetError("connection reset"),
            3,
            "transport_interrupted",
            True,
            "application_attempt_limit",
        ),
        (
            Exception("HTTP 503 unavailable"),
            3,
            "request_unavailable",
            True,
            "application_attempt_limit",
        ),
        (
            Exception("HTTP 502 unavailable"),
            3,
            "request_unavailable",
            True,
            "application_attempt_limit",
        ),
        (
            Exception("HTTP 429 rate limit"),
            3,
            "request_throttled",
            True,
            "application_attempt_limit",
        ),
        (Exception("error sending request"), 1, "unknown_provider_failure", False, "not_observed"),
        (Exception("HTTP 401 unauthorized"), 1, "auth", False, "not_observed"),
        (Exception("HTTP 403 forbidden"), 1, "auth", False, "not_observed"),
        (
            Exception(SDK_EXHAUSTED + "HTTP 503; Last error: HTTP 403 forbidden; connection reset"),
            1,
            "auth",
            False,
            "sdk_reported_exhausted",
        ),
        (
            Exception(SDK_EXHAUSTED + "HTTP 503; proxy status code: 407; connection reset"),
            1,
            "proxy_auth",
            False,
            "sdk_reported_exhausted",
        ),
        (Exception("HTTP 429 weekly quota exceeded"), 1, "quota", False, "not_observed"),
        (Exception("CLI process exited with code 1"), 1, "runtime_exit", False, "not_observed"),
        (Exception("certificate verify failed"), 1, "tls_validation", False, "not_observed"),
        (
            Exception(SDK_EXHAUSTED + "connection reset"),
            1,
            "transport_interrupted",
            True,
            "sdk_reported_exhausted",
        ),
        (
            Exception(SDK_EXHAUSTED + "peer closed connection without sending TLS close_notify"),
            1,
            "transport_interrupted",
            True,
            "sdk_reported_exhausted",
        ),
        (
            Exception(SDK_EXHAUSTED + "HTTP 503"),
            1,
            "request_unavailable",
            True,
            "sdk_reported_exhausted",
        ),
        (
            Exception(SDK_EXHAUSTED + "HTTP 429"),
            1,
            "request_throttled",
            True,
            "sdk_reported_exhausted",
        ),
        (
            Exception(SDK_EXHAUSTED + "HTTP 401; connection reset"),
            1,
            "auth",
            False,
            "sdk_reported_exhausted",
        ),
        (
            Exception(SDK_EXHAUSTED + "HTTP 429 quota exceeded; connection reset"),
            1,
            "quota",
            False,
            "sdk_reported_exhausted",
        ),
        (
            Exception(SDK_EXHAUSTED + "CLI process exited; connection reset"),
            1,
            "runtime_exit",
            False,
            "sdk_reported_exhausted",
        ),
        (
            Exception(SDK_EXHAUSTED + "certificate verify failed; connection reset"),
            1,
            "tls_validation",
            False,
            "sdk_reported_exhausted",
        ),
        (
            Exception(SDK_EXHAUSTED + "error sending request"),
            1,
            "unknown_provider_failure",
            False,
            "sdk_reported_exhausted",
        ),
    ],
)
def test_provider_boundary_limits_retry_and_declares_item_scope(
    tmp_path, monkeypatch, error, calls, reason, recoverable, exhaustion
):
    # Private text is kept only in the original in-memory SDK exception.
    error.args = (str(error) + " " + PRIVATE,)
    records = []
    monkeypatch.setattr("app.application.analysis.tasks.structured_tasks.retry_delay", lambda *_: 0)
    monkeypatch.setattr(
        "app.application.analysis.tasks.structured_tasks.record",
        lambda event, **fields: records.append((event, fields)),
    )

    class Model:
        calls = 0

        async def run_structured_task(self, *_):
            self.calls += 1
            raise error

    async def scenario():
        project, model, store = fixture_project(), Model(), ProjectStore(tmp_path)
        with pytest.raises(ProviderTaskError) as captured:
            await StructuredTaskRunner(project, model, store).run(
                "test", "Test", {}, CriteriaMappingResponse
            )
        failure = captured.value
        assert model.calls == calls
        assert failure.provider_failure_reason == reason
        assert failure.recoverable_for_item is recoverable
        assert failure.retry_exhaustion == exhaustion
        scopes = [fields for event, fields in records if event == "provider.failure_scope"]
        assert scopes == [
            {
                "provider_error_category": reason,
                "disposition": "recoverable_item" if recoverable else "fatal_run",
                "retry_source": exhaustion,
            }
        ]
        assert sum(event == "retry.scheduled" for event, _ in records) == calls - 1
        assert PRIVATE not in str(failure)
        assert PRIVATE not in store.get(project.id).model_dump_json()
        assert PRIVATE not in json.dumps(scopes)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "message,calls,exhaustion",
    [
        (
            SDK_EXHAUSTED + "peer closed connection without sending TLS close_notify",
            1,
            "sdk_reported_exhausted",
        ),
        ("peer closed connection without sending TLS close_notify", 3, "application_attempt_limit"),
    ],
)
def test_split_inside_budget_handler_keeps_transport_failure_recoverable(
    tmp_path, monkeypatch, message, calls, exhaustion
):
    # Diagnose 2026-11-18: a document window was split inside `except
    # BudgetExceededError`; Python linked that handled overflow as __context__ of
    # the later TLS drop, which was then misread as an unknown fatal cause.
    monkeypatch.setattr("app.application.analysis.tasks.structured_tasks.retry_delay", lambda *_: 0)

    class SdkError(Exception):
        pass

    class Model:
        calls = 0

        async def run_structured_task(self, *_):
            self.calls += 1
            raise SdkError(message)

    async def scenario():
        project, model, store = fixture_project(), Model(), ProjectStore(tmp_path)
        try:
            raise BudgetExceededError("Das Arbeitspaket überschreitet das Eingabebudget.")
        except BudgetExceededError:
            with pytest.raises(ProviderTaskError) as captured:
                await StructuredTaskRunner(project, model, store).run(
                    "test", "Test", {}, CriteriaMappingResponse
                )
        failure = captured.value
        assert model.calls == calls
        assert failure.provider_failure_reason == "transport_interrupted"
        assert failure.retry_exhaustion == exhaustion
        assert failure.recoverable_for_item

    asyncio.run(scenario())


def test_only_the_callers_handled_exception_is_ignored_as_context():
    ambient = BudgetExceededError("overflow")
    error = Exception(SDK_EXHAUSTED + "peer closed connection")
    error.__context__ = ambient
    assert provider_failure_reason(error) == "unknown_provider_failure"
    assert provider_failure_reason(error, ambient=ambient) == "transport_interrupted"
    # A timeout raised from cancellation while the caller handled an overflow.
    cancellation = asyncio.CancelledError()
    cancellation.__context__ = ambient
    timeout = TimeoutError("request timed out")
    timeout.__cause__ = timeout.__context__ = cancellation
    assert provider_failure_reason(timeout, ambient=ambient) == "request_timeout"
    # A different unclassified cause still fails closed, even when it wraps the ambient.
    hidden = Exception("HTTP 401 unauthorized")
    hidden.__context__ = ambient
    error.__context__ = hidden
    assert provider_failure_reason(error, ambient=ambient) == "unknown_provider_failure"
    # An explicit cause is never excused.
    error.__context__, error.__cause__ = None, ambient
    assert provider_failure_reason(error, ambient=ambient) == "unknown_provider_failure"


def test_default_and_untrusted_disposition_tags_fail_closed():
    assert not ProviderTaskError("safe").recoverable_for_item
    unsafe = ProviderTaskError(
        "safe",
        recoverable_for_item=True,
        provider_failure_reason=PRIVATE,
        retry_exhaustion=PRIVATE,
    )
    assert not unsafe.recoverable_for_item
    assert unsafe.provider_failure_reason == "unknown_provider_failure"
    assert unsafe.retry_exhaustion == "not_observed"
    assert not ProviderTaskError(
        "safe", recoverable_for_item=True, provider_failure_reason="transport_interrupted"
    ).recoverable_for_item


def test_incomplete_or_unavailable_source_and_certificate_causes_fail_closed():
    class Error(Exception):
        @property
        def status_code(self):
            raise RuntimeError(PRIVATE)

    assert provider_failure_reason(Error("connection reset")) == "unknown_provider_failure"
    assert (
        provider_failure_reason(Exception("connection reset " + "x" * 8192 + " HTTP 401"))
        == "unknown_provider_failure"
    )
    assert (
        provider_failure_reason(Exception("CERTIFICATE_VERIFY_FAILED; connection reset"))
        == "tls_validation"
    )


def test_auth_status_overrides_conflicting_transport_status_attribute():
    error = Exception("HTTP 401; connection reset")
    error.status_code = 503
    assert provider_failure_reason(error) == "auth"
    error = Exception("HTTP 503; connection reset")
    error.status_code = 407
    # A proxy login demand is fatal like auth, but must not read as a refused token.
    assert provider_failure_reason(error) == "proxy_auth"
    assert not transient_error(error)


@pytest.mark.parametrize("relation", ["__cause__", "__context__"])
@pytest.mark.parametrize(
    "cause",
    [
        Exception("HTTP 401 unauthorized"),
        Exception("connection reset"),
        ExceptionGroup("causes", [Exception("HTTP 403")]),
    ],
)
def test_unclassified_nested_causes_cannot_authorize_item_recovery(relation, cause):
    error = ConnectionResetError("connection reset")
    setattr(error, relation, cause)
    assert provider_failure_reason(error) == "unknown_provider_failure"


def test_timeout_from_cancellation_is_supported_but_hidden_or_cyclic_causes_are_not():
    cancellation = asyncio.CancelledError()
    error = TimeoutError("request timed out")
    error.__cause__ = error.__context__ = cancellation
    assert provider_failure_reason(error) == "request_timeout"
    cancellation.__context__ = Exception("HTTP 401")
    assert provider_failure_reason(error) == "unknown_provider_failure"
    cancellation.__context__ = cancellation
    assert provider_failure_reason(error) == "unknown_provider_failure"
    previous = error
    for _ in range(17):
        previous.__cause__ = asyncio.CancelledError()
        previous = previous.__cause__
    error.__context__ = None
    assert provider_failure_reason(error) == "unknown_provider_failure"


def test_unavailable_cause_field_fails_closed():
    class Error(ConnectionError):
        def __getattribute__(self, name):
            if name == "__cause__":
                raise RuntimeError(PRIVATE)
            return super().__getattribute__(name)

    assert provider_failure_reason(Error("connection reset")) == "unknown_provider_failure"


def test_existing_retry_predicate_and_delays_except_sdk_exhaustion():
    assert transient_error(ConnectionError("connection reset"))
    assert transient_error(Exception("temporarily unavailable"))
    assert not transient_error(Exception("error sending request"))
    assert not transient_error(Exception(SDK_EXHAUSTED + "connection reset"))
    assert not sdk_retry_budget_exhausted(
        Exception("total retry wait time: 6 seconds; connection reset")
    )
    assert not sdk_retry_budget_exhausted(
        Exception("Failed to get response from the AI model; connection reset")
    )
    for malformed in (
        "Failed to get response from the AI model; total retry wait time: 6 seconds; will retry",
        "Failed to get response from the AI model; retried 5 times; total retry wait time: 6 seconds",
        "Failed to get response from the AI model; retried 1000 times (total retry wait time: 6 seconds)",
        "Failed to get response from the AI model; retried 5 times (total retry wait time: 86402 seconds)",
    ):
        assert not sdk_retry_budget_exhausted(Exception(malformed + "; connection reset"))
        assert transient_error(Exception(malformed + "; connection reset"))
    assert [retry_delay(Exception("connection reset"), i) for i in (0, 1)] == [0.5, 1.0]
    assert [retry_delay(Exception("429"), i) for i in (0, 1)] == [5.0, 10.0]
    error = Exception("429")
    error.retry_after_seconds = 0.125
    assert retry_delay(error, 1) == 0.125
