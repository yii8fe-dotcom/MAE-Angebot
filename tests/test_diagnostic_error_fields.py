"""Safe source inventories expose where error detail disappeared."""

import json
from types import SimpleNamespace

import pytest

from app.infrastructure.diagnostics.diagnostic_errors import (
    error_evidence,
    sdk_error_evidence,
    technical_message,
)

PRIVATE = "PRIVATE_CUSTOMER_DOCUMENT_SECRET"


def test_abrupt_tls_close_preserves_close_notify_without_claiming_certificate_failure():
    result = sdk_error_evidence(
        {
            "message": "error sending request: peer closed connection without sending TLS close_notify "
            "https://private.example/path?token=" + PRIVATE
        }
    )
    assert "abrupt_tls_close" in result["categories"]
    assert "tls" not in result["categories"]
    assert "close_notify" in result["technical_message"]["text"]
    assert "close_notify" in result["technical_message"]["context"]
    assert PRIVATE not in json.dumps(result)
    assert "private.example" not in json.dumps(result)


def test_runtime_retry_summary_is_reported_not_measured_and_preserves_no_payload():
    message = (
        "Session error: Execution failed: Failed to get response from the AI model; "
        "retried 5 times (total retry wait time: 6.00 seconds) Last error: "
        "peer closed connection without sending TLS close_notify Authorization: Bearer " + PRIVATE
    )
    result = sdk_error_evidence({"message": message})
    summary = result["runtime_retry_summary"]
    assert summary == {
        "reported_retry_count": 5,
        "reported_wait_seconds": 6.0,
        "source": "runtime_error_message",
        "measurement": "runtime_reported_not_independently_observed",
        "network_attempt_count": None,
    }
    assert "retry_exhausted" in result["categories"]
    assert PRIVATE not in json.dumps(result)
    assert (
        error_evidence(Exception(message))["nodes"][0]["fields"]["runtime_retry_summary"] == summary
    )


@pytest.mark.parametrize(
    "message",
    [
        "retried 5 times (total retry wait time: 6.00 seconds)",
        "Failed to get response from the AI model; "
        + PRIVATE
        + " retried 5 times (total retry wait time: 6.00 seconds)",
        "Failed to get response from the AI model; retried 9999 times (total retry wait time: 6.00 seconds)",
        "Failed to get response from the AI model; retried 5 times (total retry wait time: 90000 seconds)",
    ],
)
def test_runtime_retry_numbers_require_the_complete_bounded_template(message):
    result = sdk_error_evidence({"message": message})
    assert "runtime_retry_summary" not in result
    assert PRIVATE not in json.dumps(result)


@pytest.mark.parametrize(
    "error_type", ["CAPIError", "HttpStreamResetError", "RequestTransportError", "request_failed"]
)
def test_technical_types_are_preserved_without_a_fixed_type_allowlist(error_type):
    result = sdk_error_evidence({"errorType": error_type, "message": "error sending request"})
    assert result["error_type"] == error_type
    assert result["field_inventory"]["error_type"] == "preserved"


def test_field_states_separate_source_absence_privacy_and_unsupported_processing():
    result = sdk_error_evidence(
        {
            "errorType": "CAPIError",
            "message": "error sending request " + PRIVATE,
            "errorCode": "ERR_" + PRIVATE,
            "stack": PRIVATE,
            "cause": {"message": PRIVATE},
            "url": "https://api.business.githubcopilot.com/private?token=" + PRIVATE,
        }
    )
    inventory = result["field_inventory"]
    assert inventory["error_type"] == "preserved"
    assert inventory["message"] == inventory["url"] == "partially_preserved"
    assert inventory["error_code"] == inventory["stack"] == "removed_for_privacy"
    assert inventory["status_code"] == "not_provided"
    assert inventory["cause"] == "not_captured"
    assert inventory["backoff"] == "not_in_source_schema"
    assert result["source"]["pre_sdk_field_loss"] == "unknown"
    assert PRIVATE not in json.dumps(result)


def test_new_technical_codes_survive_while_secrets_do_not():
    for code in ("ERR_HTTP2_FLOW_CONTROL_ERROR", "HTTP_STREAM_CLOSED", "REQUEST_DEADLINE_EXCEEDED"):
        result = sdk_error_evidence(
            {"errorType": "CAPIError", "errorCode": code, "message": "error sending request"}
        )
        assert result["error_code"] == code
        assert code in result["codes"]
    for code in (
        PRIVATE,
        "ERR_" + PRIVATE,
        "ghp_" + "A" * 36,
        "sk-proj-" + "X" * 32,
        "Bearer TOKEN",
        "ERR_CUSTOMER_ACCOUNT_ERROR",
    ):
        result = sdk_error_evidence({"errorType": code, "errorCode": code, "message": code})
        assert code not in json.dumps(result)
        assert result["field_inventory"]["error_code"] == "removed_for_privacy"


def test_ordered_context_preserves_nested_transport_cause_without_unknown_prose():
    result = technical_message(
        "error sending request: reqwest::Error { kind: Request, source: HttpStreamResetError: "
        "deadline has elapsed } Authorization: Bearer sk-proj-SECRET "
        'https://private.corp/offer?token=SECRET "' + PRIVATE + '"'
    )
    assert "deadline has elapsed" in result["text"]
    assert "HttpStreamResetError" in result["context"]
    assert result["context"].index("reqwest::Error") < result["context"].index(
        "HttpStreamResetError"
    )
    assert "SECRET" not in json.dumps(result)
    assert "private.corp" not in json.dumps(result)
    assert "Authorization" not in json.dumps(result)


def test_jsonrpc_error_envelopes_keep_safe_nested_fields_and_bound_cycles():
    from copilot._jsonrpc import JsonRpcError

    data = {"message": PRIVATE, "prompt": PRIVATE, "headers": {"Authorization": PRIVATE}}
    data["error"] = {
        "type": "HttpStreamResetError",
        "code": "ERR_HTTP2_FLOW_CONTROL_ERROR",
        "message": "deadline has elapsed " + PRIVATE,
    }
    data["error"]["cause"] = data
    result = error_evidence(JsonRpcError(-32603, "error sending request", data))
    node = result["nodes"][0]
    details = node["nested_error_details"]
    assert len(details) == 2
    assert details[1]["fields"]["type"] == "HttpStreamResetError"
    assert details[1]["fields"]["code"] == "ERR_HTTP2_FLOW_CONTROL_ERROR"
    assert "ERR_HTTP2_FLOW_CONTROL_ERROR" in result["codes"]
    assert "timeout" in result["categories"]
    assert node["field_inventory"]["data"] == "partially_preserved"
    assert PRIVATE not in json.dumps(result)


def test_model_failure_schema_keeps_transport_boundary_and_source_metadata():
    from copilot.generated.session_events import ModelCallFailureData

    data = ModelCallFailureData.from_dict(
        {
            "source": "top_level",
            "errorType": "CAPIError",
            "errorMessage": "error sending request",
            "errorCode": "ERR_HTTP2_FLOW_CONTROL_ERROR",
            "failureKind": "transport",
            "transport": "http",
            "apiEndpoint": "/responses",
            "durationMs": 188000,
            "prompt": PRIVATE,
        }
    )
    result = sdk_error_evidence(data, event_name="model.call_failure")
    assert result["source"]["event"] == "model.call_failure"
    assert result["model_call_source"] == "top_level"
    assert result["failure_kind"] == "transport"
    assert result["transport"] == "http"
    assert result["types"] == ["ModelCallFailureData"]
    assert result["field_inventory"]["error_message"] == "preserved"
    assert PRIVATE not in json.dumps(result)


def test_unavailable_field_is_distinct_from_missing_and_does_not_drop_others():
    class ErrorData(SimpleNamespace):
        @property
        def error_code(self):
            raise ValueError(PRIVATE)

    result = sdk_error_evidence(ErrorData(error_type="CAPIError", message="error sending request"))
    assert result["field_inventory"]["error_code"] == "source_unavailable"
    assert result["field_inventory"]["status_code"] == "not_provided"
    assert result["error_type"] == "CAPIError"
    assert PRIVATE not in json.dumps(result)
